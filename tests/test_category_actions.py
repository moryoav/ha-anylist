"""Exercise category discovery and edits through Home Assistant's registry."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from unittest.mock import patch

import pytest
import voluptuous as vol

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.anylist import client as api
from custom_components.anylist.const import CONF_MEAL_PLAN_CALENDAR, DOMAIN

from .conftest import FakeAnyListClient, fake_item, fake_list

ENTITY = "todo.anylist_groceries"


class CategoryClient(FakeAnyListClient):
    """Keep server state separate from coordinator objects for category actions."""

    fail_reads = False
    fail_after_write = False
    ignore_category_write = False

    def get_lists(self):
        """Return independent snapshots and model an unavailable upstream."""
        if self.fail_reads:
            raise RuntimeError("offline")
        return deepcopy(self.lists)

    def add_item_to_category(
        self, list_id, name, category, quantity=None, details=None, at_top=False,
        store_ids=(), item_id=None, store_names=None, product_upc=None,
    ):
        """Apply an exact per-set category to a newly created server item."""
        self.calls.append(
            ("add_item_to_category", (list_id, category.id, category.category_group_id))
        )
        item = fake_item(
            item_id or "created-" + str(len(self.calls)),
            name,
            quantity=quantity,
            details=details or "",
            store_ids=list(store_ids),
            product_upc=product_upc,
        )
        item.category_assignments = [
            api.ItemCategoryAssignment(
                "new-assignment", category.category_group_id, category.id
            )
        ]
        item.category_assignment = item.category_assignments[0]
        item.category = category.match_id
        self.lists[0].items.insert(0 if at_top else len(self.lists[0].items), item)
        self.added_at_top.append(at_top)
        return item

    def create_category(self, list_id, category_set_id, name, sort_index):
        """Append a category while allowing a simulated unconfirmed server write."""
        self.calls.append(
            ("create_category", (list_id, category_set_id, name, sort_index))
        )
        category = api.ListCategory(
            "created-category-" + str(len(self.calls)),
            list_id,
            category_set_id,
            name,
            name.lower().replace(" ", "-"),
            sort_index=sort_index,
        )
        if not self.ignore_category_write:
            self.lists[0].categories.append(category)
        if self.fail_after_write:
            self.fail_reads = True
        return category

    def update_item_category(
        self,
        list_id,
        item_id,
        category,
        quantity=None,
        details=None,
        original_details=None,
        store_ids=None,
        store_names=None,
        expected_item_name=None,
        product_upc=None,
    ):
        """Change one assignment without touching metadata in the fake server."""
        self.calls.append(
            (
                "update_item_category",
                (list_id, item_id, category.id, category.category_group_id),
            )
        )
        item = next(value for value in self.lists[0].items if value.id == item_id)
        assignments = [
            value
            for value in item.category_assignments
            if value.category_group_id != category.category_group_id
        ]
        assignments.append(
            api.ItemCategoryAssignment(
                "changed", category.category_group_id, category.id
            )
        )
        item.category_assignments = assignments
        item.category_assignment = assignments[0]
        if quantity is not None:
            item.quantity = quantity
        if details is not None:
            item.details = details
        if store_ids is not None:
            item.store_ids = list(store_ids)
        if product_upc is not None:
            item.product_upc = product_upc or None
        if self.fail_after_write:
            self.fail_reads = True

    def update_item_details(
        self, list_id, item_id, quantity=None, details=None, original_details=None,
        store_ids=None, store_names=None, expected_item_name=None, product_upc=None,
    ):
        """Model independent notes and quantity edits for concurrent calls."""
        self.calls.append(("update_item_details", (list_id, item_id)))
        item = next(value for value in self.lists[0].items if value.id == item_id)
        if quantity is not None:
            item.quantity = quantity
        if details is not None:
            item.details = details
        if store_ids is not None:
            item.store_ids = list(store_ids)
        if product_upc is not None:
            item.product_upc = product_upc or None

    def uncheck_item(
        self, list_id, item_id, expected_item_name=None, store_ids=None, store_names=None,
        category_selector=None, product_upc=None,
    ):
        """Reuse a checked item without replacing its category assignments."""
        super().uncheck_item(list_id, item_id)
        next(
            value for value in self.lists[0].items if value.id == item_id
        ).is_checked = False


@pytest.fixture
async def category_client(hass: HomeAssistant) -> CategoryClient:
    """Load the real entity with two category sets and a checked original item."""
    categories = [
        api.ListCategory("cold-a", "list-1", "set-a", "Dairy", "dairy"),
        api.ListCategory(
            "tools-a", "list-1", "set-a", "Workshop Supplies", "workshop-supplies"
        ),
        api.ListCategory("other-a", "list-1", "set-a", "Other", "other"),
        api.ListCategory("cold-b", "list-1", "set-b", "Cold aisle", "dairy"),
    ]
    original = fake_item(
        "original", "Original", quantity="2", details="Keep notes", is_checked=True
    )
    original.category_assignments = [
        api.ItemCategoryAssignment("a", "set-a", "cold-a"),
        api.ItemCategoryAssignment("b", "set-b", "cold-b"),
    ]
    original.category_assignment = original.category_assignments[0]
    original.photo_ids = ["photo-to-keep"]
    original.product_upc = "barcode-to-keep"
    shopping_list = fake_list(items=[original], categories=categories)
    shopping_list.category_sets = [
        api.CategorySet("set-a", "list-1", "First store", "other-a"),
        api.CategorySet("set-b", "list-1", "Second store", "cold-b"),
        api.CategorySet("empty", "list-1", "Unused layout"),
    ]
    client = CategoryClient(lists=[shopping_list])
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


async def call(hass, action, **data):
    """Use the same target and response handling as a real HA automation."""
    return await hass.services.async_call(
        DOMAIN,
        action,
        {"entity_id": ENTITY, **data},
        blocking=True,
        return_response=action in ("get_categories", "create_category"),
    )


async def test_discovery_is_fresh_and_attribute_includes_empty_categories(
    hass, category_client
):
    """Return all category metadata and counts, keyed by the target entity."""
    response = (await call(hass, "get_categories"))[ENTITY]
    assert response["category_names"] == [
        "Dairy",
        "Workshop Supplies",
        "Other",
        "Cold aisle",
    ]
    assert all("total_count" not in value for value in response["categories"])
    counted = (await call(hass, "get_categories", include_counts=True))[ENTITY]
    assert counted["categories"][0]["completed_count"] == 1
    assert counted["categories"][1]["total_count"] == 0
    assert (
        hass.states.get(ENTITY).attributes["available_categories"]
        == counted["categories"]
    )
    recorder_exclusions = hass.states.get(ENTITY).state_info["unrecorded_attributes"]
    assert "available_categories" in recorder_exclusions
    assert "items_by_category" not in recorder_exclusions
    category_client.lists[0].categories[1].name = "Renamed in app"
    fresh = (await call(hass, "get_categories", category_set_id="set-a"))[ENTITY]
    assert fresh["category_names"] == ["Dairy", "Renamed in app", "Other"]
    assert len(fresh["category_sets"]) == 1
    assert (await call(hass, "get_categories", category_set_id="empty"))[ENTITY][
        "categories"
    ] == []


async def test_discovery_keeps_multiple_target_responses_separate(
    hass, category_client
):
    """Return one catalog per target without borrowing categories from another list."""
    category_client.lists.append(fake_list("list-2", "Hardware", items=[]))
    await hass.services.async_call(DOMAIN, "refresh", {}, blocking=True)
    await hass.async_block_till_done()
    second_entity = "todo.anylist_hardware"
    response = await hass.services.async_call(
        DOMAIN,
        "get_categories",
        {"entity_id": [ENTITY, second_entity], "include_counts": True},
        blocking=True,
        return_response=True,
    )
    assert response[ENTITY]["category_names"][0] == "Dairy"
    assert response[second_entity] == {
        "list_id": "list-2",
        "category_names": [],
        "categories": [],
        "category_sets": [],
    }


@pytest.mark.parametrize(
    "selector",
    [
        {"category": " Workshop   SUPPLIES "},
        {"category": "workshop-supplies"},
        {"category_id": "tools-a"},
        {"category": None, "category_id": "tools-a"},
        {"category": "Workshop Supplies", "category_id": None},
        {"category": "Workshop Supplies", "category_set_id": "set-a"},
    ],
)
async def test_add_category_selection_keeps_quantity_notes_and_position(
    hass, category_client, selector
):
    """Create an exact-category item, returning its UID and keeping its position."""
    category_client.lists[0].new_item_position = "top"
    response = await hass.services.async_call(
        DOMAIN,
        "add_item",
        {
            "entity_id": ENTITY,
            "name": "Scanner product",
            "quantity": "4",
            "notes": "Keep text",
            **selector,
        },
        blocking=True,
        return_response=True,
    )
    item = category_client.lists[0].items[0]
    assert response == {ENTITY: {"uid": item.id, "created": True}}
    assert (item.name, item.quantity, item.details) == (
        "Scanner product",
        "4",
        "Keep text",
    )
    assert item.category_assignments[0].category_id == "tools-a"
    assert category_client.added_at_top == [True]


async def test_explicit_set_scopes_a_duplicate_match_id(hass, category_client):
    """Disambiguate repeated aliases using an explicit set ID."""
    category_client.lists[0].categories[0].name = "Milk shelf"
    await call(hass, "add_item", name="New", category="dairy", category_set_id="set-b")
    assert (
        category_client.lists[0].items[-1].category_assignments[0].category_id
        == "cold-b"
    )


@pytest.mark.parametrize("name", ["New", "Original"])
@pytest.mark.parametrize(
    "selector",
    [
        {"category": "Missing category"},
        {"category": ""},
        {"category": "  "},
        {"category_id": "missing-id"},
        {"category": "Dairy", "category_set_id": "missing-set"},
        {"category_id": "cold-b", "category_set_id": "set-a"},
        {"category_set_id": "set-a"},
    ],
)
async def test_invalid_add_changes_nothing(hass, category_client, name, selector):
    """Reject a bad category before adding, changing fields, or unchecking."""
    before = deepcopy(category_client.lists)
    with pytest.raises(ServiceValidationError):
        await call(
            hass, "add_item", name=name, quantity="7", notes="Do not write", **selector
        )
    assert category_client.lists == before
    assert not any(
        n.startswith(("add_item", "update_item", "uncheck"))
        for n, _ in category_client.calls
    )


async def test_ambiguous_add_does_not_choose_the_first_set(hass, category_client):
    """Require an exact selection when category names collide across sets."""
    category_client.lists[0].categories[3].name = "Dairy"
    with pytest.raises(ServiceValidationError):
        await call(hass, "add_item", name="New", category="Dairy")
    assert not any(n.startswith("add_item") for n, _ in category_client.calls)


@pytest.mark.parametrize("removed", [False, True])
async def test_add_retry_rejects_a_category_that_changed(hass, category_client, removed):
    """Revalidate the category before restoring stores or reopening an item."""
    shopping_list = category_client.lists[0]
    shopping_list.stores["costco"] = "Costco"
    original_add = category_client.add_item_to_category

    def add_without_stores(*args):
        """Simulate a successful category assignment with a partial store write."""
        item = original_add(*args)
        item.store_ids = []
        return item

    selector = {"category_id": "tools-a"} if removed else {"category": "Workshop Supplies"}
    data = {"name": "Tape", "stores": ["Costco"], **selector}
    with (
        patch.object(category_client, "add_item_to_category", side_effect=add_without_stores),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await call(hass, "add_item", **data)
    assert exc.value.translation_key == "item_stores_unconfirmed"
    item = shopping_list.items[-1]
    item.is_checked = True
    if removed:
        shopping_list.categories.pop(1)
    else:
        shopping_list.categories[3].name = "Workshop Supplies"

    with pytest.raises(ServiceValidationError) as exc:
        await call(hass, "add_item", **data)
    assert exc.value.translation_key == ("category_not_found" if removed else "category_ambiguous")
    assert item.is_checked and not item.store_ids


@pytest.mark.parametrize("method", ["async_match_pending_creation", "async_set_pending_creation"])
async def test_add_validates_categories_after_retry_storage(hass, category_client, method):
    """Use a category snapshot published while the action was awaiting storage."""
    shopping_list = category_client.lists[0]
    shopping_list.stores["costco"] = "Costco"
    [entry] = hass.config_entries.async_entries(DOMAIN)
    sync_store = entry.runtime_data.sync_store
    original = getattr(sync_store, method)

    async def remove_category_during_storage(*args, **kwargs):
        """Publish a category deletion before the action resumes."""
        result = await original(*args, **kwargs)
        shopping_list.categories.pop(1)
        await entry.runtime_data.coordinator.async_refresh()
        return result

    with (
        patch.object(sync_store, method, side_effect=remove_category_during_storage),
        pytest.raises(ServiceValidationError) as exc,
    ):
        await call(hass, "add_item", name="Tape", category_id="tools-a", stores=["Costco"])
    assert exc.value.translation_key == "category_not_found"
    assert not any(action.startswith("add_item") for action, _ in category_client.calls)


@pytest.mark.parametrize("category_changed", [False, True])
async def test_add_retry_applies_the_current_explicit_category(
    hass, category_client, category_changed
):
    """Restore stores and apply a category change only when the name resolves differently."""
    shopping_list = category_client.lists[0]
    shopping_list.stores["costco"] = "Costco"
    original_add = category_client.add_item_to_category

    def add_without_stores(*args):
        """Save the category assignment without saving the requested stores."""
        item = original_add(*args)
        item.store_ids = []
        return item

    data = {"name": "Tape", "category": "Workshop Supplies", "stores": ["Costco"]}
    with (
        patch.object(category_client, "add_item_to_category", side_effect=add_without_stores),
        pytest.raises(HomeAssistantError),
    ):
        await call(hass, "add_item", **data)
    item = shopping_list.items[-1]
    if category_changed:
        shopping_list.categories[1].name = "Former Workshop Supplies"
        shopping_list.categories[2].name = "Workshop Supplies"

    await call(hass, "add_item", **data)
    assert shopping_list.items[1:] == [item]
    assert item.store_ids == ["costco"]
    assert item.category_assignment.category_id == ("other-a" if category_changed else "tools-a")
    assert any(op == "update_item_category" for op, _ in category_client.calls) == category_changed


@pytest.mark.parametrize(
    ("name", "method"),
    [("Tape", "add_item_to_category"), ("Original", "update_item_category")],
)
async def test_store_aware_add_requires_category_readback(hass, category_client, name, method):
    """Retain the item identity when the category write is unconfirmed."""
    shopping_list = category_client.lists[0]
    shopping_list.stores["costco"] = "Costco"
    original_item = shopping_list.items[0]
    original_assignments = original_item.category_assignments
    save = getattr(category_client, method)

    def save_only_stores(*args, **kwargs):
        """Apply all fields except the explicit category."""
        result = save(*args, **kwargs)
        if result is None:
            original_item.category_assignments = original_assignments
            original_item.category_assignment = original_assignments[0]
        else:
            result.category_assignments = []
            result.category_assignment = None
            result.category = None
        return result

    data = {"name": name, "category": "Workshop Supplies", "stores": ["Costco"]}
    with (
        patch.object(category_client, method, side_effect=save_only_stores),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await call(hass, "add_item", **data)
    assert exc.value.translation_key == "item_category_unconfirmed"
    item = next(item for item in shopping_list.items if item.name == name)
    assert item.store_ids == ["costco"]
    if name == "Original":
        assert item.is_checked
    else:
        [entry] = hass.config_entries.async_entries(DOMAIN)
        store = entry.runtime_data.sync_store
        [record] = (await store._pending_creations.async_load()).values()
        assert record["values"] == [item.id]
        assert record["observed_ids"] == [item.id]

    await call(hass, "add_item", **data)
    assert [other for other in shopping_list.items if other.name == name] == [item]
    assert not item.is_checked
    assert any(
        assignment.category_group_id == "set-a" and assignment.category_id == "tools-a"
        for assignment in item.category_assignments
    )


async def test_checked_reuse_keeps_retry_target_when_reopened_before_readback(
    hass, category_client
):
    """Retry the same item when another client reopens it during a partial write."""
    shopping_list = category_client.lists[0]
    shopping_list.stores["costco"] = "Costco"
    [item] = shopping_list.items
    assignments = item.category_assignments
    update = category_client.update_item_category

    def save_stores_and_reopen(*args, **kwargs):
        """Keep the old category and simulate another client reopening the item."""
        update(*args, **kwargs)
        item.category_assignments = assignments
        item.category_assignment = assignments[0]
        item.is_checked = False

    data = {"name": "Original", "category": "Workshop Supplies", "stores": ["Costco"]}
    with (
        patch.object(category_client, "update_item_category", side_effect=save_stores_and_reopen),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await call(hass, "add_item", **data)
    assert exc.value.translation_key == "item_category_unconfirmed"
    assert not item.is_checked and item.store_ids == ["costco"]

    await call(hass, "add_item", **data)
    assert shopping_list.items == [item]
    assert any(
        assignment.category_group_id == "set-a" and assignment.category_id == "tools-a"
        for assignment in item.category_assignments
    )


async def test_checked_reuse_rejects_rebound_category_before_uncheck(hass, category_client):
    """Recheck the category if it changes after the field write and before reopening."""
    shopping_list = category_client.lists[0]
    shopping_list.stores["costco"] = "Costco"
    [item] = shopping_list.items
    write = category_client.update_item_category

    def update_then_rebind(*args, **kwargs):
        """Rebind the name after writing the originally requested category."""
        write(*args, **kwargs)
        shopping_list.categories[1].name = "Former Workshop Supplies"
        shopping_list.categories[2].name = "Workshop Supplies"

    data = {"name": "Original", "category": "Workshop Supplies", "stores": ["Costco"]}
    with (
        patch.object(category_client, "update_item_category", side_effect=update_then_rebind),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await call(hass, "add_item", **data)
    assert exc.value.translation_key == "item_category_unconfirmed"
    assert item.is_checked

    await call(hass, "add_item", **data)
    assert shopping_list.items == [item]
    assert not item.is_checked
    assert any(
        assignment.category_group_id == "set-a" and assignment.category_id == "other-a"
        for assignment in item.category_assignments
    )


async def test_upc_with_a_selected_category(hass, category_client):
    """Keep the requested UPC when creating and moving an explicitly categorized item."""
    await call(
        hass, "add_item", name="Scanner", category_id="tools-a", product_upc="00123456",
    )
    item = category_client.lists[0].items[-1]
    assert item.category_assignment.category_id == "tools-a"
    assert item.product_upc == "00123456"
    await call(
        hass, "update_item", item=item.id, category_id="other-a", product_upc="00987654",
    )
    assert item.category_assignment.category_id == "other-a"
    assert item.product_upc == "00987654"


async def test_checked_reuse_checks_category_selector_on_client_read(hass, category_client):
    """Leave the item checked when the final client read sees a rebound category."""
    shopping_list = category_client.lists[0]
    shopping_list.stores["costco"] = "Costco"
    [item] = shopping_list.items
    client = api.AnyListClient(
        access_token="access", refresh_token="refresh", user_id="user-1",
        is_premium_user=True, client_identifier="client-1",
    )

    def read_lists(resource, *, force_refresh=False):
        """Expose the new category identity only in the guarded read."""
        assert resource == "lists" and force_refresh
        shopping_list.categories[1].name = "Former Workshop Supplies"
        shopping_list.categories[2].name = "Workshop Supplies"
        list_id = api._field_string(1, shopping_list.id)
        group = api._field_string(1, "set-a") + api._field_string(3, shopping_list.id)
        group += b"".join(
            api._field_message(
                5, api._field_string(1, category.id) + api._field_string(5, category.name)
            )
            for category in shopping_list.categories if category.category_group_id == "set-a"
        )
        metadata = list_id + api._field_message(7, api._field_message(1, group))
        metadata += api._field_message(
            9, api._field_string(1, "costco") + api._field_string(4, "Costco")
        )
        raw_item = api._field_string(1, item.id) + api._field_string(4, item.name)
        raw_item += api._field_string(16, "costco") + b"".join(
            api._field_message(20, api._pb_list_item_category_assignment(assignment))
            for assignment in item.category_assignments
        )
        return api._field_message(1, list_id + api._field_message(4, raw_item)) + (
            api._field_message(6, metadata)
        )

    data = {"name": "Original", "category": "Workshop Supplies", "stores": ["Costco"]}
    with (
        patch.object(client, "_read_resource", side_effect=read_lists),
        patch.object(client, "post") as post,
        patch.object(category_client, "uncheck_item", side_effect=client.uncheck_item),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await call(hass, "add_item", **data)
    assert exc.value.translation_key == "item_category_unconfirmed"
    assert item.is_checked
    post.assert_not_called()

    await call(hass, "add_item", **data)
    assert shopping_list.items == [item]
    assert not item.is_checked
    assert any(
        assignment.category_group_id == "set-a" and assignment.category_id == "other-a"
        for assignment in item.category_assignments
    )


@pytest.mark.parametrize("with_fields", [False, True])
async def test_reuse_applies_explicit_category_and_preserves_metadata(
    hass, category_client, with_fields
):
    """Override a checked item's old category while preserving its UID and other set."""
    before = deepcopy(vars(category_client.lists[0].items[0]))
    fields = {"quantity": "5", "notes": "Updated"} if with_fields else {}
    await call(hass, "add_item", name="Original", category_id="tools-a", **fields)
    item = category_client.lists[0].items[0]
    assert (
        len(category_client.lists[0].items) == 1
        and item.id == "original"
        and not item.is_checked
    )
    assert (
        item.photo_ids == before["photo_ids"]
        and item.product_upc == before["product_upc"]
    )
    assert (
        next(v for v in item.category_assignments if v.category_group_id == "set-b")
        == before["category_assignments"][1]
    )
    assert (
        next(
            v for v in item.category_assignments if v.category_group_id == "set-a"
        ).category_id
        == "tools-a"
    )
    assert item.quantity == ("5" if with_fields else "2")
    assert item.details == ("Updated" if with_fields else "Keep notes")


