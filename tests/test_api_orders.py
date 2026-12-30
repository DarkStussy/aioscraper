from datetime import UTC, datetime
from uuid import UUID

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from examples.orders import Calls, Change, Orders, State
from recadero import Client
from tests.conftest import HTTP_BACKENDS
from tests.test_api_http import config


@pytest.mark.parametrize("backend", HTTP_BACKENDS)
async def test_ten_orders_match_call_on_the_wire(backend):
    seen = []

    async def serve(request):
        body = None
        if request.content_type == "application/json":
            body = await request.json()
        elif request.content_type == "application/x-www-form-urlencoded":
            body = dict(await request.post())
        seen.append((request.method, request.rel_url.raw_path, list(request.query.items()), body))
        return web.Response(status=204) if request.method == "DELETE" else web.json_response(7)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", serve)
    instant = datetime(2026, 1, 2, 12, tzinfo=UTC)
    day = instant.date()
    states = [State.OPEN, State.CLOSED]
    shop = UUID(int=1)
    data = Change("a+b", 3)
    async with TestServer(app) as server, Client(config=config(backend)) as client:
        base = str(server.make_url("/api"))
        orders = Orders(client, base_url=base)
        calls = Calls(base)
        assert await orders.find(day, states, 20) == await client.fetch(calls.find, day, states, 20) == 7
        assert await orders.read("a/b", details=True) == await client.fetch(calls.read, "a/b", details=True) == 7
        assert await orders.report(day, [1, 2]) == await client.fetch(calls.report, day, [1, 2]) == 7
        assert await orders.recent(shop, instant, 0.5) == await client.fetch(calls.recent, shop, instant, 0.5) == 7
        assert await orders.create(data) == await client.fetch(calls.create, data) == 7
        assert await orders.replace(7, data) == await client.fetch(calls.replace, 7, data) == 7
        assert await orders.label(7, data) == await client.fetch(calls.label, 7, data) == 7
        assert await orders.update(7, data) == await client.fetch(calls.update, 7, data) == 7
        assert await orders.edit_label(7, data) == await client.fetch(calls.edit_label, 7, data) == 7
        await orders.remove(7)
        await client.fetch(calls.remove, 7)

    assert len(seen) == 20
    assert seen[::2] == seen[1::2]
    assert seen[0][1:3] == (
        "/api/orders/",
        [("since", "2026-01-02"), ("states", "open"), ("states", "closed"), ("page[size]", "20")],
    )
    assert seen[2][1:3] == ("/api/orders/a%2Fb.json", [("details", "true")])
    assert seen[4][1:3] == ("/api/report/2026-01-02", [("ids", "1,2")])
    assert seen[6][2] == [("after", "2026-01-02T12:00:00+00:00"), ("price", "0.5")]
    assert seen[10][3] == seen[14][3] == {"title": "a+b", "count": 3}
    assert seen[12][3] == seen[16][3] == {"title": "a+b", "count": "3"}
