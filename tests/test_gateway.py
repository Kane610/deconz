"""Test pydeCONZ session class.

pytest --cov-report term-missing --cov=pydeconz.gateway tests/test_gateway.py
"""

from asyncio import CancelledError, Event, create_task, gather, shield, sleep, wait_for
from json import JSONDecodeError
import logging
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest

from pydeconz import (
    ERRORS,
    BridgeBusy,
    CheckedResponseError,
    DeconzSession,
    RequestError,
    ResponseError,
    pydeconzException,
)
from pydeconz.cli import cli, main
from pydeconz.models import ResourceGroup
from pydeconz.models.alarm_system import AlarmSystemArmState
from pydeconz.models.event import EventType
from pydeconz.websocket import Signal, State


@pytest.fixture
def count_subscribers(deconz_session) -> int:
    """Count the amount of subscribers in all handlers."""

    def calculate():
        """Count subscribers."""
        subscribers = 0

        def calc(subscriber_filters) -> int:
            """Calculate subscriber per filter."""
            count = 0
            for filter in subscriber_filters.values():
                count += len(filter)
            return count

        subscribers += calc(deconz_session.alarm_systems._subscribers)
        subscribers += calc(deconz_session.groups._subscribers)
        subscribers += calc(deconz_session.scenes._subscribers)

        for light in deconz_session.lights._handlers:
            subscribers += calc(light._subscribers)

        for sensor in deconz_session.sensors._handlers:
            subscribers += calc(sensor._subscribers)

        return subscribers

    return calculate


async def test_websocket_not_setup(deconz_session, mock_wsclient):
    """Test websocket method is not set up if websocket port is not provided."""
    deconz_session.start()
    assert not deconz_session.websocket
    mock_wsclient.assert_not_called()


async def test_connection_configuration_preserves_mutable_attributes(deconz_session):
    """Keep legacy attributes and connection settings in sync."""
    config = deconz_session.connection_config
    assert config.session is deconz_session.session
    assert (config.host, config.port, config.api_key) == ("host", 80, "apikey")
    assert "apikey" not in repr(config)

    original_session = deconz_session.session
    replacement_session = Mock(spec=aiohttp.ClientSession)
    deconz_session.session = replacement_session
    assert config.session is replacement_session
    deconz_session.session = original_session

    deconz_session.connection_config.host = "new-host"
    deconz_session.port = 8080
    deconz_session.api_key = "new-key"
    assert (config.host, config.port, config.api_key) == ("new-host", 8080, "new-key")

    config.host = "another-host"
    config.port = 8081
    config.api_key = "another-key"
    assert (deconz_session.host, deconz_session.port, deconz_session.api_key) == (
        "another-host",
        8081,
        "another-key",
    )


async def test_requests_use_updated_connection_settings(
    deconz_session, mock_aioresponse
):
    """Use updated host, port, key and HTTP session for subsequent requests."""
    original_session = deconz_session.session
    deconz_session.host = "new-host"
    deconz_session.port = 8080
    deconz_session.api_key = "new-key"
    mock_aioresponse.get(
        "http://new-host:8080/api/new-key",
        payload={"result": "success"},
    )

    async with aiohttp.ClientSession() as replacement_session:
        deconz_session.session = replacement_session
        with patch.object(original_session, "request", side_effect=AssertionError):
            assert await deconz_session.request("get", "") == {"result": "success"}
    deconz_session.session = original_session


async def test_websocket_setup(deconz_session, mock_wsclient):
    """Test websocket methods work."""
    deconz_session.start(websocketport=443)
    mock_wsclient.assert_called()
    deconz_session.websocket.start.assert_called()

    deconz_session.close()
    deconz_session.websocket.stop.assert_called()


async def test_borrowed_session_and_host_change(
    deconz_session, mock_wsclient, mock_aioresponse
):
    """Keep the caller's HTTP session open when restarting with a new host."""
    first_websocket, second_websocket = Mock(), Mock()
    mock_wsclient.side_effect = [first_websocket, second_websocket]

    assert deconz_session.start(websocketport=443) is None
    assert deconz_session.close() is None
    first_websocket.stop.assert_called_once()
    assert not deconz_session.session.closed

    deconz_session.host = "new-host"
    assert deconz_session.start(websocketport=443) is None
    assert mock_wsclient.call_args.args[:3] == (
        deconz_session.session,
        "new-host",
        443,
    )
    second_websocket.start.assert_called_once()

    mock_aioresponse.get(
        "http://new-host:80/api/apikey",
        payload={"result": "success"},
    )
    assert await deconz_session.request("get", "") == {"result": "success"}
    deconz_session.close()
    second_websocket.stop.assert_called_once()
    assert not deconz_session.session.closed


async def test_repeated_start_keeps_existing_websocket(deconz_session, mock_wsclient):
    """Starting twice must not replace a live WebSocket client."""
    deconz_session.start(websocketport=443)
    websocket = deconz_session.websocket
    deconz_session.start(websocketport=443)

    mock_wsclient.assert_called_once()
    assert deconz_session.websocket is websocket
    websocket.start.assert_called_once()
    deconz_session.close()


async def test_async_close_waits_for_websocket(deconz_session, mock_wsclient):
    """Wait for WebSocket tasks without closing the borrowed HTTP session."""
    mock_wsclient.return_value.wait_closed = AsyncMock()
    deconz_session.start(websocketport=443)

    await deconz_session.async_close()

    mock_wsclient.return_value.stop.assert_called_once()
    mock_wsclient.return_value.wait_closed.assert_awaited_once()
    assert not deconz_session.session.closed


