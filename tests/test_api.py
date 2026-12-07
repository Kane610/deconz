"""Test pydeCONZ api.

pytest --cov-report term-missing --cov=pydeconz.api tests/test_api.py
"""

from asyncio import CancelledError
import gc
import logging
from unittest.mock import Mock, call
import weakref

import aiohttp
import pytest

from pydeconz import DeconzSession
from pydeconz.interfaces.api_handlers import (
    ID_FILTER_ALL,
    SubscriptionHandler,
    _ResourceEventHandler,
)
from pydeconz.interfaces.events import EventType
from pydeconz.models import ResourceGroup
from pydeconz.models.api import APIItem


def test_resource_event_handler_abstract_methods_raise():
    """Raise when a concrete handler delegates its required methods to the base."""

    class IncompleteHandler(_ResourceEventHandler):
        def __iter__(self):
            return super().__iter__()

        def process_item(self, id, raw):
            super().process_item(id, raw)

    handler = IncompleteHandler()

    with pytest.raises(NotImplementedError):
        iter(handler)
    with pytest.raises(NotImplementedError):
        handler.process_item("1", {})


@pytest.mark.parametrize("initial", [{}, {"state": None}, {"state": "unavailable"}])
def test_resource_update_reports_keys_for_new_nested_data(initial):
    """Report nested keys even when the previous section was not a dictionary."""
    item = APIItem("1", initial)
    original_raw = item.raw
    callback = Mock()
    item.register_callback(callback)

    item.update({"state": {"on": True, "reachable": True}})

    assert item.raw is original_raw
    assert item.raw["state"] == {"on": True, "reachable": True}
    assert item.changed_keys == {"state", "on", "reachable"}
    callback.assert_called_once_with()


@pytest.mark.parametrize("subscription_method", ["register_callback", "subscribe"])
def test_resource_callback_failure_does_not_skip_other_callbacks(
    subscription_method, caplog
):
    """Log a failing callback and deliver the update to later callbacks."""
    item = APIItem("1", {"state": {"on": False}})
    calls = []

    def failing_callback():
        calls.append("failing")
        raise RuntimeError("sensitive-test-detail")

    def later_callback():
        calls.append(("later", item.raw["state"]["on"], item.changed_keys.copy()))

    subscribe = getattr(item, subscription_method)
    subscribe(failing_callback)
    subscribe(later_callback)
    caplog.set_level(logging.ERROR, logger="pydeconz.models.api")

    item.update({"state": {"on": True}})
    item.update({"state": {"on": False}})

    assert calls == [
        "failing",
        ("later", True, {"state", "on"}),
        "failing",
        ("later", False, {"state", "on"}),
    ]
    assert len(caplog.records) == 2
    assert all("RuntimeError" in record.message for record in caplog.records)
    assert all(
        "Resource callback failed" in record.message for record in caplog.records
    )
    assert "sensitive-test-detail" not in caplog.text


def test_resource_callback_does_not_suppress_cancellation():
    """Do not treat cancellation as an ordinary callback error."""
    item = APIItem("1", {})
    item.register_callback(Mock(side_effect=CancelledError))

    with pytest.raises(CancelledError):
        item.update({"state": {"on": True}})


async def test_resource_callback_failure_does_not_block_handler_notification(
    deconz_refresh_state, mock_websocket_event, caplog
):
    """Notify handler subscribers even when an individual resource callback fails."""
    session = await deconz_refresh_state(lights={"1": {"type": "On/Off light"}})
    light = session.lights["1"]
    light.register_callback(Mock(side_effect=RuntimeError("callback failed")))
    handler_callback = Mock()
    session.lights.subscribe(handler_callback)
    caplog.set_level(logging.ERROR, logger="pydeconz.models.api")

    await mock_websocket_event(
        resource=ResourceGroup.LIGHT,
        id="1",
        unique_id="1",
        data={"state": {"on": True}},
    )

    assert light.raw["state"]["on"] is True
    handler_callback.assert_called_once_with(EventType.CHANGED, "1")
    records = [
        record for record in caplog.records if record.name == "pydeconz.models.api"
    ]
    assert len(records) == 1
    assert "RuntimeError" in records[0].message