async def test_reuse_without_category_preserves_assignments(hass, category_client):
    """Retain previous unchecked-item reuse behavior when category is omitted."""
    before = deepcopy(vars(category_client.lists[0].items[0]))
    await call(hass, "add_item", name="Original")
    assert vars(category_client.lists[0].items[0]) == {**before, "is_checked": False}


@pytest.mark.parametrize("source", ["rules", "items", "favourites"])
async def test_explicit_category_overrides_every_known_source(
    hass, category_client, source
):
    """Honor the caller's choice even when AnyList knows a different category."""
    if source == "rules":
        category_client.lists[0].category_assignments = [
            api.ItemCategoryAssignment(
                "rule-a", "set-a", "cold-a", item_name="Scan", category_match_id="dairy"
            )
        ]
    else:
        stale = fake_item("old", "Scan", category="dairy")
        if source == "items":
            category_client.lists[0].items.append(stale)
        else:
            favourite = fake_list("favourite", items=[stale])
            favourite.shopping_list_id = "list-1"
            category_client.favourites = [favourite]
    await call(hass, "add_item", name="Scan", category="Workshop Supplies")
    assert (
        category_client.lists[0].items[-1].category_assignments[0].category_id
        == "tools-a"
    )


async def test_omitted_category_keeps_known_categorization(hass, category_client):
    """Keep the learned Dairy association on an add with no category input."""
    category_client.lists[0].category_assignments = [
        api.ItemCategoryAssignment(
            "rule-a", "set-a", "cold-a", item_name="Milk", category_match_id="dairy"
        )
    ]
    await call(hass, "add_item", name="Milk")
    assert any(
        n == "add_item_with_details" and args[4] == "dairy"
        for n, args in category_client.calls
    )