async def test_async_close_waits_for_websocket_from_previous_host():
    """Wait for an old connection still shutting down after a host change."""
    receiving_first, receiving_second = Event(), Event()
    closing_first, closing_second = Event(), Event()
    release_first = Event()

    class Connection:
        def __init__(self, receiving, closing, release=None):
            self.receiving = receiving
            self.closing = closing
            self.release = release

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            self.closing.set()
            if self.release:
                await self.release.wait()
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            self.receiving.set()
            await Event().wait()
            raise StopAsyncIteration

    session = Mock()
    session.ws_connect.side_effect = [
        Connection(receiving_first, closing_first, release_first),
        Connection(receiving_second, closing_second),
    ]
    gateway = DeconzSession(session, "host", 80, "key")
    gateway.start(websocketport=443)
    await wait_for(receiving_first.wait(), timeout=1)
    gateway.close()
    await wait_for(closing_first.wait(), timeout=1)
    gateway.host = "new-host"
    gateway.start(websocketport=443)
    await wait_for(receiving_second.wait(), timeout=1)

    close_task = create_task(gateway.async_close())
    try:
        await wait_for(closing_second.wait(), timeout=1)
        with pytest.raises(TimeoutError):
            await wait_for(shield(close_task), timeout=0.05)
    finally:
        release_first.set()
        await wait_for(close_task, timeout=1)


async def test_async_close_waits_for_all_websockets_before_raising(
    deconz_session, mock_wsclient
):
    """A failure from one WebSocket must not leave another one shutting down."""
    first, second = Mock(), Mock()
    first.is_closed = second.is_closed = False
    failing_started, slow_started, release_failure, release_slow = (
        Event(),
        Event(),
        Event(),
        Event(),
    )

    async def failing_close():
        failing_started.set()
        await release_failure.wait()
        raise RuntimeError("cleanup failed")

    async def slow_close():
        slow_started.set()
        await release_slow.wait()

    first.wait_closed = AsyncMock(side_effect=failing_close)
    second.wait_closed = AsyncMock(side_effect=slow_close)
    mock_wsclient.side_effect = [first, second]
    deconz_session.start(websocketport=443)
    deconz_session.close()
    deconz_session.host = "new-host"
    deconz_session.start(websocketport=443)

    close_task = create_task(deconz_session.async_close())
    try:
        await wait_for(gather(failing_started.wait(), slow_started.wait()), timeout=1)
        release_failure.set()
        with pytest.raises(TimeoutError):
            await wait_for(shield(close_task), timeout=0.05)

        release_slow.set()
        with pytest.raises(RuntimeError, match="cleanup failed"):
            await wait_for(close_task, timeout=1)
        first.wait_closed.assert_awaited_once()
        second.wait_closed.assert_awaited_once()
        assert not deconz_session.session.closed
    finally:
        release_failure.set()
        release_slow.set()
        await wait_for(gather(close_task, return_exceptions=True), timeout=1)


async def test_async_close_logs_additional_websocket_failures(
    deconz_session, mock_wsclient, caplog
):
    """Report multiple cleanup failures without logging exception messages."""
    first, second = Mock(), Mock()
    first.is_closed = second.is_closed = False
    first.wait_closed = AsyncMock(side_effect=ValueError("first"))
    second.wait_closed = AsyncMock(side_effect=RuntimeError("sensitive-test-detail"))
    mock_wsclient.side_effect = [first, second]
    deconz_session.start(websocketport=443)
    deconz_session.close()
    deconz_session.start(websocketport=443)
    caplog.set_level(logging.ERROR, logger="pydeconz.gateway")

    with pytest.raises(ValueError, match="first"):
        await deconz_session.async_close()

    assert "Additional WebSocket cleanup failed (RuntimeError)" in caplog.text
    assert "sensitive-test-detail" not in caplog.text


@pytest.mark.parametrize("concurrent_waiter", [False, True])
async def test_cancelling_async_close_does_not_interrupt_websocket_cleanup(
    concurrent_waiter,
):
    """Cancellation of the waiter must not cancel WebSocket cleanup again."""
    receiving, closing, release, interrupted = Event(), Event(), Event(), Event()

    class Connection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            closing.set()
            try:
                await release.wait()
            except CancelledError:
                interrupted.set()
                raise
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            receiving.set()
            await Event().wait()
            raise StopAsyncIteration

    session = Mock()
    session.ws_connect.return_value = Connection()
    gateway = DeconzSession(session, "host", 80, "key")
    gateway.start(websocketport=443)
    await wait_for(receiving.wait(), timeout=1)
    first_close = create_task(gateway.async_close())
    second_close = None
    try:
        await wait_for(closing.wait(), timeout=1)
        if concurrent_waiter:
            second_close = create_task(gateway.async_close())
            await sleep(0)
        first_close.cancel()
        with pytest.raises(CancelledError):
            await first_close

        assert not interrupted.is_set()
        assert not gateway.websocket.is_closed
        if second_close is None:
            second_close = create_task(gateway.async_close())
        with pytest.raises(TimeoutError):
            await wait_for(shield(second_close), timeout=0.05)
        release.set()
        await wait_for(second_close, timeout=1)
        assert gateway.websocket.is_closed
        assert not interrupted.is_set()
    finally:
        release.set()
        if second_close is not None:
            await wait_for(gather(second_close, return_exceptions=True), timeout=1)
        await wait_for(gateway.async_close(), timeout=1)


async def test_websocket_config_provided_websocket_port(
    deconz_refresh_state, mock_wsclient
):
    """Test websocket methods work."""
    session = await deconz_refresh_state(config={"websocketport": 8080})

    session.start()
    mock_wsclient.assert_called()
    session.websocket.start.assert_called()

    session.close()
    session.websocket.stop.assert_called()


