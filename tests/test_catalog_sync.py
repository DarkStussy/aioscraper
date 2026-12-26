"""Run the catalog example against a disposable PostgreSQL database and a loopback API."""

import os
from importlib import import_module
from uuid import uuid4

import pytest
from aiohttp.test_utils import TestServer
from yarl import URL

from examples.catalog_api import PRODUCTS, create_api
from recadero import run

TEST_DSN = os.getenv("RECADERO_TEST_POSTGRES_DSN")


@pytest.mark.skipif(not TEST_DSN, reason="Set RECADERO_TEST_POSTGRES_DSN to run the PostgreSQL example")
async def test_catalog_sync(monkeypatch: pytest.MonkeyPatch):
    from examples.catalog_sync import app

    assert TEST_DSN
    schema = f"catalog_test_{uuid4().hex}"
    connection = await import_module("asyncpg").connect(TEST_DSN)
    try:
        await connection.execute(f"CREATE SCHEMA {schema}")
        try:
            await connection.execute(f"SET search_path TO {schema}")
            monkeypatch.setenv("CATALOG_DSN", str(URL(TEST_DSN).update_query(search_path=schema)))
            async with TestServer(create_api()) as server:
                monkeypatch.setenv("CATALOG_URL", str(server.make_url("/products")))
                result = await run(app(), install_signal_handlers=False)
                assert result.ok
                assert result.requests_succeeded == 5
                assert result.items_processed == 25
                assert await connection.fetchval("SELECT count(*) FROM catalog_products") == 25

                # A changed price should replace the original row on the next sync.
                monkeypatch.setitem(PRODUCTS[-1], "price_cents", 999)
                result = await run(app(), install_signal_handlers=False)
                assert result.ok
                rows = await connection.fetch("SELECT id, name, price_cents FROM catalog_products ORDER BY id")
                assert [dict(row) for row in rows] == PRODUCTS
        finally:
            await connection.execute(f"DROP SCHEMA {schema} CASCADE")
    finally:
        await connection.close()
