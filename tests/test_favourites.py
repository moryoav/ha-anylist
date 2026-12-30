"""Tests for favourites, from their wire format to Home Assistant actions."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.anylist import client as wire
from custom_components.anylist.const import CONF_MEAL_PLAN_CALENDAR, DOMAIN

from .conftest import FakeAnyListClient, fake_list

GROCERIES = "todo.anylist_groceries"
HARDWARE = "todo.anylist_hardware"


def _favourite(item_id: str, name: str, *fields: bytes) -> bytes:
    """Build one favourite PBListItem with optional extra fields."""
    return wire._field_string(1, item_id) + wire._field_string(4, name) + b"".join(fields)


def _response(*lists: tuple[str, str, list[bytes]]) -> bytes:
    """Build a PBStarterListsResponseV2 holding favourites lists."""
    return wire._field_message(
        3,
        b"".join(
            wire._field_message(
                1,
                wire._field_message(
                    1,
                    wire._field_string(1, favourites_id)
                    + wire._field_string(3, "Favorite Items")
                    + b"".join(wire._field_message(4, item) for item in items)
                    + wire._field_string(6, shopping_list_id),
                ),
            )
            for favourites_id, shopping_list_id, items in lists
        ),
    )


def _assignment(set_id: str, category_id: str) -> bytes:
    """Build the saved assignment for one category set."""
    return wire._field_message(
        20,
        wire._field_string(1, f"assignment-{set_id}")
        + wire._field_string(2, set_id)
        + wire._field_string(3, category_id),
    )


def _exact_category_response(*additional_fields: bytes) -> bytes:
    """Build a favourite with an exact category and a conflicting match ID."""
    item = _favourite(
        "milk",
        "Milk",
        wire._field_string(13, "other"),
        _assignment("set-2", "cold"),
        *additional_fields,
    )
    return _response(("fav-groceries", "list-1", [item]))


class FavouritesClient(FakeAnyListClient):
    """Fake client whose favourites come from the real response parser."""

    response = _response(
        (
            "fav-groceries",
            "list-1",
            [
                _favourite(
                    "milk",
                    "Milk",
                    wire._field_string(5, "Semi-skimmed"),
                    wire._field_string(11, "other"),
                    wire._field_string(13, "dairy"),
                    wire._field_message(21, wire._field_string(3, "2 L")),
                ),
                _favourite("bread", "Bread"),
                _favourite("bulbs", "Bulbs", wire._field_string(13, "removed-category")),
            ],
        ),
        ("fav-hardware", "list-2", [_favourite("nails", "Nails")]),
    )
    fail_reads = False

    def get_favourites_lists(self):
        """Parse the synthetic response, or fail like an unreachable service."""
        if self.fail_reads:
            raise wire.AnyListError("Synthetic favourites failure")
        return wire._parse_favourites_lists_response(self.response)


@pytest.fixture
async def favourites_client(hass: HomeAssistant) -> FavouritesClient:
    """Set up two lists that each have their own favourites."""
    client = FavouritesClient(
        lists=[
            fake_list(
                items=[],
                stores={"warehouse-id": "Warehouse"},
                categories=[
                    wire.ListCategory("cold", "list-1", "set-1", "Dairy", "dairy"),
                    wire.ListCategory("other", "list-1", "set-1", "Other", "other"),
                    wire.ListCategory(
                        "cold", "list-1", "set-2", "Cold storage", "cold-storage"
                    ),
                    wire.ListCategory("pantry", "list-1", "set-2", "Pantry", "pantry"),
                    wire.ListCategory("dairy-2", "list-1", "set-2", "Dairy aisle", "dairy"),
                ],
            ),
            fake_list("list-2", "Hardware", items=[]),
        ]
    )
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


async def _get_favourites(hass: HomeAssistant, *entity_ids: str) -> dict:
    """Read favourites the way an automation does."""
    return await hass.services.async_call(
        DOMAIN,
        "get_favourites",
        {"entity_id": list(entity_ids)},
        blocking=True,
        return_response=True,
    )


@pytest.mark.parametrize(
    ("fields", "quantity", "category"),
    [
        (
            [wire._field_string(18, "2"), wire._field_string(11, "dairy")],
            "2",
            "dairy",
        ),
        (
            [
                wire._field_message(21, wire._field_string(3, "2 L")),
                wire._field_string(11, "other"),
                wire._field_string(13, "dairy"),
            ],
            "2 L",
            "dairy",
        ),
        ([], None, None),
    ],
    ids=["legacy", "current", "name-only"],
)
def test_favourite_reads_the_same_fields_as_a_list_item(fields, quantity, category):
    """Read current quantity and category fields, falling back to legacy ones."""
    item = wire._parse_favourite_item(_favourite("milk", "Milk", *fields), "fav-1")

    assert item == wire.FavouriteItem(
        "milk", "fav-1", "Milk", quantity=quantity, category=category
    )


async def test_get_favourites_returns_only_the_targeted_list(
    hass: HomeAssistant, favourites_client: FavouritesClient
) -> None:
    """Return each list's own favourites, with null for anything not saved."""
    response = await _get_favourites(hass, GROCERIES)

    assert response == {
        GROCERIES: {
            "list_id": "list-1",
            "favourites": [
                {
                    "id": "milk",
                    "name": "Milk",
                    "quantity": "2 L",
                    "notes": "Semi-skimmed",
                    "category": "Dairy",
                },
                {
                    "id": "bread",
                    "name": "Bread",
                    "quantity": None,
                    "notes": None,
                    "category": None,
                },
                {
                    "id": "bulbs",
                    "name": "Bulbs",
                    "quantity": None,
                    "notes": None,
                    "category": None,
                },
            ],
        }
    }