async def test_initial_state(deconz_session, deconz_refresh_state, count_subscribers):
    """Test refresh_state creates devices as expected."""
    assert count_subscribers() == 1  # Scene subscribed to groups

    unsub = deconz_session.subscribe(session_subscription := Mock())
    assert count_subscribers() == 38

    await deconz_refresh_state(
        alarm_systems={"0": {}},
        config={"bridgeid": "012345"},
        groups={
            "g1": {
                "id": "gid",
                "scenes": [{"id": "sc1", "name": "scene1"}],
                "lights": [],
            }
        },
        lights={"l1": {"type": "light"}},
        sensors={"s1": {"type": "ZHAPresence"}},
    )

    assert session_subscription.call_count == 4

    assert deconz_session.config.bridge_id == "012345"

    assert "0" in deconz_session.alarm_systems
    assert "g1" in deconz_session.groups
    assert "l1" in deconz_session.lights
    assert "g1_sc1" in deconz_session.scenes
    assert "s1" in deconz_session.sensors

    assert deconz_session.groups["g1"].id == "gid"
    assert deconz_session.groups["g1"].deconz_id == "/groups/g1"
    assert deconz_session.lights["l1"].deconz_id == "/lights/l1"
    assert deconz_session.scenes["g1_sc1"].deconz_id == "/groups/g1/scenes/sc1"
    assert deconz_session.sensors["s1"].deconz_id == "/sensors/s1"

    unsub()
    assert count_subscribers() == 1


async def test_get_api_key(mock_aioresponse, deconz_session):
    """Verify that get_api_key method can retrieve an api key."""
    api_key = "0123456789abc36"
    mock_aioresponse.post(
        "http://host:80/api",
        payload=[{"success": {"username": api_key}}],
    )

    assert await deconz_session.get_api_key() == api_key


async def test_refresh_state(deconz_refresh_state):
    """Test refresh_state creates devices as expected."""
    session = await deconz_refresh_state()

    assert session.config.bridge_id == "0000000000000000"
    assert len(session.alarm_systems.values()) == 0
    assert len(session.groups.values()) == 0
    assert len(session.lights.values()) == 0
    assert len(session.sensors.values()) == 0
    assert len(session.scenes.values()) == 0

    await deconz_refresh_state(
        alarm_systems={"0": {}},
        config={"bridgeid": "012345"},
        groups={
            "g1": {
                "id": "gid",
                "scenes": [{"id": "sc1", "name": "scene1"}],
                "lights": [],
            }
        },
        lights={"l1": {"type": "light"}},
        sensors={"s1": {"type": "ZHAPresence"}},
    )

    assert session.config.bridge_id == "012345"

    assert "0" in session.alarm_systems
    assert "g1" in session.groups
    assert "l1" in session.lights
    assert "g1_sc1" in session.scenes
    assert "s1" in session.sensors

    assert session.alarm_systems["0"].deconz_id == "/alarmsystems/0"
    assert session.groups["g1"].id == "gid"
    assert session.groups["g1"].deconz_id == "/groups/g1"
    assert session.lights["l1"].deconz_id == "/lights/l1"
    assert session.scenes["g1_sc1"].deconz_id == "/groups/g1/scenes/sc1"
    assert session.sensors["s1"].deconz_id == "/sensors/s1"


async def test_request(mock_aioresponse, deconz_session):
    """Test request method and all its exceptions."""
    mock_aioresponse.get(
        "http://host:80/api/apikey",
        content_type="application/json",
        payload={"result": "success"},
    )
    assert await deconz_session.request("get", "") == {"result": "success"}

    # Bad content type

    mock_aioresponse.get(
        "http://host:80/api/apikey/bad_content_type",
        content_type="http/text",
    )
    with pytest.raises(ResponseError):
        await deconz_session.request("get", "/bad_content_type")

    # Client error

    with (
        patch.object(
            deconz_session.session,
            "request",
            side_effect=aiohttp.client_exceptions.ClientError,
        ),
        pytest.raises(RequestError),
    ):
        await deconz_session.request("get", "/client_error")

    # Raise on error

    for error_code, error in ERRORS.items():
        mock_aioresponse.get(
            f"http://host:80/api/apikey/{error_code}",
            content_type="application/json",
            payload={
                "error": {"type": error_code, "address": "host", "description": ""}
            },
        )
        with pytest.raises(error):
            await deconz_session.request("get", f"/{error_code}")

    # Raise on error - Unknown error

    mock_aioresponse.get(
        "http://host:80/api/apikey/unknown",
        content_type="application/json",
        payload=[{"error": {"type": 0, "address": "host", "description": ""}}],
    )
    with pytest.raises(pydeconzException):
        await deconz_session.request("get", "/unknown")

    await deconz_session.session.close()


async def test_command_returns_gateway_response(mock_aioresponse, deconz_session):
    """Preserve the response returned by a successful resource command."""
    response = [{"success": {"/lights/1/state/on": True}}]
    mock_aioresponse.put(
        "http://host:80/api/apikey/lights/1/state",
        payload=response,
    )

    assert await deconz_session.lights.lights.set_state("1", on=True) == response


@pytest.mark.parametrize(
    "response",
    [
        [
            {"success": {"on": True}},
            {"error": {"type": 7, "description": "response-secret"}},
        ],
        [{"error": {"type": 7}}, {"success": {"on": True}}],
        {"error": {}},
    ],
)
async def test_checked_request_exposes_all_results(
    mock_aioresponse, deconz_session, response, caplog
):
    """Expose the full response when any result reports an error."""
    url = "http://host:80/api/apikey/lights/1/state"
    mock_aioresponse.put(url, payload=response)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(CheckedResponseError) as error:
        await deconz_session.request_checked("put", "/lights/1/state", {"on": True})

    assert error.value.status == 200
    assert error.value.response == response
    assert "apikey" not in str(error.value)
    assert "response-secret" not in str(error.value)
    assert "apikey" not in caplog.text
    assert "response-secret" not in caplog.text
    assert sum(len(calls) for calls in mock_aioresponse.requests.values()) == 1


