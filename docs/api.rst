API reference
=============

Import the application, request and response types, and runner directly
from ``recadero``. The reference below shows the modules where each name
is defined.

.. code-block:: python

   from recadero import Call, Client, Fetch, File, Pipeline, Recadero, Request, Response, Router, RunResult
   from recadero import Limit, Schedule, ScheduleRequest, each, run
   from recadero.config import Config, SchedulerConfig, SessionConfig
   from recadero.types import ItemHandler, RequestHandler

See :doc:`compatibility` for the versioning policy.

Core
----

.. autoclass:: recadero.core.client.Client
   :members:

.. autoclass:: recadero.core.app.Recadero
   :members:

.. autoclass:: recadero.core.router.Router
   :members:

.. autofunction:: recadero.core.each.each

.. autofunction:: recadero.core.runner.run

.. autoclass:: recadero.core.errors.RunResult
   :members:

.. autoclass:: recadero.core.errors.RunError

.. autodata:: recadero.core.app.Lifespan
.. autodata:: recadero.types.app.Entrypoint


Configuration
-------------

.. autoclass:: recadero.config.models.Config
.. autoclass:: recadero.config.models.SessionConfig
.. autoclass:: recadero.config.models.RequestRetryConfig
.. autoclass:: recadero.config.models.SchedulerConfig
.. autoclass:: recadero.config.models.ExecutionConfig
.. autoclass:: recadero.config.models.PipelineConfig
.. autoclass:: recadero.config.models.HttpBackend
.. autoclass:: recadero.config.models.BackoffStrategy
.. autoclass:: recadero.config.models.ErrorPolicy
.. autofunction:: recadero.config.loader.load_config


Request limits
--------------

.. autoclass:: recadero.limits.Limit
   :members: every, window, concurrent, adaptive, by

.. autoclass:: recadero.limits.Bound
.. autodata:: recadero.limits.Rule
.. autodata:: recadero.limits.Limits
.. autoexception:: recadero.limits.LimitError
.. autoexception:: recadero.limits.LimitConflict
.. autoexception:: recadero.limits.LimitCapacity
.. autoexception:: recadero.limits.RetryAfterTooLong

Session
-------

.. autoclass:: recadero.types.session.Request
.. autoclass:: recadero.types.session.Response
.. autoclass:: recadero.core.session.base.BaseRequestContextManager
   :special-members: __aenter__, __aexit__
.. autoclass:: recadero.core.session.base.BaseSession
.. autoclass:: recadero.core.session.aiohttp.AiohttpSession
.. autoclass:: recadero.core.session.httpx.HttpxSession
.. autoclass:: recadero.core.session.httpx2.Httpx2Session
.. autofunction:: recadero.core.session.factory.get_sessionmaker
.. autodata:: recadero.core.session.factory.SessionMaker
.. autodata:: recadero.core.session.factory.SessionMakerFactory
.. autodata:: recadero.core.session.factory.HttpClient
.. autoclass:: recadero.types.session.BasicAuth
.. autoclass:: recadero.types.session.File
.. autodata:: recadero.types.app.ShouldRetry
.. autofunction:: recadero.config.converters.parse_exception
.. autofunction:: recadero.config.converters.parse_ssl
.. autodata:: recadero.types.session.ScheduleRequest
.. autodata:: recadero.types.session.QueryParams
.. autodata:: recadero.types.session.RequestCookies
.. autodata:: recadero.types.session.RequestHeaders
.. autodata:: recadero.types.session.RequestFiles
.. autodata:: recadero.types.session.ResponseHeaders

Endpoints
---------

.. autoclass:: recadero.types.call.Call
.. autoclass:: recadero.types.call.Fetch
   :special-members: __call__
.. autoclass:: recadero.types.call.Schedule
   :members:
   :special-members: __call__
.. autodata:: recadero.types.call.CallHandler

Pipeline
--------

.. autoclass:: recadero.types.pipeline.Pipeline
   :special-members: __call__
.. autoclass:: recadero.types.pipeline.BasePipeline
.. autoclass:: recadero.types.pipeline.PipelineMiddleware
   :special-members: __call__
.. autoclass:: recadero.types.pipeline.GlobalPipelineMiddleware
   :special-members: __call__
.. autodata:: recadero.types.pipeline.ItemHandler
.. autodata:: recadero.types.pipeline.PipelineMiddlewareStage
.. autodata:: recadero.types.pipeline.GlobalPipelineMiddlewareFactory

Middleware
----------

.. autoclass:: recadero.types.middleware.RequestHandler
   :special-members: __call__
.. autoclass:: recadero.types.middleware.RequestMiddleware
   :special-members: __call__
.. autodata:: recadero.types.middleware.RequestMiddlewareFactory

Middleware and pipeline registration
------------------------------------

.. autoclass:: recadero.holders.middleware.MiddlewareHolder
   :members:
   :special-members: __call__

.. autoclass:: recadero.holders.pipeline.PipelineHolder
   :members:
   :special-members: __call__

Exceptions
----------

.. autoclass:: recadero.exceptions.RecaderoError
.. autoclass:: recadero.exceptions.ClientException
.. autoclass:: recadero.exceptions.ClientClosed
.. autoclass:: recadero.exceptions.HTTPException
.. autoclass:: recadero.exceptions.TransportError
.. autoclass:: recadero.exceptions.TransportTimeout
.. autoclass:: recadero.exceptions.ConnectionFailed
.. autoclass:: recadero.exceptions.DNSError
.. autoclass:: recadero.exceptions.ProxyError
.. autoclass:: recadero.exceptions.TLSError
.. autoclass:: recadero.exceptions.TooManyRedirects
.. autoclass:: recadero.exceptions.InvalidURL
.. autoclass:: recadero.exceptions.ResponseTooLarge
.. autoclass:: recadero.exceptions.StreamConsumed
.. autoclass:: recadero.exceptions.UnsupportedRequestOption
.. autoclass:: recadero.exceptions.PipelineException
.. autoclass:: recadero.exceptions.StopItemProcessing
.. autoclass:: recadero.exceptions.StopMiddlewareProcessing
.. autoclass:: recadero.exceptions.InvalidRequestData
.. autoclass:: recadero.exceptions.CLIError
.. autoclass:: recadero.exceptions.ConfigValidationError

Typed API classes
-----------------

**Experimental.** The interface may change before version 1.0.

The public names in ``recadero.api`` are ``ServiceBuilder``, ``Api``, ``PublicApi``,
``Auth``, ``Mapper``, ``Dumper``, ``Loader``, ``get``, ``post``, ``put``, ``patch``, ``delete``, ``Endpoint``, ``Bound``, ``Query``,
``Header``, ``Body``, ``Form``, ``Reply``, ``Problem``, ``ApiError``,
``DecodeError`` and ``NoCookies``.
See :doc:`concepts/account-api` for declarations, error handling and session isolation.