async def test_get_favourites_keeps_multiple_targets_separate(
    hass: HomeAssistant, favourites_client: FavouritesClient
) -> None:
    """Key the response by entity so one call can read several lists."""
    response = await _get_favourites(hass, GROCERIES, HARDWARE)

    assert [item["name"] for item in response[GROCERIES]["favourites"]] == [
        "Milk",
        "Bread",
        "Bulbs",
    ]
    assert [item["name"] for item in response[HARDWARE]["favourites"]] == ["Nails"]


async def test_quick_add_favourite_with_null_quantity_and_notes(
    hass: HomeAssistant, favourites_client: FavouritesClient
) -> None:
    """Create an item from a favourite whose optional details are unset."""
    favourites = (await _get_favourites(hass, GROCERIES))[GROCERIES]["favourites"]
    bread = next(item for item in favourites if item["name"] == "Bread")
    assert bread["quantity"] is None
    assert bread["notes"] is None

    response = await hass.services.async_call(
        DOMAIN,
        "add_item",
        {
            "entity_id": GROCERIES,
            "name": bread["name"],
            "quantity": bread["quantity"],
            "notes": bread["notes"],
        },
        blocking=True,
        return_response=True,
    )

    [item] = favourites_client.lists[0].items
    assert response == {GROCERIES: {"uid": item.id, "created": True}}
    assert (item.name, item.quantity, item.details) == ("Bread", None, None)


async def test_get_favourites_reads_changes_and_empty_lists(
    hass: HomeAssistant, favourites_client: FavouritesClient
) -> None:
    """Follow changes made in AnyList, down to a list without favourites."""
    favourites_client.response = _response(
        ("fav-groceries", "list-1", [_favourite("eggs", "Eggs")])
    )
    response = await _get_favourites(hass, GROCERIES, HARDWARE)

    assert [item["name"] for item in response[GROCERIES]["favourites"]] == ["Eggs"]
    assert response[HARDWARE] == {"list_id": "list-2", "favourites": []}