async def test_checked_request_preserves_successful_response(
    mock_aioresponse, deconz_session
):
    """Return successful command data unchanged."""
    response = [{"success": {"/lights/1/state/on": True}}]
    mock_aioresponse.put(
        "http://host:80/api/apikey/lights/1/state",
        status=201,
        payload=response,
    )

    assert (
        await deconz_session.request_checked("put", "/lights/1/state", {"on": True})
        == response
    )


async def test_checked_request_reports_http_error(mock_aioresponse, deconz_session):
    """Expose status and parsed payload for an unsuccessful HTTP response."""
    response = {"message": "gateway-secret"}
    mock_aioresponse.get(
        "http://host:80/api/apikey/status", status=503, payload=response
    )

    with pytest.raises(CheckedResponseError) as error:
        await deconz_session.request_checked("get", "/status")

    assert error.value.status == 503
    assert error.value.response == response
    assert "gateway-secret" not in str(error.value)


async def test_checked_request_propagates_transport_failure(deconz_session):
    """Keep connection failures sanitized and distinct from response failures."""
    with (
        patch.object(
            deconz_session.session,
            "request",
            side_effect=aiohttp.ClientError("http://host:80/api/apikey"),
        ),
        pytest.raises(RequestError) as error,
    ):
        await deconz_session.request_checked("get", "")
    assert "apikey" not in str(error.value)


@pytest.mark.parametrize(
    ("status", "content_type", "body"),
    [
        (503, "text/plain", "unavailable"),
        (200, "text/plain", "not-json"),
        (200, "application/json", "{"),
    ],
)
async def test_checked_request_reports_unparseable_response(
    mock_aioresponse, deconz_session, status, content_type, body
):
    """Report status without exposing unparseable response contents."""
    mock_aioresponse.get(
        "http://host:80/api/apikey/status",
        status=status,
        content_type=content_type,
        body=body,
    )

    with pytest.raises(CheckedResponseError) as error:
        await deconz_session.request_checked("get", "/status")

    assert error.value.status == status
    assert error.value.response is None
    assert body not in str(error.value)


async def test_legacy_request_preserves_unchecked_results(
    mock_aioresponse, deconz_session
):
    """Keep the original response semantics for existing consumers."""
    response = [{"success": {"on": True}}, {"error": {"type": 7}}]
    mock_aioresponse.put(
        "http://host:80/api/apikey/lights/1/state", status=503, payload=response
    )

    assert await deconz_session.request("put", "/lights/1/state") == response


async def test_legacy_request_preserves_invalid_json_error(
    mock_aioresponse, deconz_session
):
    """Keep the original invalid-JSON exception for existing requests."""
    mock_aioresponse.get(
        "http://host:80/api/apikey/status", content_type="application/json", body="{"
    )

    with pytest.raises(JSONDecodeError):
        await deconz_session.request("get", "/status")


async def test_request_logs_do_not_include_credentials(
    mock_aioresponse, deconz_session, caplog
):
    """Keep API keys and request and response data out of debug logs."""
    caplog.set_level(logging.DEBUG)
    mock_aioresponse.post(
        "http://host:80/api",
        payload=[{"success": {"username": "new-secret"}}],
    )
    mock_aioresponse.put(
        "http://host:80/api/apikey/lights/1/state",
        payload=[{"success": {"value": "response-secret"}}],
    )

    await deconz_session.get_api_key(api_key="requested-secret")
    await deconz_session.request("put", "/lights/1/state", {"value": "request-secret"})

    for secret in (
        "apikey",
        "new-secret",
        "requested-secret",
        "request-secret",
        "response-secret",
    ):
        assert secret not in caplog.text


async def test_request_errors_do_not_include_api_key(deconz_session, mock_aioresponse):
    """Avoid leaking a key from transport errors and invalid content responses."""
    with (
        patch.object(
            deconz_session.session,
            "request",
            side_effect=aiohttp.ClientError("http://host:80/api/apikey"),
        ),
        pytest.raises(RequestError) as error,
    ):
        await deconz_session.request("get", "")
    assert "apikey" not in str(error.value)

    mock_aioresponse.get(
        "http://host:80/api/apikey",
        content_type="text/plain",
    )
    with pytest.raises(ResponseError) as error:
        await deconz_session.request("get", "")
    assert "apikey" not in str(error.value)


def test_cli_does_not_log_api_key(caplog):
    """Keep the CLI's API key out of informational logs."""
    caplog.set_level(logging.INFO)
    with (
        patch("sys.argv", ["pydeconz", "host", "cli-secret"]),
        patch("pydeconz.cli.main", new_callable=AsyncMock),
    ):
        cli()

    assert "cli-secret" not in caplog.text


async def test_cli_waits_for_gateway_shutdown():
    """Wait for gateway cleanup before closing the CLI's HTTP session."""
    events = []
    gateway = Mock()
    gateway.refresh_state = AsyncMock()
    gateway.async_close = AsyncMock(side_effect=lambda: events.append("gateway"))
    session = Mock()
    session.close = AsyncMock(side_effect=lambda: events.append("session"))

    with (
        patch("pydeconz.cli.aiohttp.ClientSession", return_value=session),
        patch(
            "pydeconz.cli.deconz_gateway", new_callable=AsyncMock, return_value=gateway
        ),
        patch(
            "pydeconz.cli.asyncio.sleep",
            new_callable=AsyncMock,
            side_effect=CancelledError,
        ),
    ):
        await main("host", 80, "key")

    assert events == ["gateway", "session"]


