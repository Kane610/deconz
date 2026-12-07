"""Python library to connect deCONZ and Home Assistant to work together."""

from asyncio import (
    CancelledError,
    Task,
    TimerHandle,
    create_task,
    gather,
    get_running_loop,
    shield,
)
from collections import deque
from collections.abc import Callable, Coroutine
import enum
import logging
from typing import Any, Final

import aiohttp
import orjson

LOGGER = logging.getLogger(__name__)


class Signal(enum.StrEnum):
    """What is the content of the callback."""

    CONNECTION_STATE = "state"
    DATA = "data"


class State(enum.StrEnum):
    """State of the connection."""

    NONE = ""
    RETRYING = "retrying"
    RUNNING = "running"
    STOPPED = "stopped"


RETRY_TIMER: Final = 15


class WSClient:
    """Websocket transport, session handling, message generation."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        callback: Callable[[Signal], Coroutine[Any, Any, None]],
    ) -> None:
        """Create resources for websocket communication."""
        self.session = session
        self.host = host
        self.port = port
        self.session_handler_callback = callback

        self.loop = get_running_loop()
        self._background_tasks: set[Task[Any]] = set()
        self._running_task: Task[Any] | None = None
        self._retry_timer: TimerHandle | None = None
        self._restart_requested = False

        self._data: deque[dict[str, Any]] = deque()
        self._state = self._previous_state = State.NONE

    def create_background_task(self, target: Coroutine[Any, Any, Any]) -> Task[Any]:
        """Save a reference to the result of target.

        To avoid a task disappearing mid-execution.
        The event loop only keeps weak references to tasks.
        A task that isn’t referenced elsewhere may get
        garbage collected at any time, even before it’s done.
        """
        task = create_task(target)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_task_finished)
        return task

    def _background_task_finished(self, task: Task[Any]) -> None:
        """Report unexpected task errors and release the task reference."""
        self._background_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            LOGGER.error("WebSocket background task failed", exc_info=error)
        if self._restart_requested and self.is_closed:
            self._restart_requested = False
            self.start()

    @property
    def data(self) -> dict[str, Any]:
        """Return data from data queue."""
        try:
            return self._data.popleft()
        except IndexError:
            return {}

    @property
    def state(self) -> State:
        """State of websocket."""
        return self._state

    @property
    def is_closed(self) -> bool:
        """Return whether a stopped connection has finished its tasks."""
        return self._state == State.STOPPED and all(
            task.done() for task in self._background_tasks
        )

    def set_state(self, value: State) -> None:
        """Set state of websocket and store previous state."""
        self._previous_state = self._state
        self._state = value

    def state_changed(self) -> None:
        """Signal state change."""
        self.create_background_task(
            self.session_handler_callback(Signal.CONNECTION_STATE)
        )

    def start(self) -> None:
        """Start websocket, waiting for any previous shutdown to finish."""
        if self._state == State.STOPPED and not self.is_closed:
            self._restart_requested = True
            return
        self._restart_requested = False
        if self._running_task is not None and not self._running_task.done():
            return
        if self._retry_timer is not None:
            self._retry_timer.cancel()
            self._retry_timer = None
        if self._state == State.STOPPED:
            self.set_state(State.NONE)
        self._running_task = self.create_background_task(self.running())

    async def running(self) -> None:
        """Start websocket connection."""
        if self._state == State.RUNNING:
            return

        url = f"http://{self.host}:{self.port}"

        try:
            async with self.session.ws_connect(url, heartbeat=60) as ws:
                LOGGER.info("Connected to deCONZ (%s)", self.host)
                self.set_state(State.RUNNING)
                self.state_changed()

                async for msg in ws:
                    if self._state == State.STOPPED:
                        await ws.close()
                        break

                    if msg.type == aiohttp.WSMsgType.TEXT:
                        self._data.append(orjson.loads(msg.data))
                        self.create_background_task(
                            self.session_handler_callback(Signal.DATA)
                        )
                        LOGGER.debug("Received websocket message from %s", self.host)
                        continue

                    if msg.type == aiohttp.WSMsgType.CLOSED:
                        LOGGER.warning("Connection closed (%s)", self.host)
                        break

                    if msg.type == aiohttp.WSMsgType.ERROR:
                        LOGGER.error("Websocket error (%s)", self.host)
                        break

        except aiohttp.ClientConnectorError:
            if self._state != State.RETRYING:
                LOGGER.error("Websocket is not accessible (%s)", self.host)

        except Exception as err:
            if self._state != State.RETRYING:
                LOGGER.error("Unexpected error (%s) %s", self.host, err)

        if self._state != State.STOPPED:
            self.retry()

    def stop(self) -> None:
        """Close websocket connection and cancel any queued restart."""
        self._restart_requested = False
        if self._state == State.STOPPED:
            return
        self.set_state(State.STOPPED)
        if self._retry_timer is not None:
            self._retry_timer.cancel()
            self._retry_timer = None
        for task in tuple(self._background_tasks):
            task.cancel()
        self._data.clear()
        LOGGER.info("Shutting down connection to deCONZ (%s)", self.host)

    async def wait_closed(self) -> None:
        """Wait for the connection and callback tasks to finish."""
        results = await shield(
            gather(*tuple(self._background_tasks), return_exceptions=True)
        )
        for result in results:
            if isinstance(result, BaseException) and not isinstance(
                result, CancelledError
            ):
                raise result

    def retry(self) -> None:
        """Retry to connect to deCONZ.

        Do an immediate retry without timer and without signalling state change.
        Signal state change only after first retry fails.
        """
        if self._state == State.RETRYING and self._previous_state == State.RUNNING:
            LOGGER.info(
                "Reconnecting to deCONZ (%s) failed, retrying in %i seconds",
                self.host,
                RETRY_TIMER,
            )
            self.state_changed()

        self.set_state(State.RETRYING)

        if self._previous_state == State.RUNNING:
            LOGGER.info("Reconnecting to deCONZ (%s)", self.host)

        delay = 0 if self._previous_state == State.RUNNING else RETRY_TIMER
        self._retry_timer = self.loop.call_later(delay, self.start)