@pytest.mark.parametrize("source", ["items", "favourites"])
async def test_cleared_learned_category_blocks_legacy_fallback(
    hass, category_client, source
):
    """Keep an explicit learned clear when adding without a category input."""
    category_client.lists[0].category_assignments = [
        api.ItemCategoryAssignment("cleared-rule", "set-a", "", item_name="Scan")
    ]
    stale_item = fake_item("stale", "Scan", category="dairy")
    if source == "items":
        category_client.lists[0].items.append(stale_item)
    else:
        favourite = fake_list("favourite", items=[stale_item])
        favourite.shopping_list_id = "list-1"
        category_client.favourites = [favourite]
    await call(hass, "add_item", name="Scan")
    assert ("add_item", ("list-1", "Scan")) in category_client.calls
    assert not any(
        name in ("add_item_with_details", "add_item_to_category")
        for name, _ in category_client.calls
    )


@pytest.mark.parametrize("with_fields", [False, True])
async def test_update_category_is_explicit_and_preserves_other_sets(
    hass, category_client, with_fields
):
    """Move checked items explicitly without clearing unrelated fields or sets."""
    before = deepcopy(vars(category_client.lists[0].items[0]))
    fields = {"quantity": "3", "notes": "Changed notes"} if with_fields else {}
    await call(hass, "update_item", item="original", category_id="tools-a", **fields)
    item = category_client.lists[0].items[0]
    assert item.is_checked and item.photo_ids == before["photo_ids"]
    assert item.product_upc == before["product_upc"]
    assert item.name == before["name"]
    assert (
        next(
            value
            for value in item.category_assignments
            if value.category_group_id == "set-b"
        )
        == before["category_assignments"][1]
    )
    assert (
        next(
            value
            for value in item.category_assignments
            if value.category_group_id == "set-a"
        ).category_id
        == "tools-a"
    )
    assert item.quantity == ("3" if with_fields else "2")
    assert item.details == ("Changed notes" if with_fields else "Keep notes")


