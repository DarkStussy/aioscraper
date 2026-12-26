from dataclasses import replace

from recadero.config import Config, RequestRetryConfig
from recadero.core import Recadero
from recadero.core.errors import RunResult
from recadero.types import Entrypoint

from .server import MockServer

_NO_RETRIES = RequestRetryConfig(enabled=False)


class MockRecadero(Recadero):
    def __init__(self, *entrypoints: Entrypoint, server: MockServer, http_backend: str):
        super().__init__(*entrypoints, config=Config())
        self._server = server
        self._http_backend = http_backend

    @property
    def server(self) -> MockServer:
        return self._server

    async def wait(self, timeout: float | None = None) -> RunResult:
        # rebuilt rather than mutated: SessionConfig() is the shared default of every Config()
        session = replace(self.config.session, http_backend=self._http_backend)
        # a test that says nothing about retries is asserting one attempt
        if session.retry == RequestRetryConfig():
            session = replace(session, retry=_NO_RETRIES)

        self.config = replace(self.config, session=session)
        return await super().wait(timeout)
