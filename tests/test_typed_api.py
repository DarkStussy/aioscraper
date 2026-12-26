"""Run the typed API example against a loopback server."""

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from examples.typed_api import app
from recadero import run


async def test_typed_api(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    busy = [2]

    async def todos(request: web.Request) -> web.Response:
        user_id = int(request.match_info["user_id"])
        if user_id in busy:
            busy.remove(user_id)
            raise web.HTTPServiceUnavailable

        if user_id == 3:
            raise web.HTTPNotFound

        return web.json_response(
            [{"userId": user_id, "title": f"Todo {i}", "completed": i < user_id} for i in range(3)],
        )

    api = web.Application()
    api.router.add_get("/users/{user_id}/todos", todos)

    async with TestServer(api) as server:
        monkeypatch.setenv("TODO_API_URL", str(server.make_url("")).rstrip("/"))
        monkeypatch.setenv("SESSION_RETRY_BASE_DELAY", "0.001")
        result = await run(app(), install_signal_handlers=False)

    assert result.ok
    assert (result.requests_succeeded, result.requests_retried, result.requests_failed) == (2, 1, 1)
    assert result.items_processed == 6
    lines = capsys.readouterr().out.splitlines()
    assert sorted(lines[:3]) == [
        "User 1: 3 todos (nightly)",
        "User 2: 3 todos (nightly)",
        "User 3 skipped: HTTPException",
    ]
    assert lines[3:] == ["3 of 6 todos completed"]