@pytest.mark.parametrize(
    "selector",
    [
        {"category": "missing"},
        {"category": ""},
        {"category_id": "cold-b", "category_set_id": "set-a"},
        {"category": "Dairy", "category_set_id": "foreign"},
        {"category": "Dairy", "category_id": "cold-a"},
    ],
)
async def test_invalid_edit_never_partially_changes_notes(
    hass, category_client, selector
):
    """Validate every category selector before sending any requested update."""
    before = deepcopy(vars(category_client.lists[0].items[0]))
    with pytest.raises((ServiceValidationError, vol.Invalid)):
        await call(
            hass,
            "update_item",
            item="original",
            notes="Must not be applied",
            **selector,
        )
    assert vars(category_client.lists[0].items[0]) == before
    assert not any(name.startswith("update_item") for name, _ in category_client.calls)


async def test_ambiguous_edit_and_duplicate_item_names_require_ids(
    hass, category_client
):
    """Require exact item/category selection when names collide."""
    category_client.lists[0].categories[3].name = "Dairy"
    with pytest.raises(ServiceValidationError):
        await call(hass, "update_item", item="original", category="Dairy")
    duplicate = deepcopy(category_client.lists[0].items[0])
    duplicate.id = "second"
    category_client.lists[0].items.append(duplicate)
    with pytest.raises(ServiceValidationError):
        await call(hass, "update_item", item="Original", category_id="tools-a")
    await call(hass, "update_item", item="second", category_id="tools-a")
    assert (
        category_client.lists[0].items[0].category_assignments[0].category_id
        == "cold-a"
    )


