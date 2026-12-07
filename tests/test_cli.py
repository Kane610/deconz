"""Tests for the command-line interface."""

import logging
import runpy
from unittest.mock import AsyncMock, Mock, patch

import pytest

from pydeconz import errors
from pydeconz.cli import cli, deconz_gateway, main, new_device_callback
from pydeconz.models.event import EventType


async def test_deconz_gateway_subscribes_and_refreshes():
    """Return a gateway after subscribing the callback and loading its state."""
    session = Mock()
    gateway = Mock()
    gateway.refresh_state = AsyncMock()
    callback = Mock()

    with patch("pydeconz.cli.DeconzSession", return_value=gateway) as constructor:
        result = await deconz_gateway(session, "host", 8080, "key", callback)

    constructor.assert_called_once_with(session, "host", 8080, "key")
    gateway.subscribe.assert_called_once_with(callback)
    gateway.refresh_state.assert_awaited_once()
    assert result is gateway


@pytest.mark.parametrize(
    "failure", [errors.Unauthorized(), errors.RequestError(), TimeoutError()]
)
async def test_deconz_gateway_reports_connection_failures(failure, caplog):
    """Return no gateway and report expected authentication or connection errors."""
    gateway = Mock()
    gateway.refresh_state = AsyncMock(side_effect=failure)
    caplog.set_level(logging.ERROR, logger="pydeconz.cli")

    with patch("pydeconz.cli.DeconzSession", return_value=gateway):
        assert await deconz_gateway(Mock(), "host", 80, "key", Mock()) is None

    expected = (
        "Invalid API key"
        if isinstance(failure, errors.Unauthorized)
        else "Error connecting"
    )
    assert expected in caplog.text


async def test_main_closes_session_when_gateway_is_unavailable():
    """Close the HTTP session after gateway setup fails."""
    session = Mock()
    session.close = AsyncMock()
    with (
        patch("pydeconz.cli.aiohttp.ClientSession", return_value=session),
        patch("pydeconz.cli.deconz_gateway", new_callable=AsyncMock, return_value=None),
    ):
        await main("host", 80, "key")

    session.close.assert_awaited_once()


def test_new_device_callback_logs_event(caplog):
    """Log the event and ID when a new device is reported."""
    caplog.set_level(logging.INFO, logger="pydeconz.cli")

    new_device_callback(EventType.ADDED, "device-1")

    assert "added, device-1" in caplog.text


def test_cli_debug_mode_handles_keyboard_interrupt():
    """Select debug logging and handle Ctrl-C without propagating it."""

    def interrupt(coroutine):
        coroutine.close()
        raise KeyboardInterrupt

    with (
        patch("sys.argv", ["pydeconz", "host", "key", "--debug"]),
        patch("pydeconz.cli.logging.basicConfig") as basic_config,
        patch("pydeconz.cli.asyncio.run", side_effect=interrupt),
    ):
        cli()

    assert basic_config.call_args.kwargs["level"] == logging.DEBUG


def test_module_entrypoint_calls_cli():
    """Invoke the CLI when the package module is run as a script."""
    with patch("pydeconz.cli.cli") as cli_entrypoint:
        runpy.run_module("pydeconz.__main__", run_name="__main__")

    cli_entrypoint.assert_called_once_with()


def test_cli_script_entrypoint_calls_cli():
    """Invoke the CLI when its module is run directly."""
    with (
        patch("sys.argv", ["pydeconz", "host", "key"]),
        patch(
            "pydeconz.cli.asyncio.run", side_effect=lambda coroutine: coroutine.close()
        ),
    ):
        runpy.run_path("pydeconz/cli.py", run_name="__main__")
