"""One fictional orders service, ten endpoints, two equivalent ways to call it."""

from dataclasses import asdict, dataclass
from datetime import date, datetime
from enum import Enum
from typing import Annotated, Any
from urllib.parse import quote
from uuid import UUID

from multidict import MultiDict

from recadero import Call, Request, Response, api

ROOT = "http://orders.example/api"


class State(Enum):
    OPEN = "open"
    CLOSED = "closed"


@dataclass
class Change:
    title: str
    count: int


class Mapper:
    def dump(self, value: Any, tp: Any) -> Any:
        return asdict(value) if tp is Change else value

    def load(self, value: Any, tp: Any) -> Any:
        if type(value) is not tp:
            raise ValueError("unexpected response")
        return value


mapper = Mapper()


service = api.ServiceBuilder(mapper)


@service(ROOT)
class Orders(api.PublicApi):
    @api.get("orders/")
    async def find(self, since: date, states: list[State], size: Annotated[int, api.Query("page[size]")]) -> int:
        raise NotImplementedError

    @api.get("orders/{ref}.json")
    async def read(self, ref: str, details: bool) -> int:
        raise NotImplementedError

    @api.get("report/{day}")
    async def report(self, day: date, ids: Annotated[list[int], api.Query(csv=True)]) -> int:
        raise NotImplementedError

    @api.get("shops/{shop}/orders")
    async def recent(self, shop: UUID, after: datetime, price: float) -> int:
        raise NotImplementedError

    @api.post("orders")
    async def create(self, data: api.Body[Change]) -> int:
        raise NotImplementedError

    @api.put("orders/{order}")
    async def replace(self, order: int, data: api.Body[Change]) -> int:
        raise NotImplementedError

    @api.put("orders/{order}/label")
    async def label(self, order: int, data: api.Form[Change]) -> int:
        raise NotImplementedError

    @api.patch("orders/{order}")
    async def update(self, order: int, data: api.Body[Change]) -> int:
        raise NotImplementedError

    @api.patch("orders/{order}/label")
    async def edit_label(self, order: int, data: api.Form[Change]) -> int:
        raise NotImplementedError

    @api.delete("orders/{order}")
    async def remove(self, order: int) -> None:
        raise NotImplementedError


async def number(response: Response) -> int:
    return mapper.load(await response.json(), int)


async def nothing(response: Response) -> None:
    await response.read()


class Calls:
    def __init__(self, base_url: str = ROOT):
        self.base = base_url.rstrip("/")

    def find(self, since: date, states: list[State], size: int) -> Call[int]:
        params = MultiDict[str | int | float]({"since": since.isoformat()})
        for state in states:
            params.add("states", state.value)
        params["page[size]"] = str(size)
        return Call(Request(f"{self.base}/orders/", params=params), number)

    def read(self, ref: str, details: bool) -> Call[int]:
        if ref in ("", ".", ".."):
            raise ValueError("invalid ref")
        url = f"{self.base}/orders/{quote(ref, safe='')}.json"
        return Call(Request(url, params={"details": str(details).lower()}), number)

    def report(self, day: date, ids: list[int]) -> Call[int]:
        url = f"{self.base}/report/{day.isoformat()}"
        params: dict[str, str | int | float] = {"ids": ",".join(map(str, ids))} if ids else {}
        return Call(Request(url, params=params), number)

    def recent(self, shop: UUID, after: datetime, price: float) -> Call[int]:
        params: dict[str, str | int | float] = {"after": after.isoformat(), "price": str(price)}
        return Call(Request(f"{self.base}/shops/{shop}/orders", params=params), number)

    def _write(self, method: str, path: str, data: Change, *, form: bool = False) -> Call[int]:
        request = Request(self.base + path, method=method, retryable=False)
        if form:
            request.data = {k: str(v) for k, v in asdict(data).items()}
        else:
            request.json_data = mapper.dump(data, Change)
        return Call(request, number)

    def create(self, data: Change) -> Call[int]:
        return self._write("POST", "/orders", data)

    def replace(self, order: int, data: Change) -> Call[int]:
        return self._write("PUT", f"/orders/{order}", data)

    def label(self, order: int, data: Change) -> Call[int]:
        return self._write("PUT", f"/orders/{order}/label", data, form=True)

    def update(self, order: int, data: Change) -> Call[int]:
        return self._write("PATCH", f"/orders/{order}", data)

    def edit_label(self, order: int, data: Change) -> Call[int]:
        return self._write("PATCH", f"/orders/{order}/label", data, form=True)

    def remove(self, order: int) -> Call[None]:
        return Call(Request(f"{self.base}/orders/{order}", method="DELETE", retryable=False), nothing)