async def test_discovery_and_edits_fail_on_unavailable_readback(hass, category_client):
    """Never return a stale catalog or silently report a failed write readback."""
    category_client.fail_reads = True
    with pytest.raises(HomeAssistantError):
        await call(hass, "get_categories", include_counts=True)
    category_client.fail_reads = False
    await hass.services.async_call(DOMAIN, "refresh", {}, blocking=True)
    category_client.fail_reads = True
    with pytest.raises(HomeAssistantError):
        await call(hass, "update_item", item="original", category_id="tools-a")
    assert not any(name.startswith("update_item") for name, _ in category_client.calls)
    category_client.fail_reads = False
    await hass.services.async_call(DOMAIN, "refresh", {}, blocking=True)
    category_client.fail_after_write = True
    with pytest.raises(HomeAssistantError):
        await call(hass, "update_item", item="original", category_id="tools-a")


async def test_concurrent_category_and_notes_edits_preserve_both(hass, category_client):
    """Serialize custom actions so partial category and text edits coexist."""
    await asyncio.gather(
        call(hass, "update_item", item="original", category_id="tools-a"),
        call(hass, "update_item", item="original", notes="Concurrent notes"),
    )
    item = category_client.lists[0].items[0]
    assert item.details == "Concurrent notes"
    assert (
        next(
            value
            for value in item.category_assignments
            if value.category_group_id == "set-a"
        ).category_id
        == "tools-a"
    )