async def test_cli_closes_http_session_if_gateway_shutdown_fails():
    """Close the CLI's HTTP session even when gateway cleanup raises."""
    gateway = Mock()
    gateway.refresh_state = AsyncMock()
    gateway.async_close = AsyncMock(side_effect=RuntimeError("shutdown failed"))
    session = Mock()
    session.close = AsyncMock()

    with (
        patch("pydeconz.cli.aiohttp.ClientSession", return_value=session),
        patch(
            "pydeconz.cli.deconz_gateway", new_callable=AsyncMock, return_value=gateway
        ),
        patch(
            "pydeconz.cli.asyncio.sleep",
            new_callable=AsyncMock,
            side_effect=CancelledError,
        ),
        pytest.raises(RuntimeError, match="shutdown failed"),
    ):
        await main("host", 80, "key")

    session.close.assert_awaited_once()


async def test_session_handler_on_uninitialized_websocket(deconz_session):
    """Test session_handler is not called when self.websocket is None."""
    # Event handler not called when self.websocket is None

    with patch.object(
        deconz_session.events, "handler", return_value=True
    ) as event_handler:
        await deconz_session.session_handler(signal=Signal.DATA)
        event_handler.assert_not_called()


async def test_session_handler(deconz_session):
    """Test session_handler works."""
    # Mock websocket

    deconz_session.websocket = Mock()

    # Event data

    with patch.object(
        deconz_session.events, "handler", return_value=True
    ) as event_handler:
        await deconz_session.session_handler(signal=Signal.DATA)
        event_handler.assert_called()


@pytest.mark.parametrize(
    ("state", "value"), [(State.RUNNING, True), (State.STOPPED, False)]
)
async def test_session_handler_state_change(
    deconz_session, mock_websocket_state_change, state, value
):
    """Test session_handler works."""
    await mock_websocket_state_change(state)
    deconz_session.connection_status_callback.assert_called_with(value)


@pytest.mark.parametrize(
    "event",
    [
        {"e": "added", "r": "scenes"},
        {"e": "deleted", "r": "lights"},
        {"e": "scene-called", "r": "scenes"},
    ],
)
async def test_unsupported_events(deconz_session, event):
    """Test event_handler handles unsupported events and resources."""
    assert not deconz_session.events.handler(event)


async def test_incomplete_event(deconz_session):
    """Test event_handler handles unsupported events and resources."""
    with pytest.raises(KeyError):
        deconz_session.events.handler({"e": "deleted"})


async def test_alarmsystem_events(deconz_session, mock_websocket_event):
    """Test event_handler works."""
    deconz_session.subscribe(session_subscription := Mock())

    # Add alarmsystem

    await mock_websocket_event(
        event=EventType.ADDED,
        resource=ResourceGroup.ALARM,
        id="1",
        data={
            "alarmsystem": {
                "name": "default",
                "config": {
                    "armmode": "armed_away",
                    "configured": True,
                    "disarmed_entry_delay": 0,
                    "disarmed_exit_delay": 0,
                    "armed_away_entry_delay": 120,
                    "armed_away_exit_delay": 120,
                    "armed_away_trigger_duration": 120,
                    "armed_stay_entry_delay": 120,
                    "armed_stay_exit_delay": 120,
                    "armed_stay_trigger_duration": 120,
                    "armed_night_entry_delay": 120,
                    "armed_night_exit_delay": 120,
                    "armed_night_trigger_duration": 120,
                },
                "state": {
                    "armstate": "disarmed",
                    "seconds_remaining": 0,
                },
                "devices": {},
            }
        },
    )

    assert "1" in deconz_session.alarm_systems
    assert deconz_session.alarm_systems["1"].arm_state == AlarmSystemArmState.DISARMED
    session_subscription.assert_called_once_with(EventType.ADDED, "1")

    # Update alarmsystem

    deconz_session.alarm_systems["1"].register_callback(
        mock_alarmsystem_callback := Mock()
    )
    await mock_websocket_event(
        resource=ResourceGroup.ALARM,
        id="1",
        data={"state": {"armstate": "armed_away"}},
    )

    mock_alarmsystem_callback.assert_called()
    assert deconz_session.alarm_systems["1"].changed_keys == {"state", "armstate"}
    assert deconz_session.alarm_systems["1"].arm_state == AlarmSystemArmState.ARMED_AWAY


async def test_light_events(deconz_session, mock_websocket_event):
    """Test event_handler works."""
    deconz_session.subscribe(session_subscription := Mock())

    # Add light

    await mock_websocket_event(
        event=EventType.ADDED,
        resource=ResourceGroup.LIGHT,
        id="1",
        unique_id="1",
        data={
            "light": {
                "type": "On/Off light",
                "state": {
                    "bri": 1,
                    "reachable": True,
                },
            },
        },
    )

    assert "1" in deconz_session.lights
    assert deconz_session.lights["1"].brightness == 1
    session_subscription.assert_called_once_with(EventType.ADDED, "1")

    # Update light

    deconz_session.lights["1"].register_callback(mock_light_callback := Mock())
    await mock_websocket_event(
        resource=ResourceGroup.LIGHT,
        id="1",
        unique_id="1",
        data={"state": {"bri": 2}},
    )

    mock_light_callback.assert_called()
    assert deconz_session.lights["1"].changed_keys == {"state", "bri"}
    assert deconz_session.lights["1"].brightness == 2


