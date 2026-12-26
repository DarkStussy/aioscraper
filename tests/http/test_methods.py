import pytest

from recadero.types import Request, Response, ScheduleRequest
from tests.mocks import MockRecadero


class Entrypoint:
    def __init__(self):
        self.results: dict[str, dict] = {}

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(
            Request(
                url="https://api.test.com/get",
                method="GET",
                callback=self.parse,
                cb_kwargs={"expect": "GET"},
            ),
        )
        await schedule_request(
            Request(
                url="https://api.test.com/post",
                method="POST",
                json_data={"foo": "bar"},
                callback=self.parse,
                cb_kwargs={"expect": "POST"},
            ),
        )
        await schedule_request(
            Request(
                url="https://api.test.com/put",
                method="PUT",
                data="payload",
                callback=self.parse,
                cb_kwargs={"expect": "PUT"},
            ),
        )
        await schedule_request(
            Request(
                url="https://api.test.com/delete",
                method="DELETE",
                callback=self.parse,
                cb_kwargs={"expect": "DELETE"},
            ),
        )
        await schedule_request(
            Request(
                url="https://api.test.com/patch",
                method="PATCH",
                json_data={"patch": True},
                callback=self.parse,
                cb_kwargs={"expect": "PATCH"},
            ),
        )

    async def parse(self, response: Response, request: Request, expect: str):
        self.results[expect] = await response.json()


@pytest.mark.asyncio
async def test_http_methods(mock_app: MockRecadero):
    async def handle_post(req):
        body = await req.json()
        return {"method": req.method, "body": body}

    async def handle_put(req):
        body = await req.text()
        return {"method": req.method, "body": body}

    async def handle_patch(req):
        body = await req.json()
        return {"method": req.method, "body": body}

    mock_app.server.add("https://api.test.com/get", method="GET", handler=lambda _: {"method": "GET"})
    mock_app.server.add("https://api.test.com/post", method="POST", handler=handle_post)
    mock_app.server.add("https://api.test.com/put", method="PUT", handler=handle_put)
    mock_app.server.add("https://api.test.com/delete", method="DELETE", handler=lambda _: {"method": "DELETE"})
    mock_app.server.add("https://api.test.com/patch", method="PATCH", handler=handle_patch)

    entrypoint = Entrypoint()
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert entrypoint.results == {
        "GET": {"method": "GET"},
        "POST": {"method": "POST", "body": {"foo": "bar"}},
        "PUT": {"method": "PUT", "body": "payload"},
        "DELETE": {"method": "DELETE"},
        "PATCH": {"method": "PATCH", "body": {"patch": True}},
    }
