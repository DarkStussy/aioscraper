from contextlib import asynccontextmanager
from typing import Any

import aiohttp
import httpx
import httpx2

from recadero import Call, Client, Limit, Request
from recadero.config import Config, HttpBackend, RequestRetryConfig, SchedulerConfig, SessionConfig
from tests.test_calls import API, parse_text


def gate_of(client: Client):
    assert client._manager is not None
    return client._manager._gate


def endpoint(path, limit=(), **kw):
    return Call(Request(API + "/" + path, limit=limit, **kw), parse_text)


def memory(session, **kw):
    return Client(sessionmaker_factory=lambda _: lambda: session, **kw)


def pace(key="A", period=0.08, name="export"):
    return Limit.every(name, seconds=period).by(key)


CFG = Config(
    session=SessionConfig(
        http_backend=HttpBackend.AIOHTTP, retry=RequestRetryConfig(attempts=1, base_delay=0.001, max_retry_after=2)
    )
)


BACKENDS = ["aiohttp", "httpx", "httpx2"]


def cfg(backend, cap: float = 2, workers=64):
    return Config(
        session=SessionConfig(
            http_backend=HttpBackend(backend),
            retry=RequestRetryConfig(attempts=2, base_delay=0.002, max_retry_after=cap),
        ),
        scheduler=SchedulerConfig(concurrent_requests=workers),
    )


@asynccontextmanager
async def borrowed(backend, n):
    if backend == "aiohttp":
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=n)) as session:
            before = list(session.trace_configs)
            async with Client(http_client=session) as c:
                yield c
            assert session.trace_configs == before
            assert not session.closed
    else:
        lib: Any = httpx if backend == "httpx" else httpx2
        async with lib.AsyncClient(trust_env=False, limits=lib.Limits(max_connections=n)) as session:
            async with Client(http_client=session) as c:
                yield c
            assert not session.is_closed


def check_spacing(times, period, n=1, tolerance=0.003):
    assert len(times) > n
    assert min(t1 - t0 for t0, t1 in zip(times, times[n:], strict=False)) >= period - tolerance


def clear(g):
    assert not g.waiters
    assert not g.index
    assert not g.lanes
    assert all(s.busy == s.active == 0 for s in g.states.values())