async def test_get_favourites_reports_a_failed_read(
    hass: HomeAssistant, favourites_client: FavouritesClient
) -> None:
    """Fail visibly instead of returning favourites from an earlier read."""
    favourites_client.fail_reads = True

    with pytest.raises(HomeAssistantError):
        await _get_favourites(hass, GROCERIES)


@pytest.mark.parametrize(
    ("entity_id", "expected"),
    [
        (GROCERIES, ("add_item_with_details", ("list-1", "milk", None, None, "dairy", None))),
        (HARDWARE, ("add_item", ("list-2", "milk"))),
    ],
)
async def test_adding_an_item_uses_the_category_of_its_favourite(
    hass: HomeAssistant, favourites_client: FavouritesClient, entity_id, expected
) -> None:
    """Categorize from the list's own favourites, never from another list's."""
    await hass.services.async_call(
        DOMAIN, "add_item", {"entity_id": entity_id, "name": "milk"}, blocking=True
    )

    adds = [call for call in favourites_client.calls if call[0].startswith("add_item")]
    assert adds == [expected]


async def test_get_favourites_prefers_the_exact_saved_category(
    hass: HomeAssistant, favourites_client: FavouritesClient
) -> None:
    """Read the category from its saved set even when IDs or aliases overlap."""
    favourites_client.response = _exact_category_response()

    response = await _get_favourites(hass, GROCERIES)

    [item] = response[GROCERIES]["favourites"]
    assert item["category"] == "Cold storage"


async def test_adding_a_favourite_sends_its_exact_category_assignment(
    hass: HomeAssistant, favourites_client: FavouritesClient
) -> None:
    """Write the saved set and category IDs to the outgoing list-item payload."""
    favourites_client.response = _exact_category_response()
    await _get_favourites(hass, GROCERIES)

    await hass.services.async_call(
        DOMAIN, "add_item", {"entity_id": GROCERIES, "name": "milk"}, blocking=True
    )

    [add_args] = [
        args for method, args in favourites_client.calls if method == "add_item_with_details"
    ]
    client = wire.AnyListClient(
        access_token="token",
        refresh_token="refresh",
        user_id="user-1",
        is_premium_user=True,
        client_identifier="test-client",
    )
    with patch.object(client, "post") as post:
        client.add_item_with_details(*add_args)

    path, payload = post.call_args.args
    assert path == "data/shopping-lists/update"
    operation = wire._parse_fields(wire._first_value(wire._parse_fields(payload), 1))
    item = wire._parse_fields(wire._first_value(operation, 6))
    [raw_assignment] = wire._all_values(item, 20)
    assignment = wire._parse_fields(raw_assignment)
    assert wire._first_string(assignment, 2) == "set-2"
    assert wire._first_string(assignment, 3) == "cold"
    assert wire._first_string(item, 13) == "cold-storage"


async def test_adding_a_favourite_sends_the_store_and_both_category_assignments(
    hass: HomeAssistant, favourites_client: FavouritesClient
) -> None:
    """Send the store ID and both saved category pairs in one add operation."""
    favourites_client.response = _exact_category_response(_assignment("set-1", "cold"))
    await _get_favourites(hass, GROCERIES)
    client = wire.AnyListClient(
        access_token="token",
        refresh_token="refresh",
        user_id="user-1",
        is_premium_user=True,
        client_identifier="test-client",
    )
    metadata = wire._field_message(
        6,
        wire._field_string(1, "list-1")
        + wire._field_message(
            9, wire._field_string(1, "warehouse-id") + wire._field_string(4, "Warehouse")
        ),
    )

    def add_to_test_list(*args, **kwargs):
        """Use the real writer and make the created item available for readback."""
        item = client.add_item_with_details(*args, **kwargs)
        favourites_client.lists[0].items.append(item)
        return item

    with (
        patch.object(client, "_read_resource", return_value=metadata) as read,
        patch.object(client, "post") as post,
        patch.object(favourites_client, "add_item_with_details", side_effect=add_to_test_list),
    ):
        response = await hass.services.async_call(
            DOMAIN,
            "add_item",
            {"entity_id": GROCERIES, "name": "milk", "stores": ["Warehouse"]},
            blocking=True,
            return_response=True,
        )

    read.assert_called_once_with("lists", force_refresh=True)
    post.assert_called_once()
    path, payload = post.call_args.args
    assert path == "data/shopping-lists/update"
    [raw_operation] = wire._all_values(wire._parse_fields(payload), 1)
    operation = wire._parse_fields(raw_operation)
    item = wire._parse_list_item(wire._first_value(operation, 6))
    assert item is not None
    assert response == {GROCERIES: {"uid": item.id, "created": True}}
    assert item.store_ids == ["warehouse-id"]
    assert [
        (assignment.category_group_id, assignment.category_id)
        for assignment in item.category_assignments
    ] == [("set-2", "cold"), ("set-1", "cold")]


