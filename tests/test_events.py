"""Test pydeCONZ session class.

pytest --cov-report term-missing --cov=pydeconz.interfaces.events tests/test_events.py
"""

import gc
import logging
from unittest.mock import Mock
import weakref

import pytest

from pydeconz.interfaces.events import EventHandler
from pydeconz.models import ResourceGroup
from pydeconz.models.event import Event, EventType

RAW_EVENT = {
    "id": "1",
    "r": ResourceGroup.LIGHT,
    "e": EventType.ADDED,
}

EVENT_HANDLER_DATA = [
    (None, None, True),  # No filters
    (EventType.ADDED, None, True),  # Filter correct
    (EventType.CHANGED, None, False),  # Filter incorrect
    ((EventType.ADDED, EventType.CHANGED), None, True),  # Filter incorrect
    (None, ResourceGroup.LIGHT, True),  # Filter correct
    (None, ResourceGroup.SENSOR, False),  # Filter incorrect
    (None, (ResourceGroup.LIGHT, ResourceGroup.SENSOR), True),  # Filter incorrect
]


@pytest.mark.parametrize(
    ("event_filter", "resource_filter", "expected"), EVENT_HANDLER_DATA
)
async def test_event_handler(event_filter, resource_filter, expected):
    """Verify event handler behaves according to configured filters."""
    event_handler = EventHandler(gateway=Mock())
    assert event_handler

    filters = {}
    if event_filter:
        filters["event_filter"] = event_filter
    if resource_filter:
        filters["resource_filter"] = resource_filter

    unsubscribe_callback = event_handler.subscribe(mock_callback := Mock(), **filters)
    assert len(event_handler._subscribers) == 1
    assert unsubscribe_callback

    event_handler.handler(RAW_EVENT)
    assert mock_callback.called is expected

    unsubscribe_callback()
    assert len(event_handler._subscribers) == 0


async def test_subscriber_can_unsubscribe_during_dispatch():
    """Unsubscribing during dispatch must not skip the following subscriber."""
    event_handler = EventHandler(gateway=Mock())
    second = Mock()

    def first(event):
        unsubscribe()

    unsubscribe = event_handler.subscribe(first)
    event_handler.subscribe(second)
    event_handler.handler(RAW_EVENT)
    event_handler.handler(RAW_EVENT)

    assert second.call_count == 2


async def test_event_unsubscribe_preserves_identical_subscription():
    """Repeatedly unsubscribing must not remove a separate subscription."""
    event_handler = EventHandler(gateway=Mock())
    callback = Mock()
    unsubscribe_first = event_handler.subscribe(callback)
    unsubscribe_second = event_handler.subscribe(callback)

    unsubscribe_first()
    unsubscribe_first()
    event_handler.handler(RAW_EVENT)

    callback.assert_called_once()
    unsubscribe_second()


def test_event_unsubscribe_releases_handler_and_callback():
    """A retained unsubscribe function must not retain an inactive subscription."""

    class Subscriber:
        def callback(self, event):
            pass

    handler = EventHandler(gateway=Mock())
    subscriber = Subscriber()
    handler_ref = weakref.ref(handler)
    subscriber_ref = weakref.ref(subscriber)
    unsubscribe = handler.subscribe(subscriber.callback)
    del handler, subscriber
    gc.collect()

    assert handler_ref() is not None
    assert subscriber_ref() is not None
    unsubscribe()
    gc.collect()
    assert handler_ref() is None
    assert subscriber_ref() is None
    unsubscribe()


async def test_event_unsubscribe_removes_the_correct_registration():
    """Unsubscribing a later duplicate must preserve event callback ordering."""
    event_handler = EventHandler(gateway=Mock())
    calls = []

    def repeated(event):
        calls.append("repeated")

    def middle(event):
        calls.append("middle")

    unsubscribe_first = event_handler.subscribe(repeated)
    event_handler.subscribe(middle)
    unsubscribe_last = event_handler.subscribe(repeated)
    unsubscribe_last()
    event_handler.handler(RAW_EVENT)

    assert calls == ["repeated", "middle"]
    unsubscribe_first()