async def test_group_events(deconz_session, deconz_refresh_state, mock_websocket_event):
    """Test event_handler works."""
    deconz_session.subscribe(session_subscription := Mock())

    await deconz_refresh_state(
        lights={
            "2": {
                "type": "On/Off light",
                "state": {
                    "bri": 1,
                    "reachable": True,
                },
            }
        }
    )

    # Add group

    await mock_websocket_event(
        event=EventType.ADDED,
        resource=ResourceGroup.GROUP,
        id="1",
        data={
            "group": {
                "action": {"bri": 1},
                "lights": ["2"],
                "scenes": [],
                "state": {"any_on": False},
            }
        },
    )

    assert "1" in deconz_session.groups
    assert deconz_session.groups["1"].brightness == 1
    assert session_subscription.call_count == 2
    session_subscription.assert_any_call(EventType.ADDED, "1")
    session_subscription.assert_any_call(EventType.ADDED, "2")

    # Update group

    deconz_session.groups["1"].register_callback(mock_group_callback := Mock())
    await mock_websocket_event(
        resource=ResourceGroup.GROUP,
        id="1",
        data={"state": {"any_on": True}},
    )

    mock_group_callback.assert_called()
    assert deconz_session.groups["1"].changed_keys == {"state", "any_on"}
    assert deconz_session.groups["1"].any_on


async def test_sensor_events(deconz_session, mock_websocket_event):
    """Test event_handler works."""
    unsub_sensor_mock = deconz_session.sensors.subscribe(sensor_subscription := Mock())
    deconz_session.subscribe(session_subscription := Mock())

    # Add sensor

    await mock_websocket_event(
        event=EventType.ADDED,
        resource=ResourceGroup.SENSOR,
        id="1",
        unique_id="1",
        data={
            "sensor": {
                "type": "ZHAPresence",
                "config": {
                    "reachable": True,
                },
            }
        },
    )

    assert "1" in deconz_session.sensors
    assert deconz_session.sensors["1"].reachable
    session_subscription.assert_called_once_with(EventType.ADDED, "1")
    sensor_subscription.assert_called_once()
    unsub_sensor_mock()

    # Update sensor

    deconz_session.sensors["1"].register_callback(mock_sensor_callback := Mock())
    await mock_websocket_event(
        resource=ResourceGroup.SENSOR,
        id="1",
        unique_id="1",
        data={
            "config": {"reachable": False},
        },
    )

    mock_sensor_callback.assert_called()
    assert deconz_session.sensors["1"].changed_keys == {"config", "reachable"}
    session_subscription.assert_called_with(EventType.CHANGED, "1")
    assert not deconz_session.sensors["1"].reachable
    sensor_subscription.assert_called_once()


@patch("pydeconz.gateway.sleep", new_callable=AsyncMock)
async def test_retry_on_bridge_busy(gateway_sleep, deconz_refresh_state):
    """Verify a max count of 4 bridge busy messages."""
    session = await deconz_refresh_state(lights={"1": {"type": "light"}})

    request_mock = AsyncMock(side_effect=BridgeBusy)

    with pytest.raises(BridgeBusy), patch.object(session, "_request", new=request_mock):
        await session.request_with_retry("put", "field", {"key1": "on"})

    assert request_mock.call_count == 3
    assert not session._sleep_tasks


@patch("pydeconz.gateway.sleep", new_callable=AsyncMock)
async def test_request_exception_bridge_busy_pass_on_retry(
    gateway_sleep, deconz_refresh_state
):
    """Verify retry can return an expected response."""
    session = await deconz_refresh_state(lights={"1": {"type": "light"}})

    request_mock = AsyncMock(side_effect=(BridgeBusy, {"response": "ok"}))

    with patch.object(session, "_request", new=request_mock):
        assert await session.request_with_retry("put", "field", {"key1": "on"}) == {
            "response": "ok"
        }

    assert request_mock.call_count == 2
    assert not session._sleep_tasks


@patch("pydeconz.gateway.sleep", new_callable=AsyncMock)
async def test_reset_retry_with_a_second_request(gateway_sleep, deconz_refresh_state):
    """Verify an ongoing retry can be reset by a new request."""
    session = await deconz_refresh_state(lights={"1": {"type": "light"}})

    request_mock = AsyncMock(side_effect=(BridgeBusy, BridgeBusy, {"response": "ok"}))

    with patch.object(session, "_request", new=request_mock):
        collected_responses = await gather(
            session.request_with_retry("put", "field", {"key1": "on"}),
            session.request_with_retry("put", "field", {"key2": "on"}),
        )

    assert request_mock.call_count == 3
    assert not session._sleep_tasks
    assert collected_responses == [{}, {"response": "ok"}]


async def test_cancelling_caller_during_retry_propagates(deconz_session):
    """Caller cancellation is not a successful command result."""
    sleeping = Event()

    async def wait_for_retry(delay):
        sleeping.set()
        await Event().wait()

    with (
        patch.object(
            deconz_session, "request", new_callable=AsyncMock, side_effect=BridgeBusy
        ),
        patch("pydeconz.gateway.sleep", side_effect=wait_for_retry),
    ):
        task = create_task(deconz_session.request_with_retry("put", "/lights/1/state"))
        await sleeping.wait()
        task.cancel()
        with pytest.raises(CancelledError):
            await task

    assert task.cancelled()
    assert not deconz_session._sleep_tasks
    assert not deconz_session._retry_requests


@pytest.mark.parametrize("async_close", [False, True])
async def test_close_supersedes_pending_retries_before_host_change(
    deconz_session, async_close
):
    """Do not send commands waiting to retry to a later gateway host."""
    sleeping = [Event(), Event()]
    targets = []

    async def request(method, path, json):
        targets.append((deconz_session.host, path))
        if deconz_session.host == "host":
            raise BridgeBusy
        return {"result": "new host"}

    async def retry_sleep(delay):
        sleeping.pop(0).set()
        await Event().wait()

    first_sleep, second_sleep = sleeping
    with (
        patch.object(deconz_session, "request", side_effect=request),
        patch("pydeconz.gateway.sleep", side_effect=retry_sleep),
    ):
        tasks = [
            create_task(deconz_session.request_with_retry("put", path))
            for path in ("/lights/1/state", "/lights/2/state")
        ]
        try:
            await wait_for(gather(first_sleep.wait(), second_sleep.wait()), timeout=1)
            if async_close:
                await deconz_session.async_close()
            else:
                deconz_session.close()
            deconz_session.host = "new-host"

            assert await wait_for(gather(*tasks), timeout=1) == [{}, {}]
            assert await deconz_session.request_with_retry(
                "put", "/lights/1/state"
            ) == {"result": "new host"}
            assert targets == [
                ("host", "/lights/1/state"),
                ("host", "/lights/2/state"),
                ("new-host", "/lights/1/state"),
            ]
            assert not deconz_session._sleep_tasks
            assert not deconz_session._retry_requests
            assert not deconz_session.session.closed
        finally:
            for task in tasks:
                task.cancel()
            await gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("successful", [False, True])
