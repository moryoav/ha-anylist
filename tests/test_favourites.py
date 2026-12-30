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
                categories=[
                    wire.ListCategory("cold", "list-1", "set-1", "Dairy", "dairy"),
                    wire.ListCategory("other", "list-1", "set-1", "Other", "other"),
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
