deCONZ |Chat Status|
====================
Python library wrapping `deCONZ Rest API`_ for Home-Assistant.

This implementation should cover most devices supported by deCONZ, if that is not the case please create an issue with debug logs and we will get it supported.

Only host address and API key are necessary for normal operations.

Usage and lifecycle
-------------------

Provide an existing ``aiohttp.ClientSession`` and load the gateway state before
starting the WebSocket:

.. code-block:: python

   import asyncio

   import aiohttp
   from pydeconz import DeconzSession


   async def main() -> None:
       async with aiohttp.ClientSession() as session:
           gateway = DeconzSession(session, "gateway.local", 80, "api-key")
           try:
               await gateway.refresh_state()
               gateway.start()
               await asyncio.Event().wait()
           finally:
               await gateway.async_close()


   asyncio.run(main())

``DeconzSession`` borrows the HTTP session; the caller is responsible for
closing it. Utility requests also release compatible responses without closing
the caller-owned session, and log a warning if a response cannot be released.
``gateway.connection_config`` contains the connection
settings; ``gateway.config`` contains the gateway's reported configuration. Existing
``session``, ``host``, ``port`` and ``api_key`` attributes remain mutable.
``start()`` and ``close()`` are synchronous: ``start()`` schedules
the WebSocket connection, and ``close()`` stops it and supersedes outstanding
retry-enabled commands without waiting for shutdown. Use
``await gateway.async_close()`` to wait for WebSocket connection and callback
tasks to finish. If one WebSocket cleanup fails, it waits for the other stopped
connections before raising the error; additional failures are logged. It does
not wait for in-flight HTTP
requests; the caller must manage those before closing the HTTP session.
Cancelling ``async_close()``
does not interrupt WebSocket cleanup; call it again to wait for cleanup before
closing the HTTP session. Undelivered WebSocket messages are discarded when
stopping. Calling
``start()`` again while it is already started does not create another
connection. The WebSocket port is taken from the gateway configuration
loaded by ``refresh_state()``, or can be supplied to
``start(websocketport=...)``.

Resource handlers such as ``gateway.lights.lights`` retain existing resource
objects when their state is updated. Resource callbacks can be registered with
``register_callback()`` and removed with ``remove_callback()``, or registered
with ``subscribe()``, which returns an unsubscribe function. Resource callbacks
are synchronous and receive no arguments. Resource and event unsubscribe
functions may be called more than once. Each
subscription can be removed independently, even when the same callback was
registered multiple times. Once a resource, handler or event is unsubscribed,
keeping its unsubscribe function does not itself retain its handler or callback.
Event delivery uses the subscriptions present when dispatch starts, so changes
during a callback apply to the next event.
Exceptions from individual resource callbacks are logged and do not prevent
later resource callbacks or handler notifications. Logs include the exception
type but not its message, which might contain sensitive data. Handler and
event subscription exceptions still propagate and stop their dispatch.
Updates merge partial data into the mutable ``raw`` mapping and set
``changed_keys`` to the top-level keys and their immediate dictionary keys,
even when a nested section is new; those keys do not necessarily have new
values.
Handler subscriptions receive an event type and resource ID. They can filter
by event type and by one or more resource IDs, and their unsubscribe functions
may be called more than once. Each subscription receives a matching event once,
even when its ID filters overlap; separately registered callbacks remain
independent. Events with an unknown resource or event type are logged and
ignored.

The cache is not currently reconciled after a WebSocket reconnect, and a
refresh does not remove resources absent from the response. A connection
status notification therefore does not guarantee that the cache is current.
The library uses HTTP, so API keys and payloads are sent without transport
encryption. Review logs before sharing them.

Cancelling a command during a bridge-busy retry propagates cancellation. A
new ``request_with_retry()`` call for the same path supersedes older pending
retries. If an older in-flight request subsequently reports the bridge is
busy, it is not retried. A request already sent to the gateway cannot be
undone. ``close()`` also supersedes pending retries and prevents in-flight
retry-enabled commands from retrying if they subsequently report the bridge
is busy. Superseded calls return an empty dictionary rather than a gateway
response, except that an older call superseded by a newer same-path call can
still raise ``BridgeBusy`` if it has exhausted its retries. Calls to
``request()`` do not supersede retries. If connection settings are changed
while retries are active, call ``close()`` first to prevent commands from
being retried with the new settings.

For opt-in response checking, use ``await gateway.request_checked(method,
path, json)``. It checks the HTTP status and every top-level deCONZ result,
and does not retry. HTTP errors, deCONZ error results, and non-JSON or invalid
JSON responses raise ``CheckedResponseError``. Its ``status`` is the HTTP
status and ``response`` contains the parsed response, or ``None`` if it could
not be parsed. The response can contain sensitive data. A response containing
both success and error results indicates a partial operation; inspect it
before deciding whether to retry. Existing ``request()`` and resource command
methods keep their previous response handling.

**Acknowledgements**
 * Mattias Flodins custom deCONZ component was a great source of inspiration.
 * Maija Vilkina and her blog `Snillevilla`_ has been a huge help in getting deCONZ up and running.
 * Thanks to donnib, dkmh, simonporter007, kroimon, Henrik Nilsson for requesting and verifying functionality!
 * Special thanks to Dresden Elektronik for sponsoring with extra Conbee and Raspbee hardware.

.. |Chat Status| image:: https://img.shields.io/discord/330944238910963714.svg
   :target: https://discord.gg/c6pvg8a
.. _`deCONZ Rest API`: https://dresden-elektronik.github.io/deconz-rest-doc/
.. _`Snillevilla`: https://snillevilla.se/

Development
-----------

To set up the repository for development, run:

.. code-block:: bash

   ./script/setup.sh

The optional ``requirements`` extra provides exact runtime dependency versions; project development and CI lock these dependencies with ``uv.lock``. The setup script installs ``uv`` if needed, manages a project-local Python installation and virtual environment, synchronizes locked runtime extras and test/development dependency groups, and installs prek hooks. The root-level ``setup.sh`` remains available as a compatibility entrypoint.

Run the isolated CI checks locally with:

.. code-block:: bash

   ./script/check.sh

This verifies the lockfile, linting, formatting, typing, tests, and an installed wheel including its CLI and ``py.typed`` marker.
Pytest runs with two parallel workers by default, including in CI, this check,
and the VS Code test task. Run the full suite locally with
``uv run --locked pytest tests --doctest-modules``. Use ``-n 0`` to run
serially, for example when debugging individual tests.

Maintenance commands:

.. code-block:: bash

   ./script/bump_dependencies.sh        # Update dependency bounds and uv.lock locally
   ./script/bump_dependencies.sh --pr   # Validate and publish dependency updates
   ./script/bump_version.sh             # Update dependencies and open a version PR
   uv run --locked python script/check_install.py

Dependency updates select stable releases compatible with the minimum supported Python. Review all resulting changes, especially major-version updates. The publication commands validate in an isolated environment before committing or pushing; they require an up-to-date checkout, Git, an authenticated GitHub CLI, and ``origin`` pointing to this GitHub repository. Version bumps must start from a clean, up-to-date ``master`` branch. Dependency publication can also update the existing open same-repository PR for the current branch; only ``pyproject.toml`` and ``uv.lock`` may have changes, and partially staged edits must be resolved first. Creating a PR does not publish a release or upload to PyPI.
