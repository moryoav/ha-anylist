"""Exercise structured item actions through Home Assistant's service registry."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any
from unittest.mock import patch

import pytest
import voluptuous as vol

from homeassistant.components.todo import TodoListEntityFeature
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.anylist import client as wire
from custom_components.anylist.client import AnyListStoreExistsError, ListStoreFilter
from custom_components.anylist.const import CONF_MEAL_PLAN_CALENDAR, DOMAIN

from .conftest import FakeAnyListClient, fake_item, fake_list

ENTITY = "todo.anylist_groceries"


class ItemActionsClient(FakeAnyListClient):
    """Model independent cloud snapshots and field-specific server mutations."""

    fail_reads = False
    fail_after_write = False
    ignore_store_write = False
    ignore_new_filter = False
    fail_store_response = False
    filter_includes_unassigned = False
    filter_shows_all = False

    def get_lists(self) -> list[Any]:
        """Fetch fresh objects without sharing mutable coordinator data."""
        if self.fail_reads:
            raise RuntimeError("offline")
        return deepcopy(self.lists)

    def create_store(
        self, list_id: str, name: str, ids: tuple[str, str], observed_ids: tuple[str, ...] = ()
    ) -> bool:
        """Save the store and filter, or finish saving a pending filter."""
        self.calls.append(("create_store", (list_id, name, ids)))
        shopping_list = next(value for value in self.lists if value.id == list_id)
        store_id, filter_id = ids
        shopping_list.stores.setdefault(store_id, name)
        if filter_id not in shopping_list.store_filters and not self.ignore_new_filter:
            shopping_list.store_filters[filter_id] = ListStoreFilter(
                [store_id],
                includes_unassigned_items=self.filter_includes_unassigned,
                shows_all_items=self.filter_shows_all,
                name=f"{name} Items",
            )
        if self.fail_store_response:
            raise TimeoutError("Store saved before the request timed out")
        return True

    def update_item_details(
        self,
        list_id: str,
        item_id: str,
        quantity: str | None = None,
        details: str | None = None,
        original_details: str | None = None,
        store_ids: list[str] | None = None,
        store_names: list[str] | None = None,
        expected_item_name: str | None = None,
        product_upc: str | None = None,
    ) -> None:
        """Apply supplied fields only, retaining everything else on the item."""
        self.calls.append(
            (
                "update_item_details",
                (
                    list_id,
                    item_id,
                    quantity,
                    details,
                    original_details,
                ),
            )
        )
        current = next(item for item in self.lists[0].items if item.id == item_id)
        if quantity is not None:
            current.quantity = quantity
        if details is not None:
            current.details = details
        if store_ids is not None and not self.ignore_store_write:
            current.store_ids = list(store_ids)
        if product_upc is not None:
            current.product_upc = product_upc or None
        if self.fail_after_write:
            self.fail_reads = True

    def uncheck_item(
        self, list_id: str, item_id: str, expected_item_name: str | None = None,
        store_ids: list[str] | None = None, store_names: list[str] | None = None,
        category_selector: tuple[str | None, str | None, str | None] | None = None,
        product_upc: str | None = None,
    ) -> None:
        """Uncheck the server item without modifying older snapshots."""
        super().uncheck_item(list_id, item_id)
        next(
            item for item in self.lists[0].items if item.id == item_id
        ).is_checked = False


@pytest.fixture
async def action_client(hass: HomeAssistant) -> ItemActionsClient:
    """Load a real AnyList entity and register both structured actions."""
    client = ItemActionsClient(
        lists=[
            fake_list(
                stores={"market": "Fish Market", "costco": "Costco"},
                items=[
                    fake_item(
                        quantity="2",
                        details="Bakery",
                        is_checked=True,
                        category="bread",
                        store_ids=["costco"],
                    )
                ]
            )
        ]
    )
    client.lists[0].items[0].product_upc = "12345"
    client.lists[0].items[0].photo_ids = ["keep-photo"]
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_EMAIL: "user@example.com", CONF_PASSWORD: "secret"},
        options={CONF_MEAL_PLAN_CALENDAR: False},
        unique_id="user-1",
        version=1,
        minor_version=2,
    )
    entry.add_to_hass(hass)
    with patch("custom_components.anylist.AnyListClient.login", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return client


async def _call(hass: HomeAssistant, action: str, **data: Any) -> None:
    """Call the action with the same entity target an automation supplies."""
    await hass.services.async_call(
        DOMAIN,
        action,
        {"entity_id": ENTITY, **data},
        blocking=True,
    )


async def _reload_client(hass: HomeAssistant, client: ItemActionsClient) -> None:
    """Reload the entry without retaining the in-memory account stores."""
    [entry] = hass.config_entries.async_entries(DOMAIN)
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.data.pop("anylist_sync_stores")
    with patch("custom_components.anylist.AnyListClient.login", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _use_legacy_retry_records(hass_storage: dict[str, Any]) -> None:
    """Represent saved attempts in the original version-one list format."""
    [envelope] = [
        value for key, value in hass_storage.items()
        if key.startswith(f"{DOMAIN}.pending_creations.")
    ]
    envelope["data"] = {
        key: record["values"] for key, record in envelope["data"].items()
    }


async def _description(hass: HomeAssistant, item_id: str) -> str | None:
    """Read an item's generated description immediately after an action."""
    response = await hass.services.async_call(
        "todo",
        "get_items",
        {"entity_id": ENTITY},
        blocking=True,
        return_response=True,
    )
    return next(
        item.get("description")
        for item in response[ENTITY]["items"]
        if item["uid"] == item_id
    )


def _stores(hass: HomeAssistant, item_id: str) -> list[str]:
    """Read the item store names published in the to-do entity's state."""
    groups = hass.states.get(ENTITY).attributes["items_by_category"]
    return next(
        item.get("stores", [])
        for group in groups
        for item in group["items"]
        if item["uid"] == item_id
    )


@pytest.mark.parametrize("stores", [{}, {"stores": "Costco"}])
async def test_add_upc_survives_rename_and_checkoff(
    hass: HomeAssistant, action_client: ItemActionsClient, stores: dict[str, Any],
) -> None:
    """Identify the added item through a rename and check-off using its saved UPC."""
    shopping_list = action_client.lists[0]
    manual = fake_item("manual", "Bread")
    shopping_list.items.append(manual)
    await _call(hass, "add_item", name="Bread", product_upc="001234567890", **stores)
    saved = shopping_list.items[-1]
    assert saved.id != manual.id
    assert saved.product_upc == "001234567890"
    assert saved.store_ids == (["costco"] if stores else [])
    saved.name = "Whole wheat"
    saved.is_checked = True
    [entry] = hass.config_entries.async_entries(DOMAIN)
    await entry.runtime_data.coordinator.async_refresh()
    entries = {
        item["uid"]: item
        for group in hass.states.get(ENTITY).attributes["items_by_category"]
        for item in group["items"]
    }
    assert entries[saved.id]["name"] == "Whole wheat"
    assert entries[saved.id]["status"] == "completed"
    assert entries[saved.id]["product_upc"] == "001234567890"
    assert "product_upc" not in entries[manual.id]


@pytest.mark.parametrize("product_upc", ["001234567890", ""])
async def test_update_upc_targets_uid_and_changes_the_category_signature(
    hass: HomeAssistant, action_client: ItemActionsClient, product_upc: str,
) -> None:
    """Replace or clear the barcode while leaving the same-named item untouched."""
    shopping_list = action_client.lists[0]
    target = shopping_list.items[0]
    manual = fake_item("manual", target.name)
    shopping_list.items.append(manual)
    [entry] = hass.config_entries.async_entries(DOMAIN)
    await entry.runtime_data.coordinator.async_refresh()
    before = hass.states.get(ENTITY).attributes
    original = vars(target).copy()
    await _call(hass, "update_item", item="item-1", product_upc=product_upc)
    assert vars(target) == {**original, "product_upc": product_upc or None}
    assert manual.product_upc is None
    after = hass.states.get(ENTITY).attributes
    assert after["items_signature"] == before["items_signature"]
    assert after["items_by_category_signature"] != before["items_by_category_signature"]
    entry = next(
        item for group in after["items_by_category"] for item in group["items"]
        if item["uid"] == "item-1"
    )
    assert entry.get("product_upc") == (product_upc or None)