@pytest.mark.parametrize(
    "raw",
    [
        {"id": "1", "r": "future-resource", "e": "changed"},
        {"id": "1", "r": "lights", "e": "future-event"},
    ],
)
async def test_unknown_events_do_not_block_later_events(raw, caplog):
    """Log unknown event types and continue processing supported events."""
    event_handler = EventHandler(gateway=Mock())
    callback = Mock()
    event_handler.subscribe(callback)
    caplog.set_level(logging.WARNING)

    event_handler.handler(raw)
    callback.assert_not_called()
    event_handler.handler(RAW_EVENT)

    callback.assert_called_once()
    assert "unsupported deCONZ event" in caplog.text


EVENT_ADDED_DATA = [
    (ResourceGroup.ALARM, EventType.ADDED, "alarmsystem"),
    (ResourceGroup.GROUP, EventType.ADDED, "group"),
    (ResourceGroup.LIGHT, EventType.ADDED, "light"),
    (ResourceGroup.SENSOR, EventType.ADDED, "sensor"),
]


@pytest.mark.parametrize(("resource", "event_type", "resource_key"), EVENT_ADDED_DATA)
async def test_event_added(resource, event_type, resource_key):
    """Verify added event content."""
    data = {
        "id": "1",
        "r": resource,
        "e": event_type,
        resource_key: {"k": "v"},
    }
    event = Event.from_dict(data)

    assert event.id == "1"
    assert event.group_id == ""
    assert event.scene_id == ""
    assert event.resource == resource
    assert event.type == event_type
    assert event.added_data == {"k": "v"}
    assert event.data == data
    assert event.changed_data == {}


EVENT_CHANGED_DATA = [
    (ResourceGroup.ALARM, EventType.CHANGED, {"state": {"k": "v"}}),
    (ResourceGroup.GROUP, EventType.CHANGED, {"name": "g"}),
    (ResourceGroup.LIGHT, EventType.CHANGED, {"state": {"k": "v"}}),
    (ResourceGroup.SENSOR, EventType.CHANGED, {"config": {"k": "v"}}),
]


@pytest.mark.parametrize(("resource", "event_type", "test_data"), EVENT_CHANGED_DATA)
async def test_event_changed(resource, event_type, test_data):
    """Verify changed event content."""
    data = {
        "id": "1",
        "r": resource,
        "e": event_type,
        **test_data,
    }
    event = Event.from_dict(data)

    assert event.id == "1"
    assert event.group_id == ""
    assert event.scene_id == ""
    assert event.resource == resource
    assert event.type == event_type
    assert event.changed_data == test_data
    assert event.data == data
    assert event.added_data == {}


EVENT_DELETED_DATA = [
    (ResourceGroup.ALARM, EventType.DELETED),
    (ResourceGroup.GROUP, EventType.DELETED),
    (ResourceGroup.LIGHT, EventType.DELETED),
    (ResourceGroup.SENSOR, EventType.DELETED),
]


@pytest.mark.parametrize(("resource", "event_type"), EVENT_DELETED_DATA)
async def test_event_deleted(resource, event_type):
    """Verify deleted event content."""
    data = {
        "id": "1",
        "r": resource,
        "e": event_type,
    }
    event = Event.from_dict(data)

    assert event.id == "1"
    assert event.group_id == ""
    assert event.scene_id == ""
    assert event.resource == resource
    assert event.type == event_type
    assert event.data == data
    assert event.changed_data == {}
    assert event.added_data == {}


async def test_event_scene_called():
    """Verify scene_called event content."""
    data = {
        "gid": "1",
        "scid": "2",
        "r": ResourceGroup.SCENE,
        "e": EventType.SCENE_CALLED,
    }
    event = Event.from_dict(data)

    assert event.id == ""
    assert event.group_id == "1"
    assert event.scene_id == "2"
    assert event.resource == ResourceGroup.SCENE
    assert event.type == EventType.SCENE_CALLED
    assert event.data == data
    assert event.changed_data == {}
    assert event.added_data == {}
