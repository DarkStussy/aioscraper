"""Share one Recadero client across routes in a FastAPI worker.

From the repository root, install the optional dependencies and run the service.

    python -m pip install fastapi uvicorn
    python -m uvicorn examples.web_client:app
    curl localhost:8000/repos/django/django
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus

from fastapi import FastAPI, HTTPException, Request

from examples.stars import stars
from recadero import Client
from recadero.exceptions import ClientException
from recadero.exceptions import HTTPException as UpstreamError


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with Client() as client:
        app.state.client = client
        yield


app = FastAPI(lifespan=lifespan)


@app.get("/repos/{owner}/{repo}")
async def read_repo(request: Request, owner: str, repo: str) -> dict[str, int]:
    client: Client = request.app.state.client
    try:
        async with asyncio.timeout(10):
            count = await client.fetch(stars, f"{owner}/{repo}")
    except TimeoutError as error:
        raise HTTPException(504, "GitHub timed out") from error
    except ClientException as error:
        if isinstance(error, UpstreamError) and error.status_code == HTTPStatus.NOT_FOUND:
            raise HTTPException(404, "Repository not found") from error
        raise HTTPException(502, "GitHub request failed") from error

    return {"stars": count}
