# Auth and Order services

Auth owns `users` in its PostgreSQL database and short-lived OTP challenges in Redis. Core owns `items` and `orders` in a separate PostgreSQL database. The order's customer UUID comes from the JWT subject and has no cross-service foreign key.

## HTTP contracts

| Route | Request and result | Access |
| --- | --- | --- |
| POST /auth/register | Email and password → user ID, email and role (201) | Public |
| POST /auth/login | Email and password → opaque challenge ID (202); delivers a code by email | Public |
| POST /auth/otp/verify | Challenge ID and six-digit code → bearer access token (200) | Public |
| GET /api/items | Product catalog with current prices and stock (200) | Public |
| POST /api/items | Name, price in cents and stock → new item (201) | Moderator or admin |
| PATCH /api/items/{id} | Set price in cents and/or stock → updated item (200) | Moderator or admin |
| POST /api/orders | Item ID and quantity → order at the captured unit price (201) | User |
| GET /api/orders | Orders for the authenticated customer (200) | User |

Each service exposes /health and /ready directly. The same probes are also exposed below its public prefix. API errors use `{"error":{"code":"...","message":"..."}}`. Missing, invalid and expired bearer tokens return 401 with `WWW-Authenticate: Bearer`; valid tokens with insufficient permissions return 403. Validation errors return 422 with a fixed message.

## Authentication and consistency

Registration assigns `user` and stores an Argon2id password hash. For local role testing, an operator can update `users.role` in the Auth database and log in again. Core trusts the role in the token until it expires. Auth issues HS256 tokens with a shared random key of at least 32 bytes. Tokens contain `sub` (user UUID), `role`, `exp`, `iss` and `aud`. Core verifies the signature and claims locally. Both services must use the same issuer, audience and key.

Redis stores a keyed digest of each six-digit code for five minutes. Verification consumes the challenge atomically on success and removes it after five failed attempts. Auth limits code issuance to once per 30 seconds per user. Codes go through SMTP. Use Mailpit to read them in local environments. Auth logs event names and outcomes without credentials, codes or tokens.

Core locks the item row while changing its price, editing stock or placing an order. An order reserves stock and stores the unit price in one database transaction.

## Docker Compose

Generate local credentials once. Keep the same database passwords while reusing the database volumes.

```sh
umask 077
if [ ! -e .env ]; then
  {
    printf 'AUTH_DB_PASSWORD=%s\n' "$(openssl rand -hex 24)"
    printf 'CORE_DB_PASSWORD=%s\n' "$(openssl rand -hex 24)"
    printf 'JWT_SECRET=%s\n' "$(openssl rand -hex 32)"
  } > .env
fi
docker compose up --build --wait
```

Open [Auth Swagger](http://127.0.0.1:8001/auth/docs), [Core Swagger](http://127.0.0.1:8002/api/docs) or the [Mailpit inbox](http://127.0.0.1:8025). The Compose migration containers exit once their Alembic upgrades finish. The services start after their respective migrations succeed.

```sh
make check
set -a
. ./.env
set +a
python3 scripts/smoke.py compose
```

## Local Kubernetes

Build the same images with Compose and import them into an isolated k3d cluster.

```sh
docker compose build auth-migrate core-migrate
k3d cluster create kickstart-task3 --kubeconfig-update-default=false \
  -p '127.0.0.1:8080:80@loadbalancer'
export KUBECONFIG="$(k3d kubeconfig write kickstart-task3)"
k3d image import kickstart/auth:0.1.0 kickstart/core:0.1.0 -c kickstart-task3
kubectl apply -f deploy/k8s/local/namespace.yaml
```

Create secrets once from the same local `.env`. The two PostgreSQL instances run inside the cluster with separate storage and credentials.

```sh
. ./.env
for service in auth core; do
  case "$service" in
    auth) task_db_password=$AUTH_DB_PASSWORD ;;
    core) task_db_password=$CORE_DB_PASSWORD ;;
  esac
  printf 'POSTGRES_PASSWORD=%s\n' "$task_db_password" |
    kubectl -n kickstart create secret generic "$service-db" --from-env-file=/dev/stdin
  printf 'DATABASE_URL=postgresql+asyncpg://%s:%s@%s-db/%s\n' \
    "$service" "$task_db_password" "$service" "$service" |
    kubectl -n kickstart create secret generic "$service-runtime" --from-env-file=/dev/stdin
done
unset task_db_password
printf 'JWT_SECRET=%s\n' "$JWT_SECRET" |
  kubectl -n kickstart create secret generic jwt --from-env-file=/dev/stdin
kubectl apply -k deploy/k8s/local
kubectl -n kickstart rollout status statefulset/auth-db --timeout=120s
kubectl -n kickstart rollout status statefulset/core-db --timeout=120s
kubectl apply -k deploy/k8s/migrations
kubectl -n kickstart wait --for=condition=complete job/auth-migrate job/core-migrate --timeout=120s
kubectl apply -k deploy/k8s/base
kubectl -n kickstart rollout status deployment/auth --timeout=120s
kubectl -n kickstart rollout status deployment/core --timeout=120s
```

For a new migration release, publish new image tags and recreate the completed migration Jobs with those tags before rolling out the updated Deployments.

Open [Auth Swagger](http://127.0.0.1:8080/auth/docs) and [Core Swagger](http://127.0.0.1:8080/api/docs) through the Ingress. Keep the following port-forward running while you open [Mailpit](http://127.0.0.1:8026) or run the smoke test.

```sh
kubectl -n kickstart port-forward svc/mailpit 8026:8025
```

In a second terminal with the same `KUBECONFIG`:

```sh
set -a
. ./.env
set +a
python3 scripts/smoke.py k3d
```

The smoke test writes sample users, items and orders to the selected local environment. It uses the database to grant a sample moderator role, verifies OTP with email delivered to Mailpit, and checks that two concurrent orders cannot oversell an item.

To verify recovery, run this request loop in one terminal:

```sh
while curl -fsS --max-time 2 http://127.0.0.1:8080/api/items >/dev/null; do
  sleep 0.2
done
```

In another terminal, delete one Core pod and observe its replacement. Scale Core to three replicas while requests are still running, then restore the declared replica count.

```sh
core_pod=$(kubectl -n kickstart get pods -l app=core -o jsonpath='{.items[0].metadata.name}')
kubectl -n kickstart delete pod "$core_pod"
kubectl -n kickstart rollout status deployment/core
kubectl -n kickstart scale deployment/core --replicas=3
kubectl -n kickstart rollout status deployment/core
kubectl -n kickstart scale deployment/core --replicas=2
```