def test_resource_unsubscribe_releases_resource_and_callback():
    """A retained unsubscribe function must not retain an inactive subscription."""

    class Subscriber:
        def callback(self):
            pass

    item = APIItem("1", {})
    subscriber = Subscriber()
    item_ref = weakref.ref(item)
    subscriber_ref = weakref.ref(subscriber)
    unsubscribe = item.subscribe(subscriber.callback)
    del item, subscriber
    gc.collect()

    assert item_ref() is not None
    assert subscriber_ref() is not None
    unsubscribe()
    gc.collect()
    assert item_ref() is None
    assert subscriber_ref() is None
    unsubscribe()


def test_resource_unsubscribe_during_dispatch_preserves_delivery_snapshot():
    """Unsubscribing another callback takes effect after the current update."""
    item = APIItem("1", {})
    calls = []

    def first():
        calls.append("first")
        unsubscribe_second()

    def second():
        calls.append("second")

    item.subscribe(first)
    unsubscribe_second = item.subscribe(second)
    item.update({"state": {"on": True}})
    item.update({"state": {"on": False}})

    assert calls == ["first", "second", "first"]


def test_handler_releases_empty_id_filters():
    """Release unused ID entries without disturbing other subscriptions."""
    handler = SubscriptionHandler()
    first = Mock()
    second = Mock()
    wildcard = Mock()
    unsubscribe_first = handler.subscribe(first, id_filter=("1", "2"))
    unsubscribe_second = handler.subscribe(second, id_filter=("1", "2"))
    unsubscribe_wildcard = handler.subscribe(wildcard)

    unsubscribe_first()
    handler.signal_subscribers(EventType.CHANGED, "1")
    first.assert_not_called()
    second.assert_called_once_with(EventType.CHANGED, "1")
    wildcard.assert_called_once_with(EventType.CHANGED, "1")

    unsubscribe_second()
    unsubscribe_second()
    unsubscribe_wildcard()
    assert handler._subscribers == {ID_FILTER_ALL: []}

    unsubscribe_again = handler.subscribe(first, id_filter="1")
    handler.signal_subscribers(EventType.CHANGED, "1")
    first.assert_called_once_with(EventType.CHANGED, "1")
    unsubscribe_again()
    assert handler._subscribers == {ID_FILTER_ALL: []}


@pytest.mark.parametrize(
    ("id_filter", "resource_id"),
    [(("1", "1"), "1"), (("*", "1"), "1"), (("*",), "*")],
)
def test_handler_delivers_once_per_subscription_with_overlapping_filters(
    id_filter, resource_id
):
    """Deliver once per matching subscription, not once per matching filter."""
    handler = SubscriptionHandler()
    callback = Mock()
    unsubscribe_first = handler.subscribe(
        callback, event_filter=EventType.CHANGED, id_filter=id_filter
    )
    unsubscribe_second = handler.subscribe(
        callback, event_filter=EventType.CHANGED, id_filter=resource_id
    )

    handler.signal_subscribers(EventType.ADDED, resource_id)
    callback.assert_not_called()
    handler.signal_subscribers(EventType.CHANGED, resource_id)
    assert callback.call_args_list == [call(EventType.CHANGED, resource_id)] * 2

    unsubscribe_first()
    handler.signal_subscribers(EventType.CHANGED, resource_id)
    assert callback.call_count == 3
    unsubscribe_second()
    handler.signal_subscribers(EventType.CHANGED, resource_id)
    assert callback.call_count == 3
    assert handler._subscribers == {ID_FILTER_ALL: []}


def test_overlapping_handler_filters_preserve_delivery_order():
    """Deliver overlapping subscriptions in their first matching position."""
    handler = SubscriptionHandler()
    calls = []
    handler.subscribe(
        lambda event, resource_id: calls.append("first"), id_filter=("*", "1")
    )
    handler.subscribe(lambda event, resource_id: calls.append("second"), id_filter="1")
    handler.subscribe(lambda event, resource_id: calls.append("wildcard"))

    handler.signal_subscribers(EventType.CHANGED, "1")

    assert calls == ["first", "second", "wildcard"]


@pytest.mark.parametrize("id_filter", [None, ("1", "2"), ("1", "1")])
def test_handler_unsubscribe_releases_handler_and_callback(id_filter):
    """A retained unsubscribe function must not retain an inactive subscription."""

    class Subscriber:
        def callback(self, event, resource_id):
            pass

    handler = SubscriptionHandler()
    subscriber = Subscriber()
    handler_ref = weakref.ref(handler)
    subscriber_ref = weakref.ref(subscriber)
    unsubscribe = handler.subscribe(subscriber.callback, id_filter=id_filter)
    del handler, subscriber
    gc.collect()

    assert handler_ref() is not None
    assert subscriber_ref() is not None
    unsubscribe()
    gc.collect()
    assert handler_ref() is None
    assert subscriber_ref() is None
    unsubscribe()