async def test_unknown_discovery_set_does_not_write(hass, category_client):
    """Reject a stale set selector without making any cloud mutation."""
    with pytest.raises(ServiceValidationError):
        await call(hass, "get_categories", category_set_id="unknown")
    assert not any(
        name.startswith(("add_item", "update_item"))
        for name, _ in category_client.calls
    )


async def test_create_category_returns_fresh_identity_and_updates_attribute(
    hass, category_client
):
    """Read a new category back and use its returned ID in a following add."""
    category_client.lists[0].categories[1].sort_index = 4
    response = (
        await call(
            hass, "create_category", name="  Home Supplies  ", category_set_id="set-a"
        )
    )[ENTITY]
    assert (
        response["name"] == "Home Supplies" and response["category_set_id"] == "set-a"
    )
    assert response["category_set_name"] == "First store"
    assert category_client.lists[0].categories[-1].sort_index == 5
    assert any(
        value["id"] == response["id"]
        for value in hass.states.get(ENTITY).attributes["available_categories"]
    )
    await call(hass, "add_item", name="Scanner", category_id=response["id"])
    assert (
        category_client.lists[0].items[-1].category_assignments[0].category_id
        == response["id"]
    )


async def test_create_category_single_set_and_response_optional(hass, category_client):
    """Infer a single set and allow an automation that does not request a response."""
    category_client.lists[0].category_sets = [category_client.lists[0].category_sets[0]]
    category_client.lists[0].categories = [
        value
        for value in category_client.lists[0].categories
        if value.category_group_id == "set-a"
    ]
    await hass.services.async_call(
        DOMAIN,
        "create_category",
        {"entity_id": ENTITY, "name": "Hardware"},
        blocking=True,
    )
    assert category_client.lists[0].categories[-1].category_group_id == "set-a"


