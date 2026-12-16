import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Self
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.common import DomainError, install_error_handlers
from app.config import Settings
from app.models import Item, Order
from app.security import Principal, Security

type NonNegative = Annotated[int, Field(ge=0, le=2_147_483_647, strict=True)]
type Quantity = Annotated[int, Field(gt=0, le=2_147_483_647, strict=True)]


class NewItem(BaseModel):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    price_cents: NonNegative
    stock: NonNegative


class ItemUpdate(BaseModel):
    price_cents: NonNegative | None = None
    stock: NonNegative | None = None

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        if self.price_cents is None and self.stock is None:
            raise ValueError("Provide a price or stock")
        return self


class ItemResponse(NewItem):
    model_config = ConfigDict(from_attributes=True)

    id: UUID


class NewOrder(BaseModel):
    item_id: UUID
    quantity: Quantity


class OrderResponse(NewOrder):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    unit_price_cents: int
    created_at: datetime


async def lock_item(session: AsyncSession, item_id: UUID) -> Item:
    item = await session.scalar(select(Item).where(Item.id == item_id).with_for_update())
    if item is None:
        raise DomainError(404, "item_not_found", "Item not found")
    return item


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or Settings()  # type: ignore[call-arg]
    engine = create_async_engine(config.database_url, pool_pre_ping=True, hide_parameters=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    security = Security(config)
    manage_items = security.require_roles("moderator", "admin")
    order_customer = Depends(security.require_roles("user"))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(
        title="Core",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        redoc_url=None,
        lifespan=lifespan,
    )
    install_error_handlers(app)
    router = APIRouter(prefix="/api")

    @router.get("/items")
    async def list_items() -> list[ItemResponse]:
        async with sessions() as session:
            items = await session.scalars(select(Item).order_by(Item.name, Item.id))
            return [ItemResponse.model_validate(item) for item in items]

    @router.post("/items", status_code=201, dependencies=[Depends(manage_items)])
    async def create_item(request: NewItem) -> ItemResponse:
        item = Item(name=request.name, price_cents=request.price_cents, stock=request.stock)
        async with sessions.begin() as session:
            session.add(item)
        return ItemResponse.model_validate(item)

    @router.patch("/items/{item_id}", dependencies=[Depends(manage_items)])
    async def update_item(item_id: UUID, request: ItemUpdate) -> ItemResponse:
        async with sessions.begin() as session:
            item = await lock_item(session, item_id)
            if request.price_cents is not None:
                item.price_cents = request.price_cents
            if request.stock is not None:
                item.stock = request.stock
        return ItemResponse.model_validate(item)

    @router.post("/orders", status_code=201)
    async def create_order(
        request: NewOrder, principal: Principal = order_customer
    ) -> OrderResponse:
        async with sessions.begin() as session:
            item = await lock_item(session, request.item_id)
            if item.stock < request.quantity:
                raise DomainError(409, "insufficient_stock", "Insufficient stock")
            item.stock -= request.quantity
            order = Order(
                user_id=principal.user_id,
                item_id=item.id,
                quantity=request.quantity,
                unit_price_cents=item.price_cents,
            )
            session.add(order)
        return OrderResponse.model_validate(order)

    @router.get("/orders")
    async def list_orders(principal: Principal = order_customer) -> list[OrderResponse]:
        async with sessions() as session:
            orders = await session.scalars(
                select(Order)
                .where(Order.user_id == principal.user_id)
                .order_by(Order.created_at.desc(), Order.id)
            )
            return [OrderResponse.model_validate(order) for order in orders]

    @app.get("/health", include_in_schema=False)
    @router.get("/health", include_in_schema=False)
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready", include_in_schema=False)
    @router.get("/ready", include_in_schema=False)
    async def ready() -> dict[str, str]:
        try:
            async with asyncio.timeout(2), engine.connect() as connection:
                await connection.execute(text("SELECT 1 FROM items LIMIT 1"))
                await connection.execute(text("SELECT 1 FROM orders LIMIT 1"))
        except (TimeoutError, SQLAlchemyError, OSError):
            raise DomainError(503, "not_ready", "Dependencies are unavailable") from None
        return {"status": "ready"}

    app.include_router(router)
    return app