async def test_add_retries_the_same_missing_upc_after_reload(
    hass: HomeAssistant, action_client: ItemActionsClient,
) -> None:
    """A failed confirmation preserves the new item's ID and UPC request across reload."""
    add = action_client.add_item_with_details

    def save_without_barcode(*args: Any) -> Any:
        """Save the line while silently dropping its barcode."""
        saved = add(*args)
        saved.product_upc = None
        return saved

    request = {"name": "Bread", "product_upc": "001234567890", "stores": "Costco"}
    with (
        patch.object(action_client, "add_item_with_details", side_effect=save_without_barcode),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await _call(hass, "add_item", **request)
    assert exc.value.translation_key == "item_upc_unconfirmed"
    saved = action_client.lists[0].items[-1]
    await _reload_client(hass, action_client)
    await _call(hass, "add_item", **{**request, "product_upc": "009876543210"})
    other = action_client.lists[0].items[-1]
    assert other.id != saved.id
    assert saved.product_upc is None
    response = await hass.services.async_call(
        DOMAIN,
        "add_item",
        {"entity_id": ENTITY, **request},
        blocking=True,
        return_response=True,
    )
    assert response == {ENTITY: {"uid": saved.id, "created": True}}
    assert saved.product_upc == request["product_upc"]
    assert other.product_upc == "009876543210"
    assert len(action_client.lists[0].items) == 3


@pytest.mark.parametrize("barcode", ["001234567890", ""])
async def test_reuse_waits_for_upc_before_reopening(
    hass: HomeAssistant, action_client: ItemActionsClient, barcode: str,
) -> None:
    """Keep the original item checked when AnyList ignores a barcode change."""
    [item] = action_client.lists[0].items
    request = {"name": item.name, "product_upc": barcode}
    with (
        patch.object(action_client, "update_item_details"),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await _call(hass, "add_item", **request)
    assert exc.value.translation_key == "item_upc_unconfirmed"
    assert item.is_checked
    assert all(action != "uncheck_item" for action, _ in action_client.calls)
    await _reload_client(hass, action_client)
    await _call(hass, "add_item", **request)
    assert action_client.lists[0].items == [item]
    assert not item.is_checked
    assert item.product_upc == (barcode or None)
    assert item.store_ids == ["costco"]


async def test_upc_retry_does_not_use_a_different_checked_line(
    hass: HomeAssistant, action_client: ItemActionsClient,
) -> None:
    """An initial create remains bound to its UID when another item is checked off."""
    shopping_list = action_client.lists[0]
    [original] = shopping_list.items
    original.is_checked = False
    add = action_client.add_item_with_details
    attempted = []

    def acknowledge_without_saving(*args: Any) -> Any:
        """Return the new item without making it visible on the list."""
        saved = add(*args)
        attempted.append(shopping_list.items.pop())
        return saved

    request = {"name": original.name, "product_upc": "001234567890"}
    with (
        patch.object(action_client, "add_item_with_details", side_effect=acknowledge_without_saving),
        pytest.raises(HomeAssistantError) as error,
    ):
        await _call(hass, "add_item", **request)
    assert error.value.translation_key == "item_upc_unconfirmed"
    [pending] = attempted

    original.is_checked = True
    await _reload_client(hass, action_client)
    await _call(hass, "add_item", **request)
    assert original.is_checked
    assert original.product_upc == "12345"
    assert [item.id for item in shopping_list.items] == [original.id, pending.id]
    assert shopping_list.items[-1].product_upc == request["product_upc"]


async def test_reuse_with_upc_resumes_a_partial_write_and_app_reopen(
    hass: HomeAssistant, action_client: ItemActionsClient,
) -> None:
    """Keep the original UID when the app reopens the item before a lost reply."""
    [item] = action_client.lists[0].items
    request = {
        "name": item.name, "product_upc": "001234567890", "quantity": "4",
        "notes": "New notes", "stores": "Fish Market",
    }

    def apply_barcode_and_lose_reply(*args: Any) -> None:
        """Apply one field, model an app edit, and drop the acknowledgement."""
        item.product_upc = args[-1]
        item.is_checked = False
        raise TimeoutError("Upstream reply lost")

    with (
        patch.object(action_client, "update_item_details", side_effect=apply_barcode_and_lose_reply),
        pytest.raises(HomeAssistantError),
    ):
        await _call(hass, "add_item", **request)
    await _reload_client(hass, action_client)
    await _call(hass, "add_item", **request)
    assert action_client.lists[0].items == [item]
    assert not item.is_checked
    assert (item.product_upc, item.quantity, item.details, item.store_ids) == (
        request["product_upc"], "4", "New notes", ["market"],
    )


@pytest.mark.parametrize("invalid", [1234, "0123\n", "12-34", "١٢٣٤"])
@pytest.mark.parametrize(
    ("action", "target"), [("add_item", {"name": "Milk"}), ("update_item", {"item": "item-1"})],
)
async def test_invalid_upc_is_rejected_before_writes(
    hass: HomeAssistant, action_client: ItemActionsClient, action: str,
    target: dict[str, str], invalid: Any,
) -> None:
    """Reject ambiguous YAML numbers and non-digit strings on both actions."""
    with pytest.raises(vol.Invalid):
        await _call(hass, action, **target, product_upc=invalid)
    assert not any(
        operation in {"add_item", "add_item_with_details", "uncheck_item", "update_item_details"}
        for operation, _ in action_client.calls
    )


@pytest.mark.parametrize("barcode", ["001234567890", "123456789012"])
@pytest.mark.parametrize(
    ("action", "item_key", "item_value"),
    [("add_item", "name", "Milk"), ("update_item", "item", "item-1")],
)
async def test_barcode_template_keeps_the_automation_variable_as_text(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
    action: str,
    item_key: str,
    item_value: str,
    barcode: str,
) -> None:
    """Render the action data mapping and save the scanned UPC without coercion."""
    sequence = cv.SCRIPT_SCHEMA([
        {
            "action": f"anylist.{action}",
            "target": {"entity_id": ENTITY},
            "data": "{{ {item_key: item_value, 'product_upc': scanned_upc | string} }}",
        },
    ])
    script = Script(hass, sequence, "Save barcode", DOMAIN)
    await script.async_run({"item_key": item_key, "item_value": item_value, "scanned_upc": barcode})
    [saved] = action_client.lists[0].items
    assert saved.product_upc == barcode


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (
            {"quantity": "2 kg", "notes": "Qty: literal | Bakery\nFresh"},
            "Qty: 2 kg | Qty: literal | Bakery\nFresh",
        ),
        ({"notes": "Bakery"}, "Bakery"),
        ({"quantity": "2"}, "Qty: 2"),
        ({}, None),
    ],
)
async def test_add_item_fields(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
    fields: dict[str, str],
    expected: str | None,
) -> None:
    """Add independent fields verbatim and publish their combined display."""
    await _call(hass, "add_item", name="Bread", **fields)
    assert await _description(hass, "new-item") == expected
    assert action_client.lists[0].items[-1].name == "Bread"


@pytest.mark.parametrize(
    ("fields", "quantity", "notes"),
    [
        ({"notes": "Fresh"}, "2", "Fresh"),
        ({"quantity": "3"}, "3", "Bakery"),
        ({"notes": ""}, "2", ""),
        ({"quantity": ""}, "", "Bakery"),
        ({"quantity": "", "notes": ""}, "", ""),
    ],
)
async def test_update_preserves_unspecified_fields_and_metadata(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
    fields: dict[str, str],
    quantity: str,
    notes: str,
) -> None:
    """Keep completion, category, photos, barcode, and omitted fields intact."""
    original = deepcopy(vars(action_client.lists[0].items[0]))
    await _call(hass, "update_item", item="Milk", **fields)
    expected = {**original, "quantity": quantity, "details": notes}
    assert vars(action_client.lists[0].items[0]) == expected
    parts = ([f"Qty: {quantity}"] if quantity else []) + ([notes] if notes else [])
    assert await _description(hass, "item-1") == (" | ".join(parts) or None)