async def test_gateway_unsubscribe_releases_gateway_and_callback():
    """A retained grouped unsubscribe handle must release the gateway."""

    class Subscriber:
        def callback(self, event, resource_id):
            pass

    async with aiohttp.ClientSession() as session:
        gateway = DeconzSession(session, "host", 80, "key")
        subscriber = Subscriber()
        gateway_ref = weakref.ref(gateway)
        subscriber_ref = weakref.ref(subscriber)
        unsubscribe = gateway.subscribe(subscriber.callback)
        del gateway, subscriber
        gc.collect()

        assert gateway_ref() is not None
        assert subscriber_ref() is not None
        unsubscribe()
        gc.collect()
        assert gateway_ref() is None
        assert subscriber_ref() is None
        unsubscribe()


def test_handler_releases_filters_during_dispatch():
    """Keep the current delivery snapshot when a filter is removed and reused."""
    handler = SubscriptionHandler()
    calls = []

    def first(event, resource_id):
        calls.append("first")
        unsubscribe_first()
        unsubscribe_second()
        handler.subscribe(third, id_filter="1")

    def second(event, resource_id):
        calls.append("second")

    def third(event, resource_id):
        calls.append("third")

    unsubscribe_first = handler.subscribe(first, id_filter="1")
    unsubscribe_second = handler.subscribe(second, id_filter="1")
    handler.signal_subscribers(EventType.CHANGED, "1")
    handler.signal_subscribers(EventType.CHANGED, "1")

    assert calls == ["first", "second", "third"]


async def test_api_items(mock_aioresponse, deconz_refresh_state):
    """Verify that groups works."""
    session = await deconz_refresh_state(
        lights={"1": {"type": "light"}, "2": {"type": "light"}}
    )

    grouped_apiitems = session.lights

    assert [*grouped_apiitems.items()] == [
        ("1", grouped_apiitems["1"]),
        ("2", grouped_apiitems["2"]),
    ]
    assert [*grouped_apiitems.keys()] == ["1", "2"]
    assert [*grouped_apiitems.values()] == [
        grouped_apiitems["1"],
        grouped_apiitems["2"],
    ]

    apiitems = session.lights.lights

    assert [*apiitems.items()] == [("1", apiitems["1"]), ("2", apiitems["2"])]
    assert [*apiitems.keys()] == ["1", "2"]
    assert [*apiitems.values()] == [apiitems["1"], apiitems["2"]]

    assert grouped_apiitems["1"] == apiitems["1"]
    assert apiitems.get("1") == apiitems["1"]
    assert apiitems.get("3", True) is True

    with pytest.raises(KeyError):
        grouped_apiitems["3"]

    # Subscribe without ID filter
    unsub_apiitems_all = apiitems.subscribe(apiitems_mock_subscribe_all := Mock())
    unsub_apiitems_add = apiitems.subscribe(
        apiitems_mock_subscribe_add := Mock(), EventType.ADDED
    )
    unsub_apiitems_update = apiitems.subscribe(
        apiitems_mock_subscribe_update := Mock(), EventType.CHANGED
    )
    assert len(apiitems._subscribers) == 1
    assert len(apiitems._subscribers[ID_FILTER_ALL]) == 3

    # Subscribe with ID filter
    unsub_apiitems_1_all = apiitems.subscribe(
        apiitems_1_mock_subscribe_all := Mock(), id_filter="1"
    )
    unsub_apiitems_1_add = apiitems.subscribe(
        apiitems_1_mock_subscribe_add := Mock(), EventType.ADDED, id_filter="1"
    )
    unsub_apiitems_1_update = apiitems.subscribe(
        apiitems_1_mock_subscribe_update := Mock(), EventType.CHANGED, id_filter="1"
    )
    assert len(apiitems._subscribers) == 2
    assert len(apiitems._subscribers[ID_FILTER_ALL]) == 3
    assert len(apiitems._subscribers["1"]) == 3

    item_1 = apiitems["1"]
    item_1.register_callback(item_1_mock_callback := Mock())
    unsub_item_1 = item_1.subscribe(item_1_mock_subscribe := Mock())
    mock_aioresponse.get(
        "http://host:80/api/apikey/lights",
        payload={"1": {"key1": ""}, "3": {"type": "light"}},
    )
    await apiitems.update()

    # Item 1 is updated
    apiitems_mock_subscribe_all.assert_any_call(EventType.CHANGED, "1")
    apiitems_mock_subscribe_update.assert_called_with(EventType.CHANGED, "1")
    apiitems_1_mock_subscribe_all.assert_any_call(EventType.CHANGED, "1")
    apiitems_1_mock_subscribe_update.assert_called_with(EventType.CHANGED, "1")
    item_1_mock_callback.assert_called()
    item_1_mock_subscribe.assert_called()
    assert item_1.changed_keys == {"key1"}

    # item 3 is created
    assert "3" in apiitems
    apiitems_mock_subscribe_all.assert_called_with(EventType.ADDED, "3")
    apiitems_mock_subscribe_add.assert_called_with(EventType.ADDED, "3")
    apiitems_1_mock_subscribe_add.assert_not_called()

    unsub_item_1()
    assert len(item_1._subscribers) == 0

    unsub_apiitems_all()
    assert len(apiitems._subscribers[ID_FILTER_ALL]) == 2

    unsub_apiitems_add()
    assert len(apiitems._subscribers[ID_FILTER_ALL]) == 1

    unsub_apiitems_update()
    assert len(apiitems._subscribers[ID_FILTER_ALL]) == 0

    unsub_apiitems_1_all()
    assert len(apiitems._subscribers["1"]) == 2

    unsub_apiitems_1_add()
    assert len(apiitems._subscribers["1"]) == 1

    unsub_apiitems_1_update()
    assert "1" not in apiitems._subscribers

    # Unsubscribe without ID in subscribers
    unsub_apiitems_4 = apiitems.subscribe(Mock(), id_filter="4")
    assert len(apiitems._subscribers["4"]) == 1
    del apiitems._subscribers["4"]
    unsub_apiitems_4()


