"""Exercise the Task 3 APIs against Docker Compose or the local k3d cluster."""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4


def call(base, path, status, *, method="GET", body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    request = Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        response = urlopen(request, timeout=5)
    except HTTPError as error:
        response = error
    with response:
        actual = response.getcode()
        expected = (status,) if isinstance(status, int) else status
        assert actual in expected, f"{method} {path}: expected {expected}, got {actual}"
        return json.load(response)


def mailbox_code(mailpit, address):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        inbox = call(mailpit, "/api/v1/messages", 200)
        for summary in inbox["messages"]:
            if any(person["Address"] == address for person in summary["To"]):
                message = call(mailpit, f"/api/v1/message/{summary['ID']}", 200)
                code = re.search(r"\b[0-9]{6}\b", message["Text"])
                assert code, "OTP missing from the test email"
                return code.group()
        time.sleep(0.25)
    raise RuntimeError("No matching email arrived in Mailpit")


def register(auth, role, promote):
    credentials = {
        "email": f"smoke-{uuid4().hex}@example.com",
        "password": uuid4().hex,
    }
    account = call(auth, "/auth/register", 201, method="POST", body=credentials)
    assert account["role"] == "user"
    if role == "moderator":
        promote(credentials["email"])
    return credentials


def sign_in(auth, mailpit, credentials):
    challenge = call(auth, "/auth/login", 202, method="POST", body=credentials)
    code = mailbox_code(mailpit, credentials["email"])
    wrong_code = "000000" if code != "000000" else "000001"
    call(
        auth,
        "/auth/otp/verify",
        401,
        method="POST",
        body={**challenge, "code": wrong_code},
    )
    verification = {**challenge, "code": code}
    token = call(auth, "/auth/otp/verify", 200, method="POST", body=verification)
    assert token["token_type"] == "bearer"
    call(auth, "/auth/otp/verify", 401, method="POST", body=verification)
    return token["access_token"]


def expired_token(token, secret):
    header, payload, _ = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims["exp"] = int(time.time()) - 60
    payload = (
        base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    )
    message = f"{header}.{payload}".encode()
    signature = hmac.digest(secret.encode(), message, hashlib.sha256)
    return f"{header}.{payload}.{base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", choices=("compose", "k3d"))
    args = parser.parse_args()
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        parser.error(
            "Export JWT_SECRET from the local .env before running the smoke test"
        )
    if args.environment == "compose":
        auth, core, mailpit = (
            f"http://127.0.0.1:{port}" for port in (8001, 8002, 8025)
        )
        db_exec = ["docker", "compose", "exec", "-T", "auth-db"]
    else:
        auth = core = "http://127.0.0.1:8080"
        mailpit = "http://127.0.0.1:8026"
        db_exec = [
            "kubectl",
            "-n",
            "kickstart",
            "exec",
            "-i",
            "statefulset/auth-db",
            "--",
        ]

    def promote(address):
        subprocess.run(
            [
                *db_exec,
                "psql",
                "-X",
                "-U",
                "auth",
                "-d",
                "auth",
                "-v",
                "ON_ERROR_STOP=1",
                "-v",
                f"email={address}",
            ],
            input="UPDATE users SET role = 'moderator' WHERE email = :'email';\n",
            text=True,
            check=True,
        )

    for base, prefix in ((auth, "auth"), (core, "api")):
        assert call(base, f"/{prefix}/ready", 200)["status"] == "ready"
        assert call(base, f"/{prefix}/openapi.json", 200)["paths"]

    user = register(auth, "user", promote)
    call(auth, "/auth/register", 409, method="POST", body=user)
    call(
        auth, "/auth/login", 401, method="POST", body={**user, "password": uuid4().hex}
    )
    user_token = sign_in(auth, mailpit, user)
    staff_token = sign_in(auth, mailpit, register(auth, "moderator", promote))
    print(
        "Auth: registration, credentials, SMTP, OTP rejection and single use verified."
    )

    item = call(
        core,
        "/api/items",
        201,
        method="POST",
        token=staff_token,
        body={"name": "Smoke test item", "price_cents": 1000, "stock": 6},
    )
    item_path = f"/api/items/{item['id']}"
    for bearer, status in (
        (None, 401),
        ("bad-token", 401),
        (expired_token(staff_token, secret), 401),
        (user_token, 403),
        (staff_token, 200),
    ):
        call(
            core,
            item_path,
            status,
            method="PATCH",
            token=bearer,
            body={"price_cents": 1250},
        )
    print("Core: guard matrix returned 401, 401, 401, 403 and 200.")

    order_body = {"item_id": item["id"], "quantity": 2}
    call(core, "/api/orders", 403, method="POST", token=staff_token, body=order_body)
    order = call(
        core, "/api/orders", 201, method="POST", token=user_token, body=order_body
    )
    assert order["unit_price_cents"] == 1250
    assert order in call(core, "/api/orders", 200, token=user_token)

    def try_order():
        return call(
            core,
            "/api/orders",
            (201, 409),
            method="POST",
            token=user_token,
            body={**order_body, "quantity": 3},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = sorted(
            pool.map(lambda _: try_order(), range(2)), key=lambda row: "error" in row
        )
    assert first["quantity"] == 3
    assert second["error"]["code"] == "insufficient_stock"
    catalog = call(core, "/api/items", 200)
    assert next(row for row in catalog if row["id"] == item["id"])["stock"] == 1
    print(
        "Orders: captured price, role restrictions and concurrent stock reservation verified."
    )


if __name__ == "__main__":
    main()