async def test_create_category_accepts_empty_set_and_same_name_in_another_set(
    hass, category_client
):
    """Permit a name that exists elsewhere while targeting a specific empty set."""
    response = (
        await call(hass, "create_category", name="Dairy", category_set_id="empty")
    )[ENTITY]
    assert response["category_set_id"] == "empty"
    assert category_client.lists[0].categories[-1].sort_index == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"name": ""},
        {"name": "  "},
        {"name": "New"},
        {"name": "New", "category_set_id": "foreign"},
        {"name": " DAIRY ", "category_set_id": "set-a"},
    ],
)
async def test_invalid_create_category_never_writes(hass, category_client, fields):
    """Reject blank names, unspecified multiple sets, and same-set duplicates."""
    before = deepcopy(category_client.lists)
    with pytest.raises(ServiceValidationError):
        await call(hass, "create_category", **fields)
    assert category_client.lists == before
    assert not any(name == "create_category" for name, _ in category_client.calls)


@pytest.mark.parametrize("phase", ["before", "after"])
async def test_create_category_reports_failed_cloud_reads(hass, category_client, phase):
    """Fail pre-write reads safely and report a failed post-write confirmation."""
    category_client.fail_reads = phase == "before"
    category_client.fail_after_write = phase == "after"
    with pytest.raises(HomeAssistantError):
        await call(hass, "create_category", name="New", category_set_id="set-a")
    assert sum(name == "create_category" for name, _ in category_client.calls) == (
        0 if phase == "before" else 1
    )


