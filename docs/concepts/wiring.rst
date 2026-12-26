Wiring entrypoints and dependencies
===================================

Shared resources - database clients, API clients, settings objects - are registered once on the app and reach your entrypoints, callbacks, errbacks, middleware factories and pipeline middleware factories as arguments.

How it works
------------

1. Register with ``add_dependencies(**kwargs)``, usually from a lifespan.
2. Name the ones you want as parameters of your function.
3. `recadero` inspects the signature and passes the ones whose names match.

Matching is **by parameter name only** - the type hint is documentation, not part of the lookup. A parameter whose name matches nothing registered is simply not passed, so a parameter without a default makes the call fail with ``TypeError``.

Entrypoints
-----------
:meth:`entrypoint <recadero.core.app.Recadero.entrypoint>`: Register one async callable as an entrypoint and return it, so it works as a decorator. Call it again for each further entrypoint; they all run concurrently.

Dependencies
------------
:meth:`add_dependencies <recadero.core.app.Recadero.add_dependencies>`: Register objects under the names they will be injected by. Calling it again adds to what is registered, and reuses a name to replace it.

Example
-------

.. code-block:: python

    from dataclasses import dataclass
    from recadero import Recadero, Request, ScheduleRequest


    app = Recadero()


    @dataclass
    class Config:
        github_token: str
        api_base_url: str


    class MetricsClient:
        async def counter(self, metric: str, value: float = 1.0):
            print(f"Metric: {metric} = {value}")

        async def close(self): ...


    @dataclass(slots=True)
    class RepoStats:
        name: str
        stars: int


    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest, config: Config):
        await schedule_request(
            Request(
                url=f"{config.api_base_url}/repos/python/cpython",
                headers={"Authorization": f"token {config.github_token}"},
            )
        )


    # Middleware: factory receives injected metrics dependency
    @app.middleware
    def request_metrics(metrics: MetricsClient):
        async def middleware(call_next, request):
            await metrics.counter("request_started")
            try:
                response = await call_next(request)
            except Exception:
                await metrics.counter("request_ended")
                raise
            await metrics.counter("request_ended")
            return response

        return middleware


    @app.lifespan
    async def lifespan(app: Recadero):
        config = Config(github_token="ghp_xxxx", api_base_url="https://api.github.com")
        metrics = MetricsClient()

        # injected by these parameter names
        app.add_dependencies(config=config, metrics=metrics)

        try:
            yield  # the app runs here
        finally:
            await metrics.close()


Rules
-----

1. **Names, not types**: ``config: Config`` is injected because ``add_dependencies(config=...)`` used the name ``config``. Renaming the parameter breaks the match; changing the annotation does not.

2. **Always available**: three dependencies are registered by the framework itself:

   - ``schedule_request: ScheduleRequest`` - schedule further requests
   - ``pipeline: Pipeline`` - send items into the pipelines
   - ``config: Config`` - the run's configuration, unless you registered your own ``config``

3. **Callbacks also get the request**: ``response`` and ``request`` reach a callback, ``exc`` and ``request`` an errback, alongside anything in ``Request.cb_kwargs``.

4. **Nothing matched**: an unmatched parameter is left out of the call, so give it a default unless you mean the call to fail.

5. **Reserved names**: ``request``, ``response``, ``exc``, ``result``, ``schedule_request``, ``schedule`` and ``pipeline`` are the framework's; ``result`` and ``schedule`` are not passed to anything yet. ``add_dependencies`` raises ``ValueError`` on them, and so does a ``Request`` whose ``cb_kwargs`` takes one of the first four. ``cb_kwargs`` is checked again when the request is scheduled, sent and handed to its callback, so a name added later fails the same way; an ``errback`` runs without it. ``config`` is the exception: registering it replaces the framework's for the whole run. Precedence, highest to lowest: framework callback arguments, ``cb_kwargs``, injected dependencies.

Registering in a lifespan is what ties setup to teardown; see :doc:`lifespan`. In tests, ``add_dependencies`` is also how you swap a client for a fake:

.. code-block:: python

   mock_db = MockDatabase()
   app.add_dependencies(db_pool=mock_db)