@pytest.mark.parametrize("tries", [0, 2])
async def test_close_does_not_cancel_inflight_request(
    deconz_session, successful, tries
):
    """Allow an in-flight command to finish but do not retry it after close."""
    started = Event()
    release = Event()
    targets = []

    async def request(method, path, json):
        targets.append(deconz_session.host)
        started.set()
        await release.wait()
        if not successful:
            raise BridgeBusy
        return {"result": "accepted"}

    with patch.object(deconz_session, "request", side_effect=request):
        task = create_task(
            deconz_session.request_with_retry("put", "/lights/1/state", tries=tries)
        )
        try:
            await wait_for(started.wait(), timeout=1)
            deconz_session.close()
            deconz_session.host = "new-host"
            release.set()

            assert await wait_for(task, timeout=1) == (
                {"result": "accepted"} if successful else {}
            )
            assert targets == ["host"]
            assert not deconz_session._retry_requests
        finally:
            release.set()
            task.cancel()
            await gather(task, return_exceptions=True)


async def test_caller_cancellation_takes_precedence_after_close(deconz_session):
    """Closing and caller cancellation together still propagate cancellation."""
    sleeping = Event()

    async def retry_sleep(delay):
        sleeping.set()
        await Event().wait()

    with (
        patch.object(deconz_session, "request", side_effect=BridgeBusy),
        patch("pydeconz.gateway.sleep", side_effect=retry_sleep),
    ):
        task = create_task(deconz_session.request_with_retry("put", "/lights/1/state"))
        await wait_for(sleeping.wait(), timeout=1)
        deconz_session.close()
        task.cancel()
        with pytest.raises(CancelledError):
            await task

    assert not deconz_session._sleep_tasks
    assert not deconz_session._retry_requests


async def test_close_after_retry_timer_finishes_prevents_retry(deconz_session):
    """A completed timer cannot resume a command after close."""
    calls = []

    async def request(method, path, json):
        calls.append(path)
        raise BridgeBusy

    async def retry_sleep(delay):
        deconz_session.close()

    with (
        patch.object(deconz_session, "request", side_effect=request),
        patch("pydeconz.gateway.sleep", side_effect=retry_sleep),
    ):
        assert await deconz_session.request_with_retry("put", "/lights/1/state") == {}

    assert calls == ["/lights/1/state"]
    assert not deconz_session._sleep_tasks
    assert not deconz_session._retry_requests


async def test_old_inflight_request_does_not_untrack_post_close_retry(deconz_session):
    """An old busy response cannot disturb a new retry on the same path."""
    started = Event()
    release = Event()
    sleeping = Event()
    path = "/lights/1/state"

    async def request(method, path, json):
        if json["command"] == "old":
            started.set()
            await release.wait()
        if json["command"] != "latest":
            raise BridgeBusy
        return {"result": "latest"}

    async def retry_sleep(delay):
        sleeping.set()
        await Event().wait()

    with (
        patch.object(deconz_session, "request", side_effect=request),
        patch("pydeconz.gateway.sleep", side_effect=retry_sleep),
    ):
        old = create_task(
            deconz_session.request_with_retry("put", path, {"command": "old"}, tries=2)
        )
        new = None
        try:
            await wait_for(started.wait(), timeout=1)
            deconz_session.close()
            new = create_task(
                deconz_session.request_with_retry("put", path, {"command": "new"})
            )
            await wait_for(sleeping.wait(), timeout=1)
            release.set()
            assert await wait_for(old, timeout=1) == {}
            assert await deconz_session.request_with_retry(
                "put", path, {"command": "latest"}
            ) == {"result": "latest"}
            assert await wait_for(new, timeout=1) == {}
        finally:
            release.set()
            old.cancel()
            if new is not None:
                new.cancel()
                await gather(old, new, return_exceptions=True)
            else:
                await gather(old, return_exceptions=True)

    assert not deconz_session._sleep_tasks
    assert not deconz_session._retry_requests


async def test_retry_tracking_is_cleared_on_request_error(deconz_session):
    """Propagate request failures without retaining retry ownership."""
    with (
        patch.object(deconz_session, "request", side_effect=RequestError("offline")),
        pytest.raises(RequestError, match="offline"),
    ):
        await deconz_session.request_with_retry("put", "/lights/1/state")

    assert not deconz_session._retry_requests


async def test_new_request_supersedes_completed_retry_timer(deconz_session):
    """Do not retry stale commands when their timer finished before resumption."""
    path = "/lights/1/state"
    calls = []
    newer = None

    async def request(method, path, json):
        calls.append(json["command"])
        if json["command"] == "older" and calls.count("older") == 1:
            raise BridgeBusy
        return {"result": json["command"]}

    async def retry_sleep(delay):
        nonlocal newer
        newer = create_task(
            deconz_session.request_with_retry("put", path, {"command": "newer"})
        )

    with (
        patch.object(deconz_session, "request", side_effect=request),
        patch("pydeconz.gateway.sleep", side_effect=retry_sleep),
    ):
        result = await deconz_session.request_with_retry(
            "put", path, {"command": "older"}
        )
        assert newer is not None
        assert await newer == {"result": "newer"}

    assert result == {}
    assert calls == ["older", "newer"]
    assert not deconz_session._sleep_tasks