async def test_create_category_requires_server_readback(hass, category_client):
    """Report an ignored server write rather than returning a fabricated category."""
    category_client.ignore_category_write = True
    with pytest.raises(HomeAssistantError):
        await call(hass, "create_category", name="Missing", category_set_id="set-a")


async def test_concurrent_category_creation_rechecks_duplicate_names(
    hass, category_client
):
    """Serialize creates so competing requests do not create same-set duplicates."""
    results = await asyncio.gather(
        call(hass, "create_category", name="New", category_set_id="set-a"),
        call(hass, "create_category", name=" NEW ", category_set_id="set-a"),
        return_exceptions=True,
    )
    assert sum(isinstance(value, ServiceValidationError) for value in results) == 1
    assert sum(name == "create_category" for name, _ in category_client.calls) == 1


async def test_failed_reused_category_write_does_not_uncheck(hass, category_client):
    """Keep the checked state when the requested category operation fails."""
    before = deepcopy(category_client.lists)
    with patch.object(
        category_client, "update_item_category", side_effect=RuntimeError("offline")
    ):
        with pytest.raises(HomeAssistantError):
            await call(hass, "add_item", name="Original", category_id="tools-a")
    assert category_client.lists == before
    assert not any(name == "uncheck_item" for name, _ in category_client.calls)