async def test_resource_identity_and_callbacks_across_updates(
    deconz_refresh_state, mock_websocket_event
):
    """Keep resource references and callback behavior through partial updates."""
    session = await deconz_refresh_state(
        lights={
            "1": {
                "type": "On/Off light",
                "state": {"on": True, "bri": 10, "reachable": True},
            }
        }
    )
    light = session.lights.lights["1"]
    raw = light.raw
    state = raw["state"]
    notifications = []

    def registered_callback():
        notifications.append(("registered", light.raw["state"]["bri"]))

    def subscribed_callback():
        notifications.append(("subscribed", light.raw["state"]["bri"]))

    def handler_callback(event, resource_id):
        notifications.append((event, resource_id))

    light.register_callback(registered_callback)
    unsubscribe_item = light.subscribe(subscribed_callback)
    unsubscribe_handler = session.lights.subscribe(handler_callback)

    await mock_websocket_event(
        resource=ResourceGroup.LIGHT,
        id="1",
        unique_id="1",
        data={"state": {"bri": 20}},
    )

    assert session.lights["1"] is session.lights.lights["1"] is light
    assert light.raw is raw
    assert raw["state"] is state
    assert raw["state"] == {"on": True, "bri": 20, "reachable": True}
    assert light.changed_keys == {"state", "bri"}
    assert notifications == [
        ("registered", 20),
        ("subscribed", 20),
        (EventType.CHANGED, "1"),
    ]

    light.remove_callback(registered_callback)
    unsubscribe_item()
    unsubscribe_handler()
    notifications.clear()
    await deconz_refresh_state(
        lights={"1": {"type": "On/Off light", "state": {"bri": 30}}}
    )

    assert session.lights["1"] is light
    assert light.raw is raw
    assert raw["state"] is state
    assert raw["state"] == {"on": True, "bri": 30, "reachable": True}
    assert light.changed_keys == {"type", "state", "bri"}
    assert notifications == []


async def test_grouped_subscription_filters_multiple_ids(
    deconz_refresh_state, mock_websocket_event
):
    """Deliver only matching resource events and safely unsubscribe twice."""
    session = await deconz_refresh_state(
        lights={
            "1": {"type": "On/Off light"},
            "2": {"type": "On/Off light"},
            "3": {"type": "On/Off light"},
        }
    )
    callback = Mock()
    unsubscribe = session.lights.subscribe(
        callback, event_filter=EventType.CHANGED, id_filter=("1", "3")
    )

    for light_id in ("1", "2", "3"):
        await mock_websocket_event(
            resource=ResourceGroup.LIGHT,
            id=light_id,
            unique_id=light_id,
            data={"state": {"on": True}},
        )

    assert callback.call_args_list == [
        call(EventType.CHANGED, "1"),
        call(EventType.CHANGED, "3"),
    ]
    unsubscribe()
    unsubscribe()
    await mock_websocket_event(
        resource=ResourceGroup.LIGHT,
        id="1",
        unique_id="1",
        data={"state": {"on": False}},
    )
    assert callback.call_count == 2


