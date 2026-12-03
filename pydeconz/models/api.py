"""API base class."""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import ResourceGroup

LOGGER = logging.getLogger(__name__)

SubscriptionType = Callable[[], None]
UnsubscribeType = Callable[[], None]


class APIItem:
    """Base class for a deCONZ API item."""

    resource_group: ResourceGroup

    def __init__(self, resource_id: str, raw: Any) -> None:
        """Initialize API item."""
        self.resource_id = resource_id
        self.raw = raw

        self.changed_keys: set[str] = set()

        self._callbacks: list[SubscriptionType] = []
        self._subscribers: list[SubscriptionType] = []

    @property
    def deconz_id(self) -> str:
        """Id to call device over API e.g. /sensors/1."""
        return f"/{self.resource_group}/{self.resource_id}"

    def register_callback(self, callback: SubscriptionType) -> None:
        """Register a synchronous callback invoked without arguments."""
        self._callbacks.append(callback)

    def remove_callback(self, callback: SubscriptionType) -> None:
        """Remove callback previously registered."""
        if callback in self._callbacks:
            self._callbacks.remove(callback)

    def subscribe(self, callback: SubscriptionType) -> UnsubscribeType:
        """Subscribe a synchronous callback invoked without arguments.

        Return a function to unsubscribe.
        """

        def notify() -> None:
            callback()

        self._subscribers.append(notify)
        subscription: tuple[APIItem, SubscriptionType] | None = (self, notify)

        def unsubscribe() -> None:
            """Unsubscribe callback."""
            nonlocal subscription
            if subscription is None:
                return
            item, registered_callback = subscription
            subscription = None
            item._subscribers.remove(registered_callback)

        return unsubscribe

    def update(self, raw: dict[str, Any]) -> None:
        """Update input attr in self.

        Store the keys present in the update, even if their values are unchanged.
        """
        changed_keys: set[str] = set()

        for k, v in raw.items():
            changed_keys.add(k)

            if isinstance(v, dict):
                changed_keys.update(v)
                if isinstance(self.raw.get(k), dict):
                    self.raw[k].update(v)
                    continue

            self.raw[k] = v

        self.changed_keys = changed_keys

        for callback in self._callbacks + self._subscribers:
            try:
                callback()
            except Exception as err:
                LOGGER.error(
                    "Resource callback failed for %s (%s)",
                    self.resource_id,
                    type(err).__name__,
                )
