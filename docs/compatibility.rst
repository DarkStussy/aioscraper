Compatibility policy
====================

The public API covers three areas.

- The names listed in the :doc:`api` reference.
- The documented ``SESSION_*``, ``SCHEDULER_*``, ``EXECUTION_*`` and
  ``PIPELINE_*`` environment variables.
- The flags and exit codes in the :doc:`cli` reference.

Other importable names are internal and may change in any release.

Versioning
----------

Before 1.0, releases can change or remove public APIs without a deprecation
period. The :doc:`changelog` marks these changes as **BREAKING** and
explains how to migrate.

Starting with 1.0, Recadero follows
`Semantic Versioning <https://semver.org/>`_. A deprecated API will
continue to work for at least two minor releases and emit a
``DeprecationWarning`` naming its replacement. Removal can happen only
in a subsequent major release.

Python and HTTP clients
-----------------------

``project.requires-python`` in ``pyproject.toml`` defines the supported
Python versions. Recadero supports each version at least until its
`end of life <https://devguide.python.org/versions/>`_. Minor releases
may raise the minimum supported versions of HTTP clients.

All backends share the same scheduling, retry, rate limiting, body size,
middleware and pipeline behavior. They expose the same
:class:`Response <recadero.types.session.Response>` interface and
:ref:`transport errors <transport-errors>`. See :doc:`backends` for
differences in proxy support, redirects, authentication and decoding.