async def test_unsubscribe_does_not_remove_duplicate_subscription(
    deconz_refresh_state, mock_websocket_event
):
    """Unsubscribing twice must not remove another identical subscription."""
    session = await deconz_refresh_state(lights={"1": {"type": "On/Off light"}})
    callback = Mock()
    unsubscribe_first = session.lights.subscribe(callback)
    unsubscribe_second = session.lights.subscribe(callback)

    unsubscribe_first()
    unsubscribe_first()
    await mock_websocket_event(
        resource=ResourceGroup.LIGHT,
        id="1",
        unique_id="1",
        data={"state": {"on": True}},
    )

    callback.assert_called_once_with(EventType.CHANGED, "1")
    unsubscribe_second()


async def test_handler_unsubscribe_removes_the_correct_registration(
    deconz_refresh_state, mock_websocket_event
):
    """Unsubscribing a later duplicate must preserve handler callback ordering."""
    session = await deconz_refresh_state(
        lights={"1": {"type": "On/Off light"}, "2": {"type": "On/Off light"}}
    )
    calls = []

    def repeated(event, resource_id):
        calls.append("repeated")

    def middle(event, resource_id):
        calls.append("middle")

    unsubscribe_first = session.lights.subscribe(repeated, id_filter=("1", "2"))
    session.lights.subscribe(middle, id_filter=("1", "2"))
    unsubscribe_last = session.lights.subscribe(repeated, id_filter=("1", "2"))
    unsubscribe_last()

    for light_id in ("1", "2"):
        await mock_websocket_event(
            resource=ResourceGroup.LIGHT,
            id=light_id,
            unique_id=light_id,
            data={"state": {"on": True}},
        )

    assert calls == ["repeated", "middle", "repeated", "middle"]
    unsubscribe_first()


async def test_resource_unsubscribe_preserves_identical_subscription(
    deconz_refresh_state, mock_websocket_event
):
    """Repeatedly unsubscribing a resource must not remove another subscription."""
    session = await deconz_refresh_state(lights={"1": {"type": "On/Off light"}})
    callback = Mock()
    light = session.lights["1"]
    unsubscribe_first = light.subscribe(callback)
    unsubscribe_second = light.subscribe(callback)

    unsubscribe_first()
    unsubscribe_first()
    await mock_websocket_event(
        resource=ResourceGroup.LIGHT,
        id="1",
        unique_id="1",
        data={"state": {"on": True}},
    )

    callback.assert_called_once()
    unsubscribe_second()


async def test_resource_unsubscribe_removes_the_correct_registration(
    deconz_refresh_state, mock_websocket_event
):
    """Unsubscribing a later duplicate must preserve earlier callback ordering."""
    session = await deconz_refresh_state(lights={"1": {"type": "On/Off light"}})
    light = session.lights["1"]
    calls = []

    def repeated():
        calls.append("repeated")

    def middle():
        calls.append("middle")

    unsubscribe_first = light.subscribe(repeated)
    light.subscribe(middle)
    unsubscribe_last = light.subscribe(repeated)
    unsubscribe_last()

    await mock_websocket_event(
        resource=ResourceGroup.LIGHT,
        id="1",
        unique_id="1",
        data={"state": {"on": True}},
    )

    assert calls == ["repeated", "middle"]
    unsubscribe_first()


async def test_unsupported_resource_type(deconz_refresh_state):
    """Verify that creation of APIItems works as expected."""
    session = await deconz_refresh_state(
        alarm_systems={"1": {"type": "unknown_type"}},
        groups={"1": {"type": "unknown_type", "scenes": []}},
        lights={"1": {"type": "unknown_type"}},
        sensors={"1": {"type": "unknown_type"}},
    )

    assert len(session.alarm_systems.keys()) == 1
    assert len(session.groups.keys()) == 1
    assert len(session.lights.keys()) == 1  # Legacy support
    assert len(session.sensors.keys()) == 0
