"""Test pydeCONZ utilities.

pytest --cov-report term-missing --cov=pydeconz.utils tests/test_utils.py
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, Mock, call, patch

import aiohttp
from aiohttp import web
import pytest

from pydeconz import errors, utils

API_KEY = "1234567890"
IP = "127.0.0.1"
PORT = "80"


async def test_delete_api_key() -> None:
    """Test a successful call of delete_api_key."""
    session = Mock()

    with patch("pydeconz.utils.request", new=AsyncMock(return_value=True)):
        await utils.delete_api_key(session, IP, PORT, API_KEY)


async def test_delete_all_keys() -> None:
    """Test a successful call of delete_all_keys.

    Delete all keys doesn't care what happens with delete_api_key.
    """
    session = Mock()

    with patch(
        "pydeconz.utils.request",
        new=AsyncMock(return_value={"whitelist": {1: "123", 2: "456"}}),
    ):
        await utils.delete_all_keys(session, IP, PORT, API_KEY)


async def test_delete_all_keys_does_not_reuse_previous_api_key() -> None:
    """Each call should protect only its own key when no list is provided."""
    session = Mock()
    whitelist = {"first-key": {}, "second-key": {}}
    with (
        patch(
            "pydeconz.utils.request",
            new=AsyncMock(return_value={"whitelist": whitelist}),
        ),
        patch("pydeconz.utils.delete_api_key", new_callable=AsyncMock) as delete,
    ):
        await utils.delete_all_keys(session, IP, PORT, "first-key")
        delete.assert_awaited_once_with(session, IP, PORT, "second-key")
        delete.reset_mock()

        await utils.delete_all_keys(session, IP, PORT, "second-key")
        delete.assert_awaited_once_with(session, IP, PORT, "first-key")


async def test_delete_all_keys_preserves_explicit_list_behavior() -> None:
    """Keep the supplied keys and retain the existing list mutation behavior."""
    session = Mock()
    keep = ["protected-key"]
    whitelist = {"current-key": {}, "protected-key": {}, "other-key": {}}
    with (
        patch(
            "pydeconz.utils.request",
            new=AsyncMock(return_value={"whitelist": whitelist}),
        ),
        patch("pydeconz.utils.delete_api_key", new_callable=AsyncMock) as delete,
    ):
        await utils.delete_all_keys(session, IP, PORT, "current-key", keep)

    assert keep == ["protected-key", "current-key"]
    assert delete.await_args_list == [call(session, IP, PORT, "other-key")]


async def test_get_bridge_id() -> None:
    """Test a successful call of get_bridgeid."""
    session = Mock()

    with patch(
        "pydeconz.utils.request",
        new=AsyncMock(return_value={"bridgeid": "12345"}),
    ):
        response = await utils.get_bridge_id(session, IP, PORT, API_KEY)

    assert response == "12345"


async def test_discovery() -> None:
    """Test a successful call to discovery."""
    session = Mock()

    with patch(
        "pydeconz.utils.request",
        new=AsyncMock(
            return_value=[
                {
                    "id": "123456FFFFABCDEF",
                    "internalipaddress": "host1",
                    "internalport": "port1",
                    "macaddress": "a:b:c",
                    "name": "gateway",
                },
                {
                    "id": "234567BCDEFG",
                    "internalipaddress": "host2",
                    "internalport": "port2",
                },
            ]
        ),
    ):
        response = await utils.discovery(session)

    assert response == [
        {
            "id": "123456ABCDEF",
            "host": "host1",
            "port": "port1",
            "mac": "a:b:c",
            "name": "gateway",
        },
        {
            "id": "234567BCDEFG",
            "host": "host2",
            "port": "port2",
            "mac": "",
            "name": "",
        },
    ]


async def test_discovery_response_empty() -> None:
    """Test an empty discovery returns an empty list."""
    session = Mock()

    with patch("pydeconz.utils.request", new=AsyncMock(return_value={})):
        response = await utils.discovery(session)

    assert not response


async def test_request() -> None:
    """Test a successful call of request."""
    response = Mock()
    response.content_type = "application/json"
    response.json = AsyncMock(return_value={"json": "response"})
    session = AsyncMock(return_value=response)

    result = await utils.request(session, "url")

    assert result == {"json": "response"}
    response.release.assert_called_once_with()


async def test_request_fails_client_error() -> None:
    """Test a successful call of request."""
    session = AsyncMock(side_effect=aiohttp.ClientError)

    with pytest.raises(errors.RequestError) as e_info:
        await utils.request(session, "url")

    assert str(e_info.value) == "Error requesting data: ClientError"


async def test_request_does_not_expose_credentials(caplog) -> None:
    """Keep utility request details and responses out of logs and errors."""
    caplog.set_level(logging.DEBUG)
    response = Mock()
    response.content_type = "application/json"
    response.json = AsyncMock(return_value={"whitelist": {"response-secret": {}}})
    session = AsyncMock(return_value=response)

    await utils.request(
        session,
        "http://host/api/url-secret/config",
        json={"key": "request-secret"},
    )
    assert "url-secret" not in caplog.text
    assert "request-secret" not in caplog.text
    assert "response-secret" not in caplog.text

    session.side_effect = aiohttp.ClientError("http://host/api/url-secret")
    with pytest.raises(errors.RequestError) as error:
        await utils.request(session, "http://host/api/url-secret")
    assert "url-secret" not in str(error.value)


async def test_delete_api_key_does_not_log_response(caplog) -> None:
    """Do not log a deletion response that can contain an API key."""
    caplog.set_level(logging.INFO)
    with patch(
        "pydeconz.utils.request",
        new=AsyncMock(return_value=[{"success": {"/whitelist/secret": "deleted"}}]),
    ):
        await utils.delete_api_key(Mock(), IP, PORT, API_KEY)

    assert "secret" not in caplog.text


async def test_request_fails_invalid_content() -> None:
    """Test a successful call of request."""
    response = Mock()
    response.content_type = "application/binary"
    session = AsyncMock(return_value=response)

    with pytest.raises(errors.ResponseError) as e_info:
        await utils.request(session, "url")

    assert str(e_info.value) == "Invalid content type: application/binary"


async def test_invalid_utility_response_does_not_block_connection_pool(aiohttp_server):
    """Release an unread invalid response so another request can use the pool."""
    finish_response = asyncio.Event()

    async def invalid_response(request):
        response = web.StreamResponse(headers={"Content-Type": "text/plain"})
        await response.prepare(request)
        await response.write(b"partial")
        await finish_response.wait()
        return response

    async def valid_response(request):
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_get("/invalid", invalid_response)
    app.router.add_get("/valid", valid_response)
    server = await aiohttp_server(app)

    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=1)
        ) as session:
            with pytest.raises(errors.ResponseError) as error:
                await utils.request(session.get, str(server.make_url("/invalid")))
            assert "Invalid content type" in str(error.value)
            response = await asyncio.wait_for(
                session.get(server.make_url("/valid")), timeout=1
            )
            async with response:
                assert await response.json() == {"ok": True}
    finally:
        finish_response.set()


async def test_cancelling_utility_response_read_releases_response():
    """Release a response even if the caller cancels JSON decoding."""
    started = asyncio.Event()

    async def read_json():
        started.set()
        await asyncio.Event().wait()

    response = Mock(content_type="application/json")
    response.json = AsyncMock(side_effect=read_json)
    task = asyncio.create_task(utils.request(AsyncMock(return_value=response), "url"))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    response.release.assert_called_once_with()


async def test_utility_response_without_release_remains_supported(caplog):
    """Keep custom response objects usable while reporting missing cleanup."""

    class Response:
        content_type = "application/json"

        async def json(self):
            return {"ok": True}

    caplog.set_level(logging.WARNING, logger="pydeconz.utils")
    assert await utils.request(AsyncMock(return_value=Response()), "url") == {
        "ok": True
    }
    assert "Utility response cannot be released" in caplog.text


async def test_request_fails_raise_error() -> None:
    """Test a successful call of request."""
    response = Mock()
    response.content_type = "application/json"
    response.json = AsyncMock(
        return_value=[
            {"error": {"type": 1, "address": "address", "description": "description"}}
        ]
    )
    session = AsyncMock(return_value=response)

    with pytest.raises(errors.Unauthorized) as e_info:
        await utils.request(session, "url")

    assert str(e_info.value) == "1 address description"
    response.release.assert_called_once_with()
