"""Sync a paginated catalog to PostgreSQL. See docs/catalog.rst for setup.

Set CATALOG_DSN to a PostgreSQL connection URL. CATALOG_URL defaults to
the local API in examples/catalog_api.py. Run with recadero examples/catalog_sync.py.
"""

import asyncio
import os
from dataclasses import dataclass

import asyncpg

from recadero import Pipeline, Recadero, Request, Response, ScheduleRequest

BATCH_SIZE = 10
CREATE_TABLE = """
    CREATE TABLE IF NOT EXISTS catalog_products (
        id bigint PRIMARY KEY,
        name text NOT NULL,
        price_cents bigint NOT NULL CHECK (price_cents >= 0)
    )
"""
UPSERT = """
    INSERT INTO catalog_products (id, name, price_cents)
    VALUES ($1, $2, $3)
    ON CONFLICT (id) DO UPDATE
    SET name = EXCLUDED.name, price_cents = EXCLUDED.price_cents
"""


@dataclass
class Product:
    id: int
    name: str
    price_cents: int


class SaveProducts:
    def __init__(self, connection: asyncpg.Connection):
        self.connection = connection
        self.lock = asyncio.Lock()
        self.rows: list[tuple[int, str, int]] = []

    async def put_item(self, item: Product) -> Product:
        async with self.lock:
            self.rows.append((item.id, item.name, item.price_cents))
            if len(self.rows) >= BATCH_SIZE:
                await self.flush()
        return item

    async def flush(self):
        if self.rows:
            await self.connection.executemany(UPSERT, self.rows)
            self.rows.clear()

    async def close(self):
        await self.flush()


async def fetch_catalog(schedule_request: ScheduleRequest, catalog_url: str):
    await schedule_request(Request(catalog_url, callback=parse_page))


async def parse_page(
    response: Response, schedule_request: ScheduleRequest, pipeline: Pipeline, catalog_url: str, seen_cursors: set[str]
):
    page = await response.json()
    for row in page["items"]:
        await pipeline(Product(id=row["id"], name=row["name"], price_cents=row["price_cents"]))

    cursor = page["next_cursor"]
    if cursor is None:
        return
    if cursor in seen_cursors:
        raise ValueError(f"Repeated catalog cursor: {cursor!r}")

    seen_cursors.add(cursor)
    await schedule_request(Request(catalog_url, params={"cursor": cursor}, callback=parse_page))


def app() -> Recadero:
    worker = Recadero(fetch_catalog)
    worker.add_dependencies(
        catalog_url=os.getenv("CATALOG_URL", "http://127.0.0.1:8080/products"),
        seen_cursors=set(),
    )

    @worker.lifespan
    async def lifespan(app: Recadero):
        connection = await asyncpg.connect(os.environ["CATALOG_DSN"])
        try:
            await connection.execute(CREATE_TABLE)
            app.pipeline.add(Product, SaveProducts(connection))
            yield
        finally:
            await connection.close()

    return worker
