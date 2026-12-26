"""Local catalog for catalog_sync.py. Run with python examples/catalog_api.py."""

from aiohttp import web

PAGE_SIZE = 6
PRODUCTS = [{"id": i, "name": f"Product {i}", "price_cents": 100 + i} for i in range(1, 26)]


async def products(request: web.Request) -> web.Response:
    cursor = request.query.get("cursor", "0")
    if not cursor.isdecimal():
        raise web.HTTPBadRequest(text="Invalid cursor")

    start = int(cursor)
    end = start + PAGE_SIZE
    return web.json_response(
        {
            "items": PRODUCTS[start:end],
            "next_cursor": str(end) if end < len(PRODUCTS) else None,
        }
    )


def create_api() -> web.Application:
    api = web.Application()
    api.router.add_get("/products", products)
    return api


if __name__ == "__main__":
    web.run_app(create_api(), host="127.0.0.1", port=8080)