async def test_reuse_checked_item(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Reuse a checked UID, apply notes, and preserve its omitted quantity."""
    await _call(hass, "add_item", name="milk", notes="Fresh")
    assert len(action_client.lists[0].items) == 1
    item = action_client.lists[0].items[0]
    assert (item.id, item.name, item.quantity, item.details, item.is_checked) == (
        "item-1",
        "Milk",
        "2",
        "Fresh",
        False,
    )
    assert item.category == "bread"
    assert _stores(hass, "item-1") == ["Costco"]


@pytest.mark.parametrize("details", [{}, {"notes": "For tomorrow"}, {"stores": ["Costco"]}])
async def test_add_item_response_identifies_the_new_line(
    hass: HomeAssistant, action_client: ItemActionsClient, details: dict[str, Any],
) -> None:
    """Return the created UID even when an open item has the same name."""
    original = action_client.lists[0].items[0]
    original.is_checked = False
    response = await hass.services.async_call(
        DOMAIN,
        "add_item",
        {"entity_id": ENTITY, "name": original.name, **details},
        blocking=True,
        return_response=True,
    )
    before, after = action_client.lists[0].items
    assert before.id != after.id
    assert response == {ENTITY: {"uid": after.id, "created": True}}


async def test_add_item_response_identifies_a_reopened_line(
    hass: HomeAssistant, action_client: ItemActionsClient,
) -> None:
    """Report the checked match even when another open line has the same name."""
    action_client.lists[0].items.insert(0, fake_item("same-name", "Milk"))
    response = await hass.services.async_call(
        DOMAIN,
        "add_item",
        {"entity_id": ENTITY, "name": "milk"},
        blocking=True,
        return_response=True,
    )
    assert response == {ENTITY: {"uid": "item-1", "created": False}}
    assert len(action_client.lists[0].items) == 2
    assert not action_client.lists[0].items[1].is_checked


@pytest.mark.parametrize("clear_fields", [False, True], ids=["nulls-omit", "empty-clears"])
async def test_add_item_optional_fields_on_reopen(
    hass: HomeAssistant, action_client: ItemActionsClient, clear_fields: bool
) -> None:
    """Preserve fields supplied as null and apply explicit empty values."""
    [item] = action_client.lists[0].items
    expected = {**deepcopy(vars(item)), "is_checked": False}
    fields: dict[str, Any] = {
        "quantity": None,
        "notes": None,
        "stores": None,
        "product_upc": None,
        "category": None,
        "category_id": None,
        "category_set_id": None,
    }
    if clear_fields:
        fields.update(quantity="", notes="", stores=[], product_upc="")
        expected.update(quantity="", details="", store_ids=[], product_upc=None)

    await _call(hass, "add_item", name=item.name, **fields)

    [reopened] = action_client.lists[0].items
    assert vars(reopened) == expected


@pytest.mark.parametrize("stores", [{}, {"stores": "Costco"}])
@pytest.mark.parametrize("reuse", [False, True])
async def test_add_item_response_on_retry_after_reload(
    hass: HomeAssistant, action_client: ItemActionsClient, reuse: bool, stores: dict[str, Any],
) -> None:
    """A retry reports the original item and creation outcome after a lost reply."""
    request = {"entity_id": ENTITY, "name": "Milk" if reuse else "Salmon", **stores}
    method = "uncheck_item" if reuse else "add_item_with_details"
    write = getattr(action_client, method)

    def save_then_timeout(*args: Any) -> None:
        """Apply the write once before losing its acknowledgement."""
        write(*args)
        raise TimeoutError("Item saved before the request timed out")

    with (
        patch.object(action_client, method, side_effect=save_then_timeout) as lost_reply,
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(
            DOMAIN, "add_item", request, blocking=True, return_response=True,
        )
    lost_reply.assert_called_once()
    saved = action_client.lists[0].items[-1]
    await _reload_client(hass, action_client)
    response = await hass.services.async_call(
        DOMAIN, "add_item", request, blocking=True, return_response=True,
    )
    assert response == {ENTITY: {"uid": saved.id, "created": not reuse}}
    assert len(action_client.lists[0].items) == (1 if reuse else 2)
    assert not saved.is_checked


@pytest.mark.parametrize("visible", [False, True])
async def test_add_item_response_requires_an_active_saved_uid(
    hass: HomeAssistant, action_client: ItemActionsClient, visible: bool,
) -> None:
    """An unrelated active line or a checked readback cannot confirm the add."""
    shopping_list = action_client.lists[0]
    original = shopping_list.items[0]
    original.is_checked = False
    add = action_client.add_item_with_details
    added_ids = []

    def add_unconfirmed(*args: Any) -> Any:
        """Acknowledge the submitted UID, while leaving no active item with that ID."""
        saved = add(*args)
        added_ids.append(saved.id)
        if visible:
            saved.is_checked = True
        else:
            shopping_list.items.pop()
        return saved

    request = {"entity_id": ENTITY, "name": original.name, "notes": "Bridge item"}
    with (
        patch.object(action_client, "add_item_with_details", side_effect=add_unconfirmed),
        pytest.raises(HomeAssistantError) as error,
    ):
        await hass.services.async_call(
            DOMAIN, "add_item", request, blocking=True, return_response=True,
        )
    assert error.value.translation_key == "item_add_unconfirmed"
    [uid] = added_ids
    if not visible:
        # The other item must not become the target of the interrupted add.
        original.is_checked = True
    await _reload_client(hass, action_client)
    response = await hass.services.async_call(
        DOMAIN, "add_item", request, blocking=True, return_response=True,
    )
    assert response == {ENTITY: {"uid": uid, "created": True}}
    assert [item.id for item in shopping_list.items] == [original.id, uid]
    assert not shopping_list.items[-1].is_checked
    assert original.details == "Bakery"
    assert original.is_checked is not visible


async def test_add_item_response_requires_uncheck_confirmation(
    hass: HomeAssistant, action_client: ItemActionsClient,
) -> None:
    """An ignored uncheck must fail instead of returning a checked item as active."""
    request = {"entity_id": ENTITY, "name": "Milk"}
    with patch.object(action_client, "uncheck_item"), pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            DOMAIN, "add_item", request, blocking=True, return_response=True,
        )
    assert error.value.translation_key == "item_uncheck_unconfirmed"
    await _reload_client(hass, action_client)
    response = await hass.services.async_call(
        DOMAIN, "add_item", request, blocking=True, return_response=True,
    )
    assert response == {ENTITY: {"uid": "item-1", "created": False}}
    [item] = action_client.lists[0].items
    assert not item.is_checked


async def test_add_item_still_works_without_requesting_a_response(
    hass: HomeAssistant, action_client: ItemActionsClient,
) -> None:
    """Preserve the existing action contract when no response is requested."""
    result = await hass.services.async_call(
        DOMAIN, "add_item", {"entity_id": ENTITY, "name": "Bread"}, blocking=True,
    )
    assert result is None
    assert action_client.lists[0].items[-1].name == "Bread"


@pytest.mark.parametrize("target", [[ENTITY, "todo.anylist_hardware"], "all"])
async def test_add_item_response_rejects_multiple_lists(
    hass: HomeAssistant, action_client: ItemActionsClient, target: list[str] | str,
) -> None:
    """Reject response fan-out before writes and keep ordinary multi-list adds."""
    action_client.lists.append(fake_list("list-2", "Hardware", items=[]))
    [entry] = hass.config_entries.async_entries(DOMAIN)
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("todo.anylist_hardware") is not None
    request = {"entity_id": target, "name": "Bread"}
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN, "add_item", request, blocking=True, return_response=True,
        )
    assert error.value.translation_key == "item_add_single_entity_id"
    assert not any(action.startswith("add_item") for action, _ in action_client.calls)

    assert await hass.services.async_call(DOMAIN, "add_item", request, blocking=True) is None
    assert {args[0] for action, args in action_client.calls if action == "add_item"} == {
        "list-1", "list-2",
    }


@pytest.mark.parametrize(
    "target",
    [
        {"entity_id": [ENTITY, "todo.anylist_hardware"]},
        {"entity_id": "all"},
        {"entity_id": ENTITY, "area_id": "missing-area"},
    ],
)
@pytest.mark.parametrize(
    ("fields", "return_response"),
    [({}, True), ({"product_upc": "00123"}, False), ({"product_upc": ""}, False)],
)
async def test_retryable_add_rejects_targets_that_can_change_lists(
    hass: HomeAssistant, action_client: ItemActionsClient, target: dict[str, Any],
    fields: dict[str, str], return_response: bool,
) -> None:
    """Reject indirect and compound targets even when just one list is available."""
    [groceries] = action_client.lists
    hardware = fake_list("list-2", "Hardware", items=[])
    action_client.lists.append(hardware)
    [entry] = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data.coordinator
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    available_lists = (groceries,) if "area_id" in target else (groceries, hardware)
    for shopping_list in available_lists:
        action_client.lists = [shopping_list]
        await coordinator.async_refresh()
        with (
            pytest.raises(ServiceValidationError) as error,
            patch.object(action_client, "add_item_with_details") as write,
        ):
            await hass.services.async_call(
                DOMAIN, "add_item", {"name": "Bread", **target, **fields}, blocking=True,
                return_response=return_response,
            )
        write.assert_not_called()
        assert error.value.translation_key == "item_add_single_entity_id"


async def test_add_item_with_stores(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Resolve store names and expose the saved assignments and full catalog."""
    await _call(
        hass, "add_item", name="Salmon", stores=["Fish Market", "Costco", "Fish Market"]
    )
    added = action_client.lists[0].items[-1]
    assert added.store_ids == ["market", "costco"]
    assert hass.states.get(ENTITY).attributes["available_stores"] == ["Costco", "Fish Market"]
    assert _stores(hass, added.id) == ["Costco", "Fish Market"]


async def test_actions_accept_number_like_store_names(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Match YAML numbers against AnyList names using Home Assistant's text rules."""
    shopping_list = action_client.lists[0]
    shopping_list.stores.update({"seven": "711", "eight": "811"})
    await _call(hass, "add_item", name="Salmon", stores=[711])
    added = shopping_list.items[-1]
    assert _stores(hass, added.id) == ["711"]
    await _call(hass, "update_item", item=added.id, stores=[811])
    assert _stores(hass, added.id) == ["811"]


@pytest.mark.parametrize(("store", "expected"), [("Costco", "Costco"), (711, "711")])
async def test_actions_accept_a_single_store_name(
    hass: HomeAssistant, action_client: ItemActionsClient, store: str | int, expected: str
) -> None:
    """Accept a single YAML name or number in both item actions."""
    shopping_list = action_client.lists[0]
    shopping_list.stores["seven"] = "711"
    await _call(hass, "add_item", name="Salmon", stores=store)
    added = shopping_list.items[-1]
    assert _stores(hass, added.id) == [expected]
    await _call(hass, "update_item", item=added.id, stores="Fish Market")
    assert _stores(hass, added.id) == ["Fish Market"]


async def test_create_store_and_assign_an_item(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Create a list-local store, publish it and assign it by name immediately."""
    other_list = fake_list("list-2", "Hardware", stores={"other": "Bakery"})
    action_client.lists.append(other_list)
    response = await hass.services.async_call(
        DOMAIN,
        "create_store",
        {"entity_id": ENTITY, "name": " Bakery "},
        blocking=True,
        return_response=True,
    )
    _, _, ids = next(args for action, args in action_client.calls if action == "create_store")
    store_id, filter_id = ids
    assert response[ENTITY] == {"id": store_id, "name": "Bakery"}
    assert other_list.stores == {"other": "Bakery"}
    assert action_client.lists[0].store_filters == {
        filter_id: ListStoreFilter([store_id], name="Bakery Items")
    }
    assert hass.states.get(ENTITY).attributes["available_stores"] == [
        "Bakery", "Costco", "Fish Market"
    ]
    assert hass.states.get(ENTITY).attributes["available_filters"] == [
        {
            "id": filter_id,
            "name": "Bakery Items",
            "stores": ["Bakery"],
            "includes_unassigned_items": False,
            "shows_all_items": False,
        },
    ]
    await _call(hass, "add_item", name="Bread", stores=["Bakery"])
    assert _stores(hass, action_client.lists[0].items[-1].id) == ["Bakery"]


@pytest.mark.parametrize(
    ("action", "data"),
    [
        ("add_item", {"name": "Salmon", "stores": ["Costco"]}),
        ("create_store", {"name": "Bakery"}),
    ],
)
async def test_confirmed_creation_succeeds_when_retry_cleanup_fails(
    hass: HomeAssistant, action_client: ItemActionsClient, action: str, data: dict[str, Any]
) -> None:
    """Report confirmation and skip the completed retry after a reload."""
    [entry] = hass.config_entries.async_entries(DOMAIN)
    storage = entry.runtime_data.sync_store._pending_creations
    original_save = storage.async_save

    async def drop_empty_save(records: dict[str, Any]) -> None:
        """Simulate a storage write error logged by HA without raising."""
        if records:
            await original_save(records)

    with patch.object(storage, "async_save", side_effect=drop_empty_save):
        await _call(hass, action, **data)
        assert len(await storage.async_load()) == 1
    await _reload_client(hass, action_client)

    shopping_list = action_client.lists[0]
    if action == "add_item":
        await _call(hass, action, **data)
        first, second = shopping_list.items[1:]
        assert first.id != second.id
        assert first.store_ids == second.store_ids == ["costco"]
    else:
        with pytest.raises(ServiceValidationError) as exc:
            await _call(hass, action, **data)
        assert exc.value.translation_key == "store_already_exists"
        assert list(shopping_list.stores.values()).count("Bakery") == 1


@pytest.mark.parametrize("failure", ["write", "read"])
async def test_completion_storage_error_reports_the_already_saved_item(
    hass: HomeAssistant, action_client: ItemActionsClient, failure: str
) -> None:
    """Report lost local completion and keep the confirmed item retryable."""
    [entry] = hass.config_entries.async_entries(DOMAIN)
    storage = entry.runtime_data.sync_store._pending_creations
    original_save = storage.async_save
    original_load = storage.async_load
    shopping_list = action_client.lists[0]

    async def fail_after_reservation(records: dict[str, Any]) -> None:
        """Allow the initial identity write and fail both ways of finishing it."""
        if not await storage.async_load():
            await original_save(records)

    async def fail_after_creation() -> Any:
        """Let the remote creation succeed, then fail the completion load."""
        if len(shopping_list.items) > 1:
            raise OSError("Storage became unreadable")
        return await original_load()

    method, failing = (
        ("async_save", fail_after_reservation) if failure == "write"
        else ("async_load", fail_after_creation)
    )
    request = {"name": "Salmon", "stores": ["Costco"]}
    with (
        patch.object(storage, method, side_effect=failing),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await _call(hass, "add_item", **request)
    assert exc.value.translation_key == "creation_completion_save_failed"
    [item] = action_client.lists[0].items[1:]
    assert item.store_ids == ["costco"]

    await _reload_client(hass, action_client)
    await _call(hass, "add_item", **request)
    assert action_client.lists[0].items[1:] == [item]


async def test_creation_stops_when_retry_id_cannot_be_saved(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Require a durable retry identity before starting the remote write."""
    [entry] = hass.config_entries.async_entries(DOMAIN)
    storage = entry.runtime_data.sync_store._pending_creations
    with patch.object(storage, "async_save"), pytest.raises(HomeAssistantError) as exc:
        await _call(hass, "add_item", name="Salmon", stores=["Costco"])
    assert exc.value.translation_key == "creation_state_save_failed"
    assert len(action_client.lists[0].items) == 1


@pytest.mark.parametrize("action", ["add_item", "create_store"])
async def test_deleted_creation_uses_fresh_ids_after_cleanup_fails(
    hass: HomeAssistant, action_client: ItemActionsClient, action: str
) -> None:
    """Record IDs before cleanup so a restart can recognize later deletion."""
    [entry] = hass.config_entries.async_entries(DOMAIN)
    storage = entry.runtime_data.sync_store._pending_creations
    original_save = storage.async_save
    cleanup_started = False

    async def fail_during_cleanup(records: dict[str, Any]) -> None:
        """Allow writes up to the point where the action starts retiring its record."""
        nonlocal cleanup_started
        if not records:
            cleanup_started = True
        if not cleanup_started:
            await original_save(records)

    request = {"name": "Salmon", "stores": ["Costco"]} if action == "add_item" else {"name": "Bakery"}
    with (
        patch.object(storage, "async_save", side_effect=fail_during_cleanup),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await _call(hass, action, **request)
    assert exc.value.translation_key == "creation_completion_save_failed"

    shopping_list = action_client.lists[0]
    if action == "add_item":
        removed_ids = {shopping_list.items.pop().id}
    else:
        [store_id] = [key for key, name in shopping_list.stores.items() if name == "Bakery"]
        shopping_list.stores.pop(store_id)
        removed_ids = {store_id, *shopping_list.store_filters}
        shopping_list.store_filters.clear()

    await _reload_client(hass, action_client)
    await _call(hass, action, **request)
    if action == "add_item":
        [item] = shopping_list.items[1:]
        assert item.id not in removed_ids and item.store_ids == ["costco"]
    else:
        [store_id] = [key for key, name in shopping_list.stores.items() if name == "Bakery"]
        [filter_id] = shopping_list.store_filters
        assert not removed_ids.intersection((store_id, filter_id))
        assert shopping_list.store_filters[filter_id] == ListStoreFilter(
            [store_id], name="Bakery Items",
        )


@pytest.mark.parametrize(
    "interruption",
    ["unconfirmed", "timeout", "checked", "recreated_store", "renamed_store", "legacy"],
)
async def test_retry_an_add_with_unconfirmed_stores(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
    interruption: str,
    hass_storage: dict[str, Any],
) -> None:
    """Retry the exact add after a reload without modifying a same-named item."""
    shopping_list = action_client.lists[0]
    existing = fake_item("different-item", "Salmon")
    shopping_list.items.append(existing)
    original_add = action_client.add_item_with_details

    def add_without_stores(*args: Any) -> Any:
        """Simulate an item saved without its assignments, with or without a timeout."""
        added = original_add(*args)
        added.store_ids = []
        if interruption == "timeout":
            raise TimeoutError("Item saved before the request timed out")
        return added

    with (
        patch.object(action_client, "add_item_with_details", side_effect=add_without_stores),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await _call(hass, "add_item", name="Salmon", stores=["Fish Market"])
    assert exc.value.translation_key == (
        "todo_mutation_failed" if interruption == "timeout" else "item_stores_unconfirmed"
    )
    added = shopping_list.items[-1]
    assert added.id != existing.id and added.store_ids == []
    added.is_checked = interruption == "checked"
    store_id = "market"
    store_name = "Fish Market"
    if interruption == "recreated_store":
        shopping_list.stores.pop(store_id)
        store_id = "new-market"
        shopping_list.stores[store_id] = store_name
    if interruption == "renamed_store":
        store_name = "Seafood"
        shopping_list.stores[store_id] = store_name
    if interruption == "legacy":
        _use_legacy_retry_records(hass_storage)

    await _reload_client(hass, action_client)
    expected_items = list(shopping_list.items)
    if interruption == "legacy":
        await _call(hass, "add_item", name="Bread", stores=[store_name])
        bread = shopping_list.items[-1]
        assert bread.name == "Bread" and bread.store_ids == [store_id]
        expected_items.append(bread)
    await _call(hass, "add_item", name="Salmon", stores=[store_name])
    assert shopping_list.items == expected_items
    assert existing.store_ids == []
    assert not added.is_checked
    assert added.store_ids == [store_id]
    assert _stores(hass, added.id) == [store_name]


@pytest.mark.parametrize("checked_matches", [1, 2])
async def test_retry_an_unsaved_add_checks_current_items(
    hass: HomeAssistant, action_client: ItemActionsClient, checked_matches: int
) -> None:
    """Use current checked matches when the pending item never reached AnyList."""
    request = {"name": "Salmon", "stores": ["Fish Market"]}
    with (
        patch.object(action_client, "add_item_with_details", side_effect=TimeoutError),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await _call(hass, "add_item", **request)
    assert exc.value.translation_key == "todo_mutation_failed"

    shopping_list = action_client.lists[0]
    matches = [
        fake_item(f"salmon-{index}", "Salmon", quantity="2", is_checked=True)
        for index in range(checked_matches)
    ]
    shopping_list.items.extend(matches)
    await _reload_client(hass, action_client)

    if checked_matches == 1:
        await _call(hass, "add_item", **request)
        [item] = matches
        assert (item.is_checked, item.store_ids, item.quantity) == (False, ["market"], "2")
    else:
        with pytest.raises(ServiceValidationError) as exc:
            await _call(hass, "add_item", **request)
        assert exc.value.translation_key == "ambiguous_todo_item"
        assert all(item.is_checked and not item.store_ids for item in matches)
    assert shopping_list.items[1:] == matches


@pytest.mark.parametrize("stage", ["lookup", "reserve", "retry"])
async def test_add_rejects_changed_store_ids_during_retry_storage(
    hass: HomeAssistant, action_client: ItemActionsClient, stage: str
) -> None:
    """Reject a store name remapped while awaiting storage and retry safely."""
    shopping_list = action_client.lists[0]
    request = {"name": "Salmon", "stores": ["Fish Market"]}
    if stage == "retry":
        original_add = action_client.add_item_with_details

        def add_without_stores(*args: Any) -> Any:
            """Keep the first item visible without its store assignment."""
            item = original_add(*args)
            item.store_ids = []
            return item

        with (
            patch.object(action_client, "add_item_with_details", side_effect=add_without_stores),
            pytest.raises(HomeAssistantError),
        ):
            await _call(hass, "add_item", **request)

    [entry] = hass.config_entries.async_entries(DOMAIN)
    sync_store = entry.runtime_data.sync_store
    method = "async_match_pending_creation" if stage == "lookup" else "async_set_pending_creation"
    original = getattr(sync_store, method)

    async def remap_store_after_storage(*args: Any, **kwargs: Any) -> Any:
        """Publish a different store with the same name before the action resumes."""
        result = await original(*args, **kwargs)
        shopping_list.stores.update({"market": "Seafood", "new-market": "Fish Market"})
        await entry.runtime_data.coordinator.async_refresh()
        return result

    original_items = deepcopy(shopping_list.items)
    with (
        patch.object(sync_store, method, side_effect=remap_store_after_storage),
        pytest.raises(ServiceValidationError) as exc,
    ):
        await _call(hass, "add_item", **request)
    assert exc.value.translation_key == "store_selection_changed"
    assert shopping_list.items == original_items

    await _call(hass, "add_item", **request)
    [item] = shopping_list.items[1:]
    assert item.store_ids == ["new-market"]


async def test_retry_replaces_an_item_deleted_after_readback(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Use a new ID if a saved item was removed before the next add."""
    shopping_list = action_client.lists[0]
    original_add = action_client.add_item_with_details

    def add_without_stores(*args: Any) -> Any:
        """Leave an item visible without confirming its stores."""
        added = original_add(*args)
        added.store_ids = []
        return added

    request = {"name": "Salmon", "stores": ["Fish Market"]}
    with (
        patch.object(action_client, "add_item_with_details", side_effect=add_without_stores),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await _call(hass, "add_item", **request)
    assert exc.value.translation_key == "item_stores_unconfirmed"
    removed = shopping_list.items.pop()
    await _reload_client(hass, action_client)

    await _call(hass, "add_item", **request)
    [added] = shopping_list.items[1:]
    assert added.id != removed.id
    assert added.store_ids == ["market"]


async def test_retry_rejects_a_renamed_item(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Retire the old retry while preserving a renamed item's stores and status."""
    request = {"name": "Salmon", "stores": ["Fish Market"]}
    original_add = action_client.add_item_with_details

    def add_without_stores(*args: Any) -> Any:
        """Save an item without the requested membership."""
        item = original_add(*args)
        item.store_ids = []
        return item

    with (
        patch.object(action_client, "add_item_with_details", side_effect=add_without_stores),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await _call(hass, "add_item", **request)
    assert exc.value.translation_key == "item_stores_unconfirmed"

    shopping_list = action_client.lists[0]
    renamed = shopping_list.items[-1]
    renamed.name = "Chicken"
    renamed.is_checked = True
    await _reload_client(hass, action_client)

    with pytest.raises(ServiceValidationError) as exc:
        await _call(hass, "add_item", **request)
    assert exc.value.translation_key == "item_retry_name_changed"
    assert (renamed.name, renamed.is_checked, renamed.store_ids) == ("Chicken", True, [])

    await _call(hass, "add_item", **request)
    added = shopping_list.items[-1]
    assert added.id != renamed.id
    assert (added.name, added.is_checked, added.store_ids) == ("Salmon", False, ["market"])


@pytest.mark.parametrize("phase", ["repair", "uncheck", "uncheck_readback"])
async def test_retry_rejects_rename_seen_at_the_write_boundary(
    hass: HomeAssistant, action_client: ItemActionsClient, phase: str
) -> None:
    """Surface a rename seen by the client or in the final uncheck readback."""
    request = {"name": "Salmon", "stores": ["Fish Market"]}
    original_add = action_client.add_item_with_details

    def add_without_stores(*args: Any) -> Any:
        """Save the item and leave it pending for store repair."""
        saved = original_add(*args)
        saved.store_ids = []
        return saved

    with (
        patch.object(action_client, "add_item_with_details", side_effect=add_without_stores),
        pytest.raises(HomeAssistantError),
    ):
        await _call(hass, "add_item", **request)
    item = action_client.lists[0].items[-1]
    if phase != "repair":
        item.is_checked = True
        item.store_ids = ["market"]

    if phase == "uncheck_readback":
        uncheck = action_client.uncheck_item

        def uncheck_then_rename(list_id: str, item_id: str, *preconditions: Any) -> None:
            """Publish a rename after the uncheck is sent."""
            uncheck(list_id, item_id, *preconditions)
            item.name = "Chicken"

        with patch.object(action_client, "uncheck_item", side_effect=uncheck_then_rename):
            with pytest.raises(ServiceValidationError) as exc:
                await _call(hass, "add_item", **request)
    else:
        client = wire.AnyListClient(
            access_token="access", refresh_token="refresh", user_id="user-1",
            is_premium_user=True, client_identifier="client-1",
        )
        list_id = wire._field_string(1, "list-1")
        raw_item = wire._field_string(1, item.id) + wire._field_string(4, "Chicken")
        metadata = list_id + wire._field_message(
            9, wire._field_string(1, "market") + wire._field_string(4, "Fish Market")
        )
        fresh = wire._field_message(1, list_id + wire._field_message(4, raw_item))
        fresh += wire._field_message(6, metadata)
        method = "update_item_details" if phase == "repair" else "uncheck_item"
        with (
            patch.object(client, "_read_resource", return_value=fresh),
            patch.object(client, "post") as post,
            patch.object(action_client, method, side_effect=getattr(client, method)),
            pytest.raises(ServiceValidationError) as exc,
        ):
            await _call(hass, "add_item", **request)
        post.assert_not_called()
    assert exc.value.translation_key == "item_retry_name_changed"
    [entry] = hass.config_entries.async_entries(DOMAIN)
    assert await entry.runtime_data.sync_store._pending_creations.async_load() == {}


async def test_checked_reuse_rejects_rename_during_pending_save(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Check the current item name before reopening a checked match."""
    [item] = action_client.lists[0].items
    [entry] = hass.config_entries.async_entries(DOMAIN)
    sync_store = entry.runtime_data.sync_store
    save = sync_store.async_set_pending_creation

    async def save_then_rename(key: str, values: list[str] | None, **kwargs: Any) -> None:
        """Publish the rename during the save of the pending uncheck."""
        await save(key, values, **kwargs)
        if values is not None:
            item.name = "Cheese"
            await entry.runtime_data.coordinator.async_refresh()

    with (
        patch.object(sync_store, "async_set_pending_creation", side_effect=save_then_rename),
        pytest.raises(ServiceValidationError) as exc,
    ):
        await _call(hass, "add_item", name="Milk", stores=["Fish Market"])
    assert exc.value.translation_key == "item_retry_name_changed"
    assert item.name == "Cheese" and item.is_checked
    assert all(operation != "uncheck_item" for operation, _ in action_client.calls)


async def test_retry_detects_deletion_during_pending_save(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Reject a retry if another action deletes the item during the storage write."""
    shopping_list = action_client.lists[0]
    original_add = action_client.add_item_with_details

    def add_then_timeout(*args: Any) -> None:
        """Save the item and its stores before losing the response."""
        original_add(*args)
        raise TimeoutError("Item saved before the request timed out")

    with (
        patch.object(action_client, "add_item_with_details", side_effect=add_then_timeout),
        pytest.raises(HomeAssistantError),
    ):
        await _call(hass, "add_item", name="Salmon", stores=["Fish Market"])
    added = shopping_list.items[-1]
    assert added.store_ids == ["market"]

    [entry] = hass.config_entries.async_entries(DOMAIN)
    sync_store = entry.runtime_data.sync_store
    original_save = sync_store.async_set_pending_creation

    async def save_then_delete(
        key: str,
        values: list[str] | None,
        *,
        aliases: tuple[str, ...] = (),
        observed_ids: tuple[str, ...] = (),
    ) -> None:
        """Publish the deleted item before the retry continues after saving."""
        await original_save(key, values, aliases=aliases, observed_ids=observed_ids)
        if values is not None:
            shopping_list.items.remove(added)
            await entry.runtime_data.coordinator.async_refresh()

    with (
        patch.object(sync_store, "async_set_pending_creation", side_effect=save_then_delete),
        pytest.raises(ServiceValidationError) as exc,
    ):
        await _call(hass, "add_item", name="Salmon", stores=["Fish Market"])
    assert exc.value.translation_key == "todo_item_not_found"
    assert all(item.id != added.id for item in shopping_list.items)

    replacement = fake_item("replacement", "Salmon", quantity="3", is_checked=True)
    shopping_list.items.append(replacement)
    await _reload_client(hass, action_client)
    await _call(hass, "add_item", name="Salmon", stores=["Fish Market"])
    assert shopping_list.items[-1] is replacement
    assert all(item.id != added.id for item in shopping_list.items)
    assert (replacement.quantity, replacement.is_checked, replacement.store_ids) == (
        "3", False, ["market"]
    )


@pytest.mark.parametrize("removed", [False, True])
async def test_retry_when_reused_item_was_unchecked_before_timeout(
    hass: HomeAssistant, action_client: ItemActionsClient, removed: bool
) -> None:
    """Retry the original uncheck or reuse a current match if it was removed."""
    original_uncheck = action_client.uncheck_item

    def uncheck_then_timeout(list_id: str, item_id: str, *preconditions: Any) -> None:
        """Apply the uncheck, then simulate an interrupted response."""
        original_uncheck(list_id, item_id, *preconditions)
        raise TimeoutError("Item unchecked before the request timed out")

    with (
        patch.object(action_client, "uncheck_item", side_effect=uncheck_then_timeout),
        pytest.raises(HomeAssistantError),
    ):
        await _call(hass, "add_item", name="Milk", stores=["Fish Market"])

    expected_id = "item-1"
    if removed:
        expected_id = "current-item"
        action_client.lists[0].items = [
            fake_item(expected_id, "Milk", quantity="2", details="Bakery", is_checked=True)
        ]
        await _reload_client(hass, action_client)

    await _call(hass, "add_item", name="Milk", stores=["Fish Market"])
    [item] = action_client.lists[0].items
    assert (item.id, item.is_checked, item.store_ids) == (expected_id, False, ["market"])
    assert (item.quantity, item.details) == ("2", "Bakery")


@pytest.mark.parametrize(
    ("name", "error"),
    [("  ", "empty_store_name"), ("  cOsTcO  ", "store_already_exists")],
)
async def test_invalid_store_name_is_rejected(
    hass: HomeAssistant, action_client: ItemActionsClient, name: str, error: str
) -> None:
    """Reject blank names and duplicates before sending any creation request."""
    with pytest.raises(ServiceValidationError) as exc:
        await _call(hass, "create_store", name=name)
    assert exc.value.translation_key == error
    assert not any(op == "create_store" for op, _ in action_client.calls)


async def test_create_store_reports_duplicate_from_fresh_client_read(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Report the same validation error when the client finds a newer store."""
    with (
        patch.object(action_client, "create_store", side_effect=AnyListStoreExistsError),
        pytest.raises(ServiceValidationError) as exc,
    ):
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == "store_already_exists"


@pytest.mark.parametrize("timed_out", [False, True])
async def test_retry_a_partially_created_store(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
    timed_out: bool,
    hass_storage: dict[str, Any],
) -> None:
    """Complete a pending store across reloads and changes in name casing."""
    action_client.ignore_new_filter = True
    action_client.fail_store_response = timed_out
    with pytest.raises(HomeAssistantError) as exc:
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == (
        "todo_mutation_failed" if timed_out else "store_creation_unconfirmed"
    )
    [first_call] = [args for action, args in action_client.calls if action == "create_store"]
    store_id, filter_id = first_call[2]
    assert action_client.lists[0].stores[store_id] == "Bakery"

    action_client.ignore_new_filter = False
    action_client.fail_store_response = False
    if not timed_out:
        _use_legacy_retry_records(hass_storage)
    await _reload_client(hass, action_client)
    await _call(hass, "create_store", name=" bakery ")
    assert action_client.lists[0].stores == {
        "market": "Fish Market", "costco": "Costco", store_id: "Bakery"
    }
    assert action_client.lists[0].store_filters == {
        filter_id: ListStoreFilter([store_id], name="Bakery Items")
    }
    calls = [args for action, args in action_client.calls if action == "create_store"]
    assert calls == [first_call, first_call]
    with pytest.raises(ServiceValidationError) as exc:
        await _call(hass, "create_store", name="BAKERY")
    assert exc.value.translation_key == "store_already_exists"


@pytest.mark.parametrize("edit", ["expanded", "replaced", "detached", "show_all"])
async def test_retry_a_store_with_an_edited_filter(
    hass: HomeAssistant, action_client: ItemActionsClient, edit: str
) -> None:
    """Keep filter edits made in the app after an interrupted creation."""
    action_client.fail_store_response = True
    with pytest.raises(HomeAssistantError) as exc:
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == "todo_mutation_failed"
    [first_call] = [args for action, args in action_client.calls if action == "create_store"]
    store_id, filter_id = first_call[2]
    shopping_list = action_client.lists[0]
    edited = ListStoreFilter(
        ["market"] if edit == "detached" else [store_id, "market"],
        includes_unassigned_items=True,
        shows_all_items=edit == "show_all",
    )
    if edit == "replaced":
        shopping_list.store_filters.pop(filter_id)
        filter_id = "new-filter"
    shopping_list.store_filters[filter_id] = edited
    action_client.fail_store_response = False
    await _reload_client(hass, action_client)

    if edit in ("expanded", "replaced"):
        response = await hass.services.async_call(
            DOMAIN,
            "create_store",
            {"entity_id": ENTITY, "name": "Bakery"},
            blocking=True,
            return_response=True,
        )
        assert response[ENTITY] == {"id": store_id, "name": "Bakery"}
    with pytest.raises(ServiceValidationError) as exc:
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == "store_already_exists"
    assert shopping_list.store_filters == {filter_id: edited}
    assert [args for action, args in action_client.calls if action == "create_store"] == [
        first_call
    ]


async def test_ineffective_filter_reports_duplicate_when_cleanup_fails(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Keep the duplicate store error when retiring the rejected attempt fails."""
    action_client.filter_shows_all = True
    with pytest.raises(HomeAssistantError) as exc:
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == "store_creation_unconfirmed"

    [entry] = hass.config_entries.async_entries(DOMAIN)
    storage = entry.runtime_data.sync_store._pending_creations
    with patch.object(storage, "async_save"), pytest.raises(ServiceValidationError) as exc:
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == "store_already_exists"
    assert [action for action, _ in action_client.calls].count("create_store") == 1


async def test_store_retry_refreshes_the_filter_after_pending_lookup(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Restore a filter removed while the action loads the retry record."""
    action_client.fail_store_response = True
    with pytest.raises(HomeAssistantError) as exc:
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == "todo_mutation_failed"
    action_client.fail_store_response = False
    shopping_list = action_client.lists[0]
    [filter_id] = shopping_list.store_filters
    [entry] = hass.config_entries.async_entries(DOMAIN)
    sync_store = entry.runtime_data.sync_store
    original_get = sync_store.async_get_pending_creation

    async def get_then_remove_filter(key: str) -> Any:
        """Publish a newer snapshot before returning the persisted retry."""
        pending = await original_get(key)
        shopping_list.store_filters.pop(filter_id)
        await entry.runtime_data.coordinator.async_refresh()
        return pending

    with patch.object(sync_store, "async_get_pending_creation", side_effect=get_then_remove_filter):
        await _call(hass, "create_store", name="Bakery")
    [store_id] = [key for key, name in shopping_list.stores.items() if name == "Bakery"]
    assert list(shopping_list.store_filters.values()) == [
        ListStoreFilter([store_id], name="Bakery Items")
    ]


@pytest.mark.parametrize("deleted", [False, True])
async def test_store_retry_rechecks_reserved_records_at_the_client(
    hass: HomeAssistant, action_client: ItemActionsClient, deleted: bool
) -> None:
    """Leave a deleted store or a new app filter alone when the client finds it."""
    action_client.ignore_new_filter = True
    with pytest.raises(HomeAssistantError) as exc:
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == "store_creation_unconfirmed"
    shopping_list = action_client.lists[0]
    [store_id] = [key for key, name in shopping_list.stores.items() if name == "Bakery"]
    client = wire.AnyListClient(
        access_token="access", refresh_token="refresh", user_id="user-1",
        is_premium_user=True, client_identifier="client-1",
    )

    def read_lists(resource: str, *, force_refresh: bool = False) -> bytes:
        """Expose an app-side change on the client's pre-write read."""
        assert resource == "lists" and force_refresh
        metadata = wire._field_string(1, "list-1")
        if deleted:
            shopping_list.stores.pop(store_id)
        else:
            shopping_list.store_filters["app-filter"] = ListStoreFilter([store_id, "costco"])
            metadata += wire._field_message(
                9, wire._field_string(1, store_id) + wire._field_string(4, "Bakery")
            )
            metadata += wire._field_message(
                11,
                wire._field_string(1, "app-filter")
                + wire._field_string(5, store_id)
                + wire._field_string(5, "costco"),
            )
        return wire._field_message(6, metadata)

    with (
        patch.object(client, "_read_resource", side_effect=read_lists),
        patch.object(client, "post") as post,
        patch.object(action_client, "create_store", side_effect=client.create_store),
    ):
        if deleted:
            with pytest.raises(HomeAssistantError, match="was removed"):
                await _call(hass, "create_store", name="Bakery")
        else:
            await _call(hass, "create_store", name="Bakery")
        post.assert_not_called()

    if deleted:
        action_client.ignore_new_filter = False
        await _call(hass, "create_store", name="Bakery")
        assert store_id not in shopping_list.stores
        assert list(shopping_list.stores.values()).count("Bakery") == 1
    else:
        assert shopping_list.store_filters == {"app-filter": ListStoreFilter([store_id, "costco"])}


@pytest.mark.parametrize(
    ("remove_store", "renamed"), [(False, False), (True, False), (True, True)]
)
async def test_retry_replaces_store_records_deleted_after_readback(
    hass: HomeAssistant, action_client: ItemActionsClient, remove_store: bool, renamed: bool
) -> None:
    """Use new IDs for previously observed store records removed in AnyList."""
    shopping_list = action_client.lists[0]
    original_create = action_client.create_store

    def create_and_rename(
        list_id: str, name: str, ids: tuple[str, str], observed_ids: tuple[str, ...]
    ) -> bool:
        """Allow an app-side rename before the creation readback."""
        wrote = original_create(list_id, name, ids, observed_ids)
        if renamed:
            shopping_list.stores[ids[0]] = "Bread Shop"
        return wrote

    action_client.filter_includes_unassigned = True
    with (
        patch.object(action_client, "create_store", side_effect=create_and_rename),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == "store_creation_unconfirmed"
    [first_call] = [args for action, args in action_client.calls if action == "create_store"]
    store_id, filter_id = first_call[2]
    shopping_list.store_filters.pop(filter_id)
    if remove_store:
        shopping_list.stores.pop(store_id)
    await _reload_client(hass, action_client)

    action_client.filter_includes_unassigned = False
    await _call(hass, "create_store", name="Bakery")
    [(new_store_id, new_filter_id)] = [
        args[2] for action, args in action_client.calls if action == "create_store"
    ][1:]
    assert (new_store_id != store_id) == remove_store
    assert new_filter_id != filter_id
    assert shopping_list.store_filters == {
        new_filter_id: ListStoreFilter([new_store_id], name="Bakery Items")
    }
    assert shopping_list.stores == {
        "market": "Fish Market", "costco": "Costco", new_store_id: "Bakery"
    }


@pytest.mark.parametrize("flag", ["filter_includes_unassigned", "filter_shows_all"])
async def test_create_store_rejects_a_filter_that_shows_other_items(
    hass: HomeAssistant, action_client: ItemActionsClient, flag: str
) -> None:
    """Require the saved filter to show only items assigned to the new store."""
    setattr(action_client, flag, True)
    with pytest.raises(HomeAssistantError) as exc:
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == "store_creation_unconfirmed"


@pytest.mark.parametrize("edit", ["expanded", "replaced"])
@pytest.mark.parametrize("interruption", ["readback", "timeout", "timeout_offline"])
async def test_retry_distinguishes_filter_edits_from_a_failed_readback(
    hass: HomeAssistant, action_client: ItemActionsClient, edit: str, interruption: str
) -> None:
    """Keep a failed readback unconfirmed until the filter is edited or replaced."""
    action_client.filter_includes_unassigned = True
    action_client.fail_store_response = interruption != "readback"
    create_store = action_client.create_store

    def create_then_interrupt_reads(*args: Any) -> bool:
        """Make the immediate read unavailable for one timeout scenario."""
        try:
            return create_store(*args)
        finally:
            if interruption == "timeout_offline":
                action_client.fail_reads = True

    with (
        patch.object(action_client, "create_store", side_effect=create_then_interrupt_reads),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == (
        "store_creation_unconfirmed" if interruption == "readback" else "todo_mutation_failed"
    )
    action_client.fail_reads = False
    action_client.fail_store_response = False
    shopping_list = action_client.lists[0]
    [(filter_id, failed_filter)] = shopping_list.store_filters.items()
    await _reload_client(hass, action_client)

    with pytest.raises(HomeAssistantError) as exc:
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == "store_creation_unconfirmed"
    assert shopping_list.store_filters == {filter_id: failed_filter}

    if edit == "replaced":
        shopping_list.store_filters.pop(filter_id)
        filter_id = "replacement"
        edited_filter = failed_filter
    else:
        edited_filter = ListStoreFilter(
            [*failed_filter.store_ids, "costco"], includes_unassigned_items=True
        )
    shopping_list.store_filters[filter_id] = edited_filter
    await _call(hass, "create_store", name="Bakery")
    assert shopping_list.store_filters == {filter_id: edited_filter}
    assert [op for op, _ in action_client.calls].count("create_store") == 1


async def test_store_retry_preserves_evidence_of_a_filter_edit_across_a_second_timeout(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Keep the first filter observation while recovering a missing store."""
    shopping_list = action_client.lists[0]
    create_store = action_client.create_store

    def save_only_filter(list_id: str, name: str, ids: tuple[str, str], *args: Any) -> bool:
        """Simulate a partial save where the filter reached AnyList first."""
        wrote = create_store(list_id, name, ids, *args)
        shopping_list.stores.pop(ids[0])
        return wrote

    with (
        patch.object(action_client, "create_store", side_effect=save_only_filter),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == "store_creation_unconfirmed"
    [(filter_id, original_filter)] = shopping_list.store_filters.items()
    [store_id] = original_filter.store_ids
    edited = ListStoreFilter([store_id, "costco"])
    shopping_list.store_filters[filter_id] = edited

    action_client.fail_store_response = True
    with pytest.raises(HomeAssistantError) as exc:
        await _call(hass, "create_store", name="Bakery")
    assert exc.value.translation_key == "todo_mutation_failed"
    assert shopping_list.stores[store_id] == "Bakery"
    action_client.fail_store_response = False
    await _reload_client(hass, action_client)

    await _call(hass, "create_store", name="Bakery")
    assert shopping_list.store_filters == {filter_id: edited}
    assert [op for op, _ in action_client.calls].count("create_store") == 2


@pytest.mark.parametrize("action", ["add_item", "update_item"])
async def test_item_write_checks_store_mapping_at_client_read(
    hass: HomeAssistant, action_client: ItemActionsClient, action: str
) -> None:
    """Reject the service call before sending any fields for a remapped store name."""
    client = wire.AnyListClient(
        access_token="access", refresh_token="refresh", user_id="user-1",
        is_premium_user=True, client_identifier="client-1",
    )
    item = wire._field_string(1, "item-1") + wire._field_string(16, "costco")
    list_id = wire._field_string(1, "list-1")
    metadata = list_id + b"".join(
        wire._field_message(9, wire._field_string(1, key) + wire._field_string(4, name))
        for key, name in (("market", "Seafood"), ("replacement", "Fish Market"))
    )
    fresh = wire._field_message(1, list_id + wire._field_message(4, item))
    fresh += wire._field_message(6, metadata)
    if action == "add_item":
        target, method = {"name": "Salmon"}, "add_item_with_details"
    else:
        target, method = {"item": "item-1"}, "update_item_details"
    with (
        patch.object(client, "_read_resource", return_value=fresh),
        patch.object(client, "post") as post,
        patch.object(action_client, method, side_effect=getattr(client, method)),
        pytest.raises(ServiceValidationError) as exc,
    ):
        await _call(hass, action, **target, quantity="7", stores="Fish Market")
    assert exc.value.translation_key == "store_selection_changed"
    post.assert_not_called()


@pytest.mark.parametrize("action", ["add_item", "update_item"])
async def test_item_write_detects_a_store_name_remapped_before_readback(
    hass: HomeAssistant, action_client: ItemActionsClient, action: str
) -> None:
    """Report a changed name mapping even when the written IDs are visible."""
    shopping_list = action_client.lists[0]
    if action == "add_item":
        target, method = {"name": "Salmon"}, "add_item_with_details"
    else:
        target, method = {"item": "item-1"}, "update_item_details"
    write = getattr(action_client, method)

    def write_then_remap(*args: Any) -> Any:
        """Keep the assigned ID while exposing a different store under its old name."""
        result = write(*args)
        shopping_list.stores.update({"market": "Seafood", "replacement": "Fish Market"})
        return result

    with (
        patch.object(action_client, method, side_effect=write_then_remap),
        pytest.raises(ServiceValidationError) as exc,
    ):
        await _call(hass, action, **target, stores=["Fish Market"])
    assert exc.value.translation_key == "store_selection_changed"
    assert shopping_list.items[-1].store_ids == ["market"]


async def test_replace_and_clear_stores(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Replace stores on a reused item and clear them with a store-only update."""
    await _call(hass, "add_item", name="milk", stores=["Fish Market"])
    [item] = action_client.lists[0].items
    assert (item.id, item.is_checked, item.store_ids) == ("item-1", False, ["market"])
    assert _stores(hass, "item-1") == ["Fish Market"]
    await _call(hass, "update_item", item="item-1", stores=[])
    assert item.store_ids == []
    assert (item.category, item.quantity, item.details) == ("bread", "2", "Bakery")
    assert _stores(hass, "item-1") == []


@pytest.mark.parametrize(
    ("action", "name_arg", "additional_stores", "error"),
    [
        ("add_item", {"name": "Milk"}, {}, "store_not_found"),
        ("update_item", {"item": "Milk"}, {"duplicate": "Costco"}, "store_ambiguous"),
    ],
)
async def test_invalid_stores_abort_before_mutation(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
    action: str,
    name_arg: dict[str, str],
    additional_stores: dict[str, str],
    error: str,
) -> None:
    """Reject names outside the target list and duplicate names before writes."""
    action_client.lists[0].stores.update(additional_stores)
    action_client.lists.append(fake_list("list-2", stores={"market": "Other Store"}))
    names = ["Costco"] if additional_stores else ["Fish Market", "Other Store"]
    original = deepcopy(action_client.lists[0])
    with pytest.raises(ServiceValidationError) as exc:
        await _call(hass, action, **name_arg, stores=names, notes="new notes")
    assert exc.value.translation_key == error
    assert action_client.lists[0] == original


async def test_unconfirmed_stores_raise(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Report a mismatch if AnyList acknowledges a write without storing it."""
    action_client.ignore_store_write = True
    with pytest.raises(HomeAssistantError) as exc:
        await _call(hass, "update_item", item="item-1", stores=["Fish Market"])
    assert exc.value.translation_key == "item_stores_unconfirmed"
    assert _stores(hass, "item-1") == ["Costco"]


async def test_unconfirmed_reused_item_stays_checked_for_retry(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Keep the same item eligible for reuse when a store change fails."""
    action_client.ignore_store_write = True
    with pytest.raises(HomeAssistantError) as exc:
        await _call(hass, "add_item", name="Milk", stores=["Fish Market"])
    assert exc.value.translation_key == "item_stores_unconfirmed"
    [item] = action_client.lists[0].items
    assert item.is_checked
    assert item.store_ids == ["costco"]

    action_client.ignore_store_write = False
    await _call(hass, "add_item", name="Milk", stores=["Fish Market"])
    assert action_client.lists[0].items == [item]
    assert (item.id, item.is_checked, item.store_ids) == ("item-1", False, ["market"])


async def test_checked_reuse_confirms_membership_on_the_client_read_before_uncheck(
    hass: HomeAssistant, action_client: ItemActionsClient
) -> None:
    """Keep the item checked when its membership disappears just before reopening."""
    shopping_list = action_client.lists[0]
    [item] = shopping_list.items
    client = wire.AnyListClient(
        access_token="access", refresh_token="refresh", user_id="user-1",
        is_premium_user=True, client_identifier="client-1",
    )

    def read_lists(resource: str, *, force_refresh: bool = False) -> bytes:
        """Return the item's current membership after a concurrent removal."""
        assert resource == "lists" and force_refresh
        assert item.store_ids == ["market"]
        item.store_ids = []
        raw_item = wire._field_string(1, item.id) + wire._field_string(4, item.name)
        list_id = wire._field_string(1, shopping_list.id)
        metadata = list_id + wire._field_message(
            9, wire._field_string(1, "market") + wire._field_string(4, "Fish Market")
        )
        return wire._field_message(1, list_id + wire._field_message(4, raw_item)) + (
            wire._field_message(6, metadata)
        )

    request = {"name": "Milk", "stores": ["Fish Market"]}
    with (
        patch.object(client, "_read_resource", side_effect=read_lists),
        patch.object(client, "post") as post,
        patch.object(action_client, "uncheck_item", side_effect=client.uncheck_item),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await _call(hass, "add_item", **request)
    assert exc.value.translation_key == "item_stores_unconfirmed"
    assert item.is_checked
    post.assert_not_called()

    await _call(hass, "add_item", **request)
    assert shopping_list.items == [item]
    assert not item.is_checked and item.store_ids == ["market"]


async def test_updates_read_fresh_cloud_values(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
) -> None:
    """Resolve newly added cloud items without waiting for a polling cycle."""
    action_client.lists[0].items.append(fake_item("cloud-1", "Bread", quantity="5"))
    await _call(hass, "update_item", item="cloud-1", notes="Fresh")
    assert await _description(hass, "cloud-1") == "Qty: 5 | Fresh"


async def test_duplicate_names_require_uid(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
) -> None:
    """Reject ambiguous names for add/update and accept an exact item UID."""
    action_client.lists[0].items.append(fake_item("item-2", "Milk", is_checked=True))
    for action, data in (
        ("update_item", {"item": "Milk", "notes": "Fresh"}),
        ("add_item", {"name": "Milk", "quantity": "3"}),
    ):
        with pytest.raises(ServiceValidationError):
            await _call(hass, action, **data)
    assert not any(
        name in {"update_item_details", "uncheck_item"}
        for name, _ in action_client.calls
    )
    await _call(hass, "update_item", item="item-2", quantity="3")
    assert action_client.lists[0].items[0].quantity == "2"
    assert action_client.lists[0].items[1].quantity == "3"


@pytest.mark.parametrize(
    ("action", "data"),
    [
        ("update_item", {"item": "missing", "notes": "Fresh"}),
        ("update_item", {"item": "item-1"}),
        ("add_item", {"name": "  "}),
        ("add_item", {"name": None}),
        ("add_item", {"name": "Bread", "unknown": None}),
        ("add_item", {"name": "Bread", "category": "Bakery", "category_id": "bakery"}),
        ("add_item", {"name": "Bread", "stores": {"name": "Costco"}}),
        ("update_item", {"item": "item-1", "notes": None}),
        ("update_item", {"item": "item-1", "stores": None}),
        ("update_item", {"item": "item-1", "stores": [None]}),
        ("update_item", {"item": "item-1", "product_upc": None}),
        ("update_item", {"item": "item-1", "description": "Bakery"}),
    ],
)
async def test_invalid_requests_do_not_write(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
    action: str,
    data: dict[str, Any],
) -> None:
    """Reject missing items, empty edits, blank names, and unsupported fields."""
    with pytest.raises((ServiceValidationError, vol.Invalid)):
        await _call(hass, action, **data)
    assert not any(
        name in {"update_item_details", "add_item", "add_item_with_details"}
        for name, _ in action_client.calls
    )


async def test_failed_initial_refresh_does_not_write(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
) -> None:
    """Fail closed when an action cannot obtain a fresh list snapshot."""
    action_client.fail_reads = True
    with pytest.raises(HomeAssistantError):
        await _call(hass, "update_item", item="item-1", notes="Fresh")
    assert not any(name == "update_item_details" for name, _ in action_client.calls)


async def test_failed_readback_reports_error(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
) -> None:
    """Report an unreadable post-write result instead of stale success."""
    action_client.fail_after_write = True
    with pytest.raises(HomeAssistantError):
        await _call(hass, "update_item", item="item-1", notes="Fresh")
    assert action_client.lists[0].items[0].details == "Fresh"


async def test_concurrent_partial_updates(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
) -> None:
    """Serialize concurrent custom actions and preserve both independent edits."""
    await asyncio.gather(
        _call(hass, "update_item", item="item-1", quantity="3"),
        _call(hass, "update_item", item="item-1", notes="Fresh"),
    )
    assert await _description(hass, "item-1") == "Qty: 3 | Fresh"


async def test_description_editing_stays_disabled(
    hass: HomeAssistant,
    action_client: ItemActionsClient,
) -> None:
    """Keep description writes unavailable through the generic todo actions."""
    features = hass.states.get(ENTITY).attributes["supported_features"]
    assert not features & TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "todo",
            "update_item",
            {"entity_id": ENTITY, "item": "item-1", "description": "Qty: 3 | Fresh"},
            blocking=True,
        )