@pytest.mark.parametrize("legacy_category", ["removed-category", "other"])
async def test_favourite_with_an_unavailable_legacy_category_adds_uncategorized(
    hass: HomeAssistant, favourites_client: FavouritesClient, legacy_category: str
) -> None:
    """Omit removed categories and AnyList's marker for uncategorized items."""
    favourite = _favourite("milk", "Milk", wire._field_string(13, legacy_category))
    favourites_client.response = _response(("fav-groceries", "list-1", [favourite]))
    response = await _get_favourites(hass, GROCERIES)

    await hass.services.async_call(
        DOMAIN, "add_item", {"entity_id": GROCERIES, "name": "milk"}, blocking=True
    )

    [item] = response[GROCERIES]["favourites"]
    assert item["category"] is None
    adds = [call for call in favourites_client.calls if call[0].startswith("add_item")]
    assert adds == [("add_item", ("list-1", "milk"))]


async def test_get_favourites_displays_an_exact_assignment_to_other(
    hass: HomeAssistant, favourites_client: FavouritesClient
) -> None:
    """Keep an explicit selection of Other visible in the favourites action."""
    favourite = _favourite(
        "milk", "Milk", wire._field_string(13, "other"), _assignment("set-1", "other")
    )
    favourites_client.response = _response(("fav-groceries", "list-1", [favourite]))
    response = await _get_favourites(hass, GROCERIES)

    [item] = response[GROCERIES]["favourites"]
    assert item["category"] == "Other"


@pytest.mark.parametrize(
    ("legacy_category", "additional_fields", "expected_set", "expected_match"),
    [
        ("cold-storage", (), "set-2", "cold-storage"),
        ("pantry", (_assignment("set-1", "cold"),), "set-1", "dairy"),
    ],
    ids=["equivalent-category", "conflict-in-one-set"],
)
async def test_adding_duplicate_favourites_resolves_categories_by_set(
    hass: HomeAssistant,
    favourites_client: FavouritesClient,
    legacy_category: str,
    additional_fields: tuple[bytes, ...],
    expected_set: str,
    expected_match: str,
) -> None:
    """Keep equivalent assignments and limit ambiguity to the affected set."""
    favourites_client.response = _response(
        (
            "fav-groceries",
            "list-1",
            [
                _favourite("old-milk", "milk", wire._field_string(13, legacy_category)),
                _favourite("milk", "Milk", _assignment("set-2", "cold"), *additional_fields),
            ],
        )
    )
    await _get_favourites(hass, GROCERIES)

    await hass.services.async_call(
        DOMAIN, "add_item", {"entity_id": GROCERIES, "name": "milk"}, blocking=True
    )

    [(method, args)] = [
        call for call in favourites_client.calls if call[0].startswith("add_item")
    ]
    assert method == "add_item_with_details"
    assert args[4] == expected_match
    assert args[5].category_group_id == expected_set
    assert args[5].category_id == "cold"
