API
===

Core
----

.. autoclass:: recado.core.scraper.AIOScraper
   :members:
   :special-members: __call__

.. autofunction:: recado.core.runner.run_scraper

.. autoclass:: recado.core.errors.RunResult
   :members:

.. autoclass:: recado.core.errors.ScraperError

.. autodata:: recado.core.scraper.Lifespan
.. autodata:: recado.types.scraper.Scraper


Configuration
-------------

.. autoclass:: recado.config.models.Config
.. autoclass:: recado.config.models.SessionConfig
.. autoclass:: recado.config.models.RequestRetryConfig
.. autoclass:: recado.config.models.SchedulerConfig
.. autoclass:: recado.config.models.ExecutionConfig
.. autoclass:: recado.config.models.PipelineConfig
.. autoclass:: recado.config.models.HttpBackend
.. autoclass:: recado.config.models.BackoffStrategy
.. autoclass:: recado.config.models.RateLimitConfig
.. autoclass:: recado.config.models.AdaptiveRateLimitConfig
.. autoclass:: recado.config.models.ErrorPolicy
.. autofunction:: recado.config.loader.load_config


Session
-------

.. autoclass:: recado.core.session.base.BaseRequestContextManager
   :special-members: __aenter__, __aexit__
.. autoclass:: recado.core.session.base.BaseSession
.. autoclass:: recado.core.session.aiohttp.AiohttpSession
.. autoclass:: recado.core.session.httpx.HttpxSession
.. autoclass:: recado.core.session.httpx2.Httpx2Session
.. autofunction:: recado.core.session.factory.get_sessionmaker
.. autodata:: recado.core.session.factory.SessionMaker
.. autodata:: recado.core.session.factory.SessionMakerFactory
.. autodata:: recado.core.session.factory.HttpClient
.. autoclass:: recado.types.session.Request
.. autoclass:: recado.types.session.Response
.. autoclass:: recado.types.session.BasicAuth
.. autoclass:: recado.types.session.File
.. autoclass:: recado.types.scraper.GroupPolicy
.. autodata:: recado.types.scraper.GroupBy
.. autodata:: recado.types.scraper.ShouldRetry
.. autofunction:: recado.config.converters.parse_exception
.. autofunction:: recado.config.converters.parse_ssl
.. autodata:: recado.types.session.ScheduleRequest
.. autodata:: recado.types.session.QueryParams
.. autodata:: recado.types.session.RequestCookies
.. autodata:: recado.types.session.RequestHeaders
.. autodata:: recado.types.session.RequestFiles
.. autodata:: recado.types.session.ResponseHeaders

Pipeline
--------

.. autoclass:: recado.types.pipeline.Pipeline
   :special-members: __call__
.. autoclass:: recado.types.pipeline.BasePipeline
.. autoclass:: recado.types.pipeline.PipelineMiddleware
   :special-members: __call__
.. autoclass:: recado.types.pipeline.GlobalPipelineMiddleware
   :special-members: __call__
.. autodata:: recado.types.pipeline.ItemHandler
.. autodata:: recado.types.pipeline.PipelineMiddlewareStage
.. autodata:: recado.types.pipeline.GlobalPipelineMiddlewareFactory

Middleware
----------

.. autoclass:: recado.types.middleware.RequestHandler
   :special-members: __call__
.. autoclass:: recado.types.middleware.RequestMiddleware
   :special-members: __call__
.. autodata:: recado.types.middleware.RequestMiddlewareFactory

Holders
-------

.. autoclass:: recado.holders.middleware.MiddlewareHolder
   :members:
   :special-members: __call__

.. autoclass:: recado.holders.pipeline.PipelineHolder
   :members:
   :special-members: __call__

Exceptions
----------

.. autoclass:: recado.exceptions.AIOScraperException
.. autoclass:: recado.exceptions.ClientException
.. autoclass:: recado.exceptions.HTTPException
.. autoclass:: recado.exceptions.TransportError
.. autoclass:: recado.exceptions.TransportTimeout
.. autoclass:: recado.exceptions.ConnectionFailed
.. autoclass:: recado.exceptions.DNSError
.. autoclass:: recado.exceptions.ProxyError
.. autoclass:: recado.exceptions.TLSError
.. autoclass:: recado.exceptions.TooManyRedirects
.. autoclass:: recado.exceptions.InvalidURL
.. autoclass:: recado.exceptions.ResponseTooLarge
.. autoclass:: recado.exceptions.StreamConsumed
.. autoclass:: recado.exceptions.UnsupportedRequestOption
.. autoclass:: recado.exceptions.PipelineException
.. autoclass:: recado.exceptions.StopItemProcessing
.. autoclass:: recado.exceptions.StopMiddlewareProcessing
.. autoclass:: recado.exceptions.InvalidRequestData
.. autoclass:: recado.exceptions.CLIError
.. autoclass:: recado.exceptions.ConfigValidationError
