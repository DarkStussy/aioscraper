import pytest

from recadero.types import File, Request, Response, ScheduleRequest
from tests.mocks import MockRecadero


class Entrypoint:
    def __init__(self):
        self.result: dict | None = None

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(
            Request(
                url="https://api.test.com/form",
                method="POST",
                data={"field": "value", "number": "123"},
                files={"file": File("hello.txt", b"hello", "text/plain")},
                callback=self.parse,
            ),
        )

    async def parse(self, response: Response, request: Request):
        self.result = await response.json()


@pytest.mark.asyncio
async def test_form_and_file_upload(mock_app: MockRecadero):
    async def handler(req):
        data: dict[str, str] = {}
        if req.content_type.startswith("multipart/"):
            reader = await req.multipart()
            async for part in reader:
                if part.filename:
                    data[part.name] = (await part.read(decode=False)).decode()
                else:
                    data[part.name] = await part.text()
        else:
            data = await req.post()

        return {"content_type": req.content_type, "data": data}

    mock_app.server.add("https://api.test.com/form", method="POST", handler=handler)

    entrypoint = Entrypoint()
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert entrypoint.result is not None
    assert entrypoint.result["content_type"].startswith("multipart/")
    assert entrypoint.result["data"] == {"field": "value", "number": "123", "file": "hello"}
