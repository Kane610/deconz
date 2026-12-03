"""Python library to connect deCONZ and Home Assistant to work together."""

from asyncio import CancelledError, Task, create_task, current_task, gather, sleep
from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Any

import aiohttp

from .config import Config
from .connectivity import Connectivity
from .errors import (
    BridgeBusy,
    RequestError as RequestError,  # noqa: PLC0414
    ResponseError as ResponseError,  # noqa: PLC0414
    _raise_on_error,
    raise_error as raise_error,  # noqa: PLC0414
)
from .interfaces.alarm_systems import AlarmSystems
from .interfaces.api_handlers import CallbackType, UnsubscribeType
from .interfaces.events import EventHandler
from .interfaces.groups import GroupHandler
from .interfaces.lights import LightResourceManager
from .interfaces.scenes import Scenes
from .interfaces.sensors import SensorResourceManager
from .models import ResourceGroup
from .models.configuration import ConnectionConfiguration
from .websocket import Signal, State, WSClient

LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class _PendingRetry:
    """Track whether a pending retry was superseded."""

    task: Task[None]
    superseded: bool = False


class DeconzSession:
    """deCONZ representation that handles lights, groups, scenes and sensors."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        api_key: str | None = None,
        connection_status: Callable[[bool], None] | None = None,
    ) -> None:
        """Session setup."""
        self._connection_config = ConnectionConfiguration(session, host, port, api_key)
        self._connectivity = Connectivity(self.connection_config)

        self._sleep_tasks: dict[str, _PendingRetry] = {}
        self._retry_requests: dict[str, object] = {}
        self._retry_generation = 0

        self.connection_status_callback = connection_status

        self.config = Config({}, self.request)
        self.events = EventHandler(self)
        self.websocket: WSClient | None = None
        self._websocket_started = False
        self._closing_websockets: list[WSClient] = []

        self.alarm_systems = AlarmSystems(self)
        self.groups = GroupHandler(self)
        self.lights = LightResourceManager(self)
        self.scenes = Scenes(self)
        self.sensors = SensorResourceManager(self)

    @property
    def connection_config(self) -> ConnectionConfiguration:
        """Return the mutable gateway connection settings."""
        return self._connection_config

    @property
    def session(self) -> aiohttp.ClientSession:
        """Return the caller-owned HTTP session."""
        return self.connection_config.session

    @session.setter
    def session(self, value: aiohttp.ClientSession) -> None:
        """Replace the caller-owned HTTP session."""
        self.connection_config.session = value

    @property
    def host(self) -> str:
        """Return the gateway host."""
        return self.connection_config.host

    @host.setter
    def host(self, value: str) -> None:
        """Update the gateway host."""
        self.connection_config.host = value

    @property
    def port(self) -> int:
        """Return the gateway HTTP port."""
        return self.connection_config.port

    @port.setter
    def port(self, value: int) -> None:
        """Update the gateway HTTP port."""
        self.connection_config.port = value

    @property
    def api_key(self) -> str | None:
        """Return the gateway API key."""
        return self.connection_config.api_key

    @api_key.setter
    def api_key(self, value: str | None) -> None:
        """Update the gateway API key."""
        self.connection_config.api_key = value

    async def get_api_key(
        self,
        api_key: str | None = None,
        client_name: str = "pydeconz",
    ) -> str:
        """Request a new API key.

        Supported values:
        - api_key [str] 10-40 characters, key to use for authentication
        - client_name [str] 0-40 characters, name of the client application
        """
        data = {
            key: value
            for key, value in {
                "username": api_key,
                "devicetype": client_name,
            }.items()
            if value is not None
        }
        response: list[dict[str, dict[str, str]]] = await self._request(
            "post",
            url=f"http://{self.host}:{self.port}/api",
            json=data,
        )

        return response[0]["success"]["username"]

    def start(self, websocketport: int | None = None) -> None:
        """Connect websocket to deCONZ."""
        if self._websocket_started:
            return
        self._closing_websockets = [
            websocket
            for websocket in self._closing_websockets
            if not websocket.is_closed
        ]
        if self.config.websocket_port is not None:
            websocketport = self.config.websocket_port

        if not websocketport:
            LOGGER.error("No websocket port specified")
            return

        self.websocket = WSClient(
            self.session, self.host, websocketport, self.session_handler
        )
        self.websocket.start()
        self._websocket_started = True

    def close(self) -> None:
        """Stop the websocket and supersede retries without closing the HTTP session."""
        self._retry_generation += 1
        self._retry_requests.clear()
        for pending in self._sleep_tasks.values():
            pending.superseded = True
            pending.task.cancel()
        self._sleep_tasks.clear()

        if self.websocket:
            self.websocket.stop()
            if self.websocket not in self._closing_websockets:
                self._closing_websockets.append(self.websocket)
        self._websocket_started = False

    async def async_close(self) -> None:
        """Stop the websocket and wait for its tasks to finish."""
        self.close()
        closing = tuple(self._closing_websockets)
        results = await gather(
            *(websocket.wait_closed() for websocket in closing),
            return_exceptions=True,
        )
        self._closing_websockets = [
            websocket
            for websocket in self._closing_websockets
            if websocket not in closing
        ]
        errors = [result for result in results if isinstance(result, BaseException)]
        for error in errors[1:]:
            LOGGER.error(
                "Additional WebSocket cleanup failed (%s)", type(error).__name__
            )
        if errors:
            raise errors[0]

    async def refresh_state(self) -> None:
        """Read deCONZ parameters."""
        data = await self.request("get", "")

        self.config.raw.update(data[ResourceGroup.CONFIG])

        self.alarm_systems.process_raw(data.get(ResourceGroup.ALARM, {}))
        self.groups.process_raw(data[ResourceGroup.GROUP])
        self.lights.process_raw(data[ResourceGroup.LIGHT])
        self.sensors.process_raw(data[ResourceGroup.SENSOR])

    def subscribe(self, callback: CallbackType) -> UnsubscribeType:
        """Subscribe to status changes for all resources."""
        subscribers = [
            self.alarm_systems.subscribe(callback),
            self.groups.subscribe(callback),
            self.lights.subscribe(callback),
            self.sensors.subscribe(callback),
        ]

        def unsubscribe() -> None:
            for subscriber in subscribers:
                subscriber()

        return unsubscribe

    async def request_with_retry(
        self,
        method: str,
        path: str,
        json: dict[str, Any] | None = None,
        tries: int = 0,
    ) -> dict[str, Any]:
        """Retry on BridgeBusy until superseded by close or a newer same-path call."""
        request = object()
        generation = self._retry_generation
        self._retry_requests[path] = request
        if pending := self._sleep_tasks.pop(path, None):
            pending.superseded = True
            pending.task.cancel()

        try:
            while True:
                try:
                    return await self.request(method, path, json)
                except BridgeBusy:
                    if generation != self._retry_generation:
                        return {}
                    tries += 1
                    if tries >= 3:
                        raise
                    if self._retry_requests.get(path) is not request:
                        return {}

                LOGGER.debug("Bridge is busy, schedule retry for %s", path)
                self._sleep_tasks[path] = pending = _PendingRetry(
                    create_task(sleep(2**tries))
                )
                task = current_task()
                cancellation_count = task.cancelling() if task is not None else 0

                try:
                    await pending.task
                except CancelledError:
                    if task is not None and task.cancelling() > cancellation_count:
                        raise
                    return {}
                finally:
                    if self._sleep_tasks.get(path) is pending:
                        self._sleep_tasks.pop(path)

                if pending.superseded:
                    return {}
        finally:
            if self._retry_requests.get(path) is request:
                self._retry_requests.pop(path)

    async def request(
        self,
        method: str,
        path: str,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Make a request to the API."""
        response: dict[str, Any] = await self._request(
            method,
            url=f"http://{self.host}:{self.port}/api/{self.api_key}{path}",
            json=json,
        )
        return response

    async def request_checked(
        self,
        method: str,
        path: str,
        json: dict[str, Any] | None = None,
    ) -> Any:
        """Request data and raise on HTTP or deCONZ errors without retrying."""
        return await self._connectivity.request(
            method,
            url=f"http://{self.host}:{self.port}/api/{self.api_key}{path}",
            json=json,
            checked=True,
        )

    async def _request(
        self,
        method: str,
        url: str,
        json: dict[str, Any] | None = None,
    ) -> Any:
        """Make a request."""
        response = await self._connectivity.request(method, url, json)
        _raise_on_error(response)
        return response

    async def session_handler(self, signal: Signal) -> None:
        """Signalling from websocket.

        data - new data available for processing.
        state - network state has changed.
        """
        if not self.websocket:
            return

        if signal == Signal.DATA:
            self.events.handler(self.websocket.data)

        elif signal == Signal.CONNECTION_STATE and self.connection_status_callback:
            self.connection_status_callback(self.websocket.state == State.RUNNING)
