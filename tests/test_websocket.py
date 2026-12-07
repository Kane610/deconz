"""Tests for WebSocket lifecycle behavior."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
from aiohttp import web
import pytest

from pydeconz.websocket import Signal, State, WSClient


async def test_data_returns_empty_dict_when_queue_is_empty():
    """Return an empty payload when there is no queued websocket message."""
    client = WSClient(Mock(), "host", 80, AsyncMock())

    assert client.data == {}


async def test_running_returns_when_already_connected():
    """Avoid opening another websocket while already connected."""
    session = Mock()
    client = WSClient(session, "host", 80, AsyncMock())
    client.set_state(State.RUNNING)

    await client.running()

    session.ws_connect.assert_not_called()
    assert client.state == State.RUNNING


@pytest.mark.parametrize(
    ("message_type", "log_message"),
    [
        (aiohttp.WSMsgType.CLOSED, "Connection closed"),
        (aiohttp.WSMsgType.ERROR, "Websocket error"),
    ],
)
async def test_running_logs_socket_terminal_messages(message_type, log_message, caplog):
    """Log terminal websocket messages and schedule the normal reconnect."""

    class Connection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if hasattr(self, "sent"):
                raise StopAsyncIteration
            self.sent = True
            return SimpleNamespace(type=message_type)

    session = Mock()
    session.ws_connect.return_value = Connection()
    client = WSClient(session, "host", 80, AsyncMock())
    caplog.set_level(logging.WARNING)

    await client.running()
    client.stop()
    await client.wait_closed()

    assert log_message in caplog.text


async def test_running_closes_socket_if_stopped_while_receiving():
    """Close the socket without retrying when stop arrives during iteration."""

    class Connection:
        closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            client.set_state(State.STOPPED)
            return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data="{}")

        async def close(self):
            self.closed = True

    connection = Connection()
    session = Mock()
    session.ws_connect.return_value = connection
    client = WSClient(session, "host", 80, AsyncMock())

    await client.running()
    await client.wait_closed()

    assert connection.closed
    assert client.state == State.STOPPED


@pytest.mark.parametrize(
    ("failure", "log_message"),
    [
        (aiohttp.ClientConnectorError(None, OSError("offline")), "not accessible"),
        (ValueError("invalid message"), "Unexpected error"),
    ],
)
async def test_running_logs_connection_errors(failure, log_message, caplog):
    """Log connection failures and stop cleanly before the scheduled retry."""

    class FailedConnection:
        async def __aenter__(self):
            raise failure

        async def __aexit__(self, *args):
            return False

    session = Mock()
    session.ws_connect.return_value = FailedConnection()
    client = WSClient(session, "host", 80, AsyncMock())
    caplog.set_level(logging.ERROR)

    await client.running()
    client.stop()
    await client.wait_closed()

    assert log_message in caplog.text


async def test_retry_signals_failed_reconnection():
    """Signal another state change when a reconnect attempt also fails."""
    callback = AsyncMock()
    client = WSClient(Mock(), "host", 80, callback)
    client.set_state(State.RUNNING)
    client.retry()

    client.retry()
    await asyncio.sleep(0)
    client.stop()
    await client.wait_closed()

    callback.assert_awaited_once_with(Signal.CONNECTION_STATE)


async def test_background_task_failure_is_logged(caplog):
    """Report a failed event callback with its traceback."""
    client = WSClient(Mock(), "host", 80, AsyncMock())

    async def failing_callback():
        raise ValueError("callback failed")

    caplog.set_level(logging.ERROR)
    task = client.create_background_task(failing_callback())
    with pytest.raises(ValueError, match="callback failed"):
        await task

    assert "WebSocket background task failed" in caplog.text
    assert "ValueError: callback failed" in caplog.text


async def test_stop_closes_idle_websocket_and_start_is_idempotent(aiohttp_server):
    """Close an idle socket and avoid opening duplicate connections."""
    connected = asyncio.Event()
    running = asyncio.Event()
    disconnected = asyncio.Event()
    connections = 0

    async def websocket_handler(request):
        nonlocal connections
        connections += 1
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        connected.set()
        async for _ in websocket:
            pass
        disconnected.set()
        return websocket

    app = web.Application()
    app.router.add_get("/", websocket_handler)
    server = await aiohttp_server(app)

    async def on_signal(signal):
        if signal == Signal.CONNECTION_STATE:
            running.set()

    async with aiohttp.ClientSession() as session:
        client = WSClient(session, server.host, server.port, on_signal)
        client.start()
        client.start()
        await asyncio.wait_for(connected.wait(), timeout=1)
        await asyncio.wait_for(running.wait(), timeout=1)
        client.start()
        assert connections == 1

        client.stop()
        await asyncio.wait_for(disconnected.wait(), timeout=1)
        assert not session.closed


async def test_stop_cancels_pending_reconnect(monkeypatch):
    """Stopping while a reconnect is scheduled must prevent another attempt."""
    attempted = asyncio.Event()

    class FailedConnection:
        async def __aenter__(self):
            attempted.set()
            raise aiohttp.ClientConnectionError("offline")

        async def __aexit__(self, *args):
            return False

    session = Mock()
    session.ws_connect.side_effect = lambda *args, **kwargs: FailedConnection()
    monkeypatch.setattr("pydeconz.websocket.RETRY_TIMER", 0.02)
    client = WSClient(session, "host", 80, AsyncMock())
    client.start()

    await asyncio.wait_for(attempted.wait(), timeout=1)
    client.stop()
    await asyncio.sleep(0.05)

    assert session.ws_connect.call_count == 1


async def test_stop_before_connection_task_starts():
    """Stopping immediately prevents a pending connection attempt."""
    session = Mock()
    client = WSClient(session, "host", 80, AsyncMock())
    client.start()
    client.stop()
    await asyncio.sleep(0)

    session.ws_connect.assert_not_called()


@pytest.mark.parametrize("cancel_restart", [False, True])
async def test_restart_waits_for_previous_shutdown(cancel_restart):
    """Queue one restart after cleanup, unless another stop cancels it."""
    first_receiving = asyncio.Event()
    second_receiving = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    callback_started = asyncio.Event()
    callback_closing = asyncio.Event()
    release_callback = asyncio.Event()

    class Connection:
        def __init__(self, receiving, wait_on_close):
            self.receiving = receiving
            self.wait_on_close = wait_on_close

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            if self.wait_on_close:
                closing.set()
                await release.wait()
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            self.receiving.set()
            await asyncio.Event().wait()
            raise StopAsyncIteration

    session = Mock()
    session.ws_connect.side_effect = [
        Connection(first_receiving, True),
        Connection(second_receiving, False),
    ]
    client = WSClient(session, "host", 80, AsyncMock())
    client.start()
    await asyncio.wait_for(first_receiving.wait(), timeout=1)
    original_task = client._running_task

    async def delayed_callback():
        callback_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            callback_closing.set()
            await release_callback.wait()

    callback_task = client.create_background_task(delayed_callback())
    await asyncio.wait_for(callback_started.wait(), timeout=1)
    try:
        client.stop()
        client.start()
        client.start()
        await asyncio.wait_for(closing.wait(), timeout=1)
        await asyncio.wait_for(callback_closing.wait(), timeout=1)
        assert session.ws_connect.call_count == 1

        if cancel_restart:
            client.stop()
        release.set()
        await asyncio.gather(original_task, return_exceptions=True)
        assert session.ws_connect.call_count == 1
        release_callback.set()
        await asyncio.gather(callback_task, return_exceptions=True)

        if cancel_restart:
            await asyncio.sleep(0)
            assert session.ws_connect.call_count == 1
        else:
            await asyncio.wait_for(second_receiving.wait(), timeout=1)
            assert session.ws_connect.call_count == 2
    finally:
        release.set()
        release_callback.set()
        client.stop()
        await asyncio.wait_for(client.wait_closed(), timeout=1)


async def test_restart_before_first_connection_task_starts(aiohttp_server):
    """Restart even if the first connection task has not begun running."""
    connected = asyncio.Event()

    async def websocket_handler(request):
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        connected.set()
        async for _ in websocket:
            pass
        return websocket

    app = web.Application()
    app.router.add_get("/", websocket_handler)
    server = await aiohttp_server(app)

    async with aiohttp.ClientSession() as session:
        client = WSClient(session, server.host, server.port, AsyncMock())
        client.start()
        client.stop()
        client.start()
        try:
            await asyncio.wait_for(connected.wait(), timeout=1)
        finally:
            client.stop()
            await asyncio.wait_for(client.wait_closed(), timeout=1)


async def test_wait_closed_waits_for_connection_cleanup():
    """Wait until cancelled connection cleanup has completed."""
    receiving = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()

    class Connection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            closing.set()
            await release.wait()
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            receiving.set()
            await asyncio.Event().wait()
            raise StopAsyncIteration

    session = Mock()
    session.ws_connect.return_value = Connection()
    client = WSClient(session, "host", 80, AsyncMock())
    client.start()
    await asyncio.wait_for(receiving.wait(), timeout=1)
    client.stop()
    close_task = asyncio.create_task(client.wait_closed())
    try:
        await asyncio.wait_for(closing.wait(), timeout=1)
        client.stop()
        assert not close_task.done()
    finally:
        release.set()
        await asyncio.wait_for(close_task, timeout=1)


async def test_wait_closed_propagates_cleanup_failure():
    """Shielding shutdown must not hide a cleanup failure from the waiter."""
    started = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    client = WSClient(Mock(), "host", 80, AsyncMock())

    async def failing_cleanup():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release.wait()
            raise RuntimeError("cleanup failed")

    client.create_background_task(failing_cleanup())
    await asyncio.wait_for(started.wait(), timeout=1)
    client.stop()
    close_task = asyncio.create_task(client.wait_closed())
    try:
        await asyncio.wait_for(closing.wait(), timeout=1)
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(RuntimeError, match="cleanup failed"):
            await asyncio.wait_for(close_task, timeout=1)
    finally:
        release.set()
        await asyncio.gather(close_task, return_exceptions=True)


async def test_restart_does_not_deliver_messages_from_stopped_connection(
    aiohttp_server,
):
    """Drop undelivered messages when a stopped client is restarted."""
    first_callback = asyncio.Event()
    received = asyncio.Event()
    connections = 0
    callback_count = 0
    delivered = []

    async def websocket_handler(request):
        nonlocal connections
        connections += 1
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        await websocket.send_json({"connection": connections})
        async for _ in websocket:
            pass
        return websocket

    app = web.Application()
    app.router.add_get("/", websocket_handler)
    server = await aiohttp_server(app)

    async def on_signal(signal):
        nonlocal callback_count
        if signal != Signal.DATA:
            return
        callback_count += 1
        if callback_count == 1:
            first_callback.set()
            await asyncio.Event().wait()
        delivered.append(client.data)
        received.set()

    async with aiohttp.ClientSession() as session:
        client = WSClient(session, server.host, server.port, on_signal)
        client.start()
        try:
            await asyncio.wait_for(first_callback.wait(), timeout=1)
            client.stop()
            await asyncio.wait_for(client.wait_closed(), timeout=1)
            client.start()
            await asyncio.wait_for(received.wait(), timeout=1)
            assert delivered == [{"connection": 2}]
        finally:
            client.stop()
            await asyncio.wait_for(client.wait_closed(), timeout=1)


async def test_reconnect_after_server_closes_socket(aiohttp_server):
    """An unexpected disconnect still triggers an immediate reconnect."""
    reconnected = asyncio.Event()
    connections = 0

    async def websocket_handler(request):
        nonlocal connections
        connections += 1
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        if connections == 1:
            await websocket.close()
        else:
            reconnected.set()
            async for _ in websocket:
                pass
        return websocket

    app = web.Application()
    app.router.add_get("/", websocket_handler)
    server = await aiohttp_server(app)

    async with aiohttp.ClientSession() as session:
        client = WSClient(session, server.host, server.port, AsyncMock())
        client.start()
        try:
            await asyncio.wait_for(reconnected.wait(), timeout=1)
            assert connections == 2
        finally:
            client.stop()