async def test_exhausted_request_does_not_untrack_another_retry(deconz_session):
    """Keep a later pending retry cancellable when an older request exhausts."""
    older_started = Event()
    release_older = Event()
    pending_sleeping = Event()
    path = "/lights/1/state"

    async def request(method, path, json):
        if json["command"] == "older":
            older_started.set()
            await release_older.wait()
            raise BridgeBusy
        if json["command"] == "pending":
            raise BridgeBusy
        return {"result": "new"}

    async def wait_for_retry(delay):
        pending_sleeping.set()
        await Event().wait()

    with (
        patch.object(deconz_session, "request", side_effect=request),
        patch("pydeconz.gateway.sleep", side_effect=wait_for_retry),
    ):
        older = create_task(
            deconz_session.request_with_retry(
                "put", path, {"command": "older"}, tries=2
            )
        )
        pending = None
        try:
            await wait_for(older_started.wait(), timeout=1)
            pending = create_task(
                deconz_session.request_with_retry("put", path, {"command": "pending"})
            )
            await wait_for(pending_sleeping.wait(), timeout=1)
            release_older.set()
            with pytest.raises(BridgeBusy):
                await older

            assert await deconz_session.request_with_retry(
                "put", path, {"command": "new"}
            ) == {"result": "new"}
            assert await wait_for(shield(pending), timeout=1) == {}
            assert not deconz_session._sleep_tasks
        finally:
            older.cancel()
            if pending is not None:
                pending.cancel()
                await gather(older, pending, return_exceptions=True)
            else:
                await gather(older, return_exceptions=True)


@pytest.mark.parametrize("newer_busy", [False, True])
async def test_newer_command_prevents_older_inflight_retry(deconz_session, newer_busy):
    """A later command supersedes an older request that becomes busy in flight."""
    path = "/lights/1/state"
    older_started = Event()
    release_older = Event()
    newer_sleeping = Event()
    calls = []

    async def request(method, path, json):
        command = json["command"]
        calls.append(command)
        if command == "older":
            older_started.set()
            await release_older.wait()
            raise BridgeBusy
        if command == "newer" and newer_busy:
            raise BridgeBusy
        return {"result": command}

    async def retry_sleep(delay):
        newer_sleeping.set()
        await Event().wait()

    with (
        patch.object(deconz_session, "request", side_effect=request),
        patch("pydeconz.gateway.sleep", side_effect=retry_sleep),
    ):
        older = create_task(
            deconz_session.request_with_retry("put", path, {"command": "older"})
        )
        newer = None
        try:
            await wait_for(older_started.wait(), timeout=1)
            newer = create_task(
                deconz_session.request_with_retry("put", path, {"command": "newer"})
            )
            if newer_busy:
                await wait_for(newer_sleeping.wait(), timeout=1)
            else:
                assert await newer == {"result": "newer"}

            release_older.set()
            assert await wait_for(shield(older), timeout=1) == {}
            if newer_busy:
                assert await deconz_session.request_with_retry(
                    "put", path, {"command": "latest"}
                ) == {"result": "latest"}
                assert await wait_for(shield(newer), timeout=1) == {}

            assert calls == (
                ["older", "newer", "latest"] if newer_busy else ["older", "newer"]
            )
            assert not deconz_session._sleep_tasks
            assert not deconz_session._retry_requests
        finally:
            older.cancel()
            if newer is not None:
                newer.cancel()
                await gather(older, newer, return_exceptions=True)
            else:
                await gather(older, return_exceptions=True)


async def test_newer_command_does_not_change_successful_inflight_result(deconz_session):
    """A newer command cannot undo an older request already accepted by deCONZ."""
    path = "/lights/1/state"
    older_started = Event()
    release_older = Event()

    async def request(method, path, json):
        if json["command"] == "older":
            older_started.set()
            await release_older.wait()
        return {"result": json["command"]}

    with patch.object(deconz_session, "request", side_effect=request):
        older = create_task(
            deconz_session.request_with_retry("put", path, {"command": "older"})
        )
        try:
            await wait_for(older_started.wait(), timeout=1)
            assert await deconz_session.request_with_retry(
                "put", path, {"command": "newer"}
            ) == {"result": "newer"}
            release_older.set()
            assert await wait_for(older, timeout=1) == {"result": "older"}
            assert not deconz_session._retry_requests
        finally:
            older.cancel()
            await gather(older, return_exceptions=True)


async def test_new_command_on_another_path_does_not_supersede_retry(deconz_session):
    """Keep retry ownership independent for different resource paths."""
    older_started = Event()
    release_older = Event()
    older_attempts = 0

    async def request(method, path, json):
        nonlocal older_attempts
        if path == "/lights/1/state":
            older_attempts += 1
            if older_attempts == 1:
                older_started.set()
                await release_older.wait()
                raise BridgeBusy
        return {"result": path}

    with (
        patch.object(deconz_session, "request", side_effect=request),
        patch("pydeconz.gateway.sleep", new_callable=AsyncMock),
    ):
        older = create_task(deconz_session.request_with_retry("put", "/lights/1/state"))
        try:
            await wait_for(older_started.wait(), timeout=1)
            assert await deconz_session.request_with_retry(
                "put", "/lights/2/state"
            ) == {"result": "/lights/2/state"}
            release_older.set()
            assert await wait_for(older, timeout=1) == {"result": "/lights/1/state"}
            assert older_attempts == 2
            assert not deconz_session._retry_requests
        finally:
            older.cancel()
            await gather(older, return_exceptions=True)
