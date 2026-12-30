"""Local, timeout-safe AnyList client for the integration.

AnyList does not publish a public API. This module implements the small
protobuf-over-multipart subset used by this Home Assistant integration, based on
the wire format used by anylist_rs.
"""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from email.utils import parsedate_to_datetime
from functools import wraps
import json
import logging
import math
import re
import socket
import struct
import threading
import time
from typing import Any, Callable, TypeVar
import unicodedata
from urllib import error as urlerror
from urllib import request
from urllib.parse import urlsplit
import uuid

from .category import normalize_item_name
from .category_catalog import CategorySelectionError, select_category

try:
    from .const import ANYLIST_LOGIN_TIMEOUT, ANYLIST_REQUEST_TIMEOUT
except ImportError:  # pragma: no cover - allows standalone syntax tests.
    ANYLIST_LOGIN_TIMEOUT = 20
    ANYLIST_REQUEST_TIMEOUT = 15

_LOGGER = logging.getLogger(__name__)

_API_BASE_URL = "https://www.anylist.com"
_API_VERSION = "3"
_PHOTO_BASE_URL = "https://photos.anylist.com/"
_PHOTO_READY_TIMEOUT = 15
_ICALENDAR_TOKEN_RE = re.compile(r"[a-f0-9]{32}")

SORT_ORDER_MANUAL = "manual"
SORT_ORDER_ALPHABETICAL = "alphabetical"
NEW_ITEM_POSITION_BOTTOM = "bottom"
NEW_ITEM_POSITION_TOP = "top"

# ShoppingList.ListItemSortOrder and ShoppingList.NewListItemPosition enums.
_SORT_ORDER_VALUES = {SORT_ORDER_MANUAL: 0, SORT_ORDER_ALPHABETICAL: 1}
_NEW_ITEM_POSITION_VALUES = {NEW_ITEM_POSITION_BOTTOM: 0, NEW_ITEM_POSITION_TOP: 1}
# Older per-user PBListSettings.listItemSortOrder value.
_USER_SORT_ORDER_ALPHABETICAL = "ALListItemSortOrderAlphabetical"

_T = TypeVar("_T")
_CategorySelector = tuple[str | None, str | None, str | None]
_CALL_CONTEXT = threading.local()


class AnyListError(RuntimeError):
    """Base class for controlled AnyList client errors."""


class AnyListAuthError(AnyListError):
    """Raised when AnyList authentication fails."""


class AnyListTimeoutError(AnyListError):
    """Raised when an AnyList operation times out."""


class AnyListHTTPError(AnyListError):
    """Raised for non-successful HTTP responses."""

    def __init__(self, status: int, message: str, *, retry_after: float | None = None) -> None:
        """Initialize the HTTP error."""
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class AnyListNotFoundError(AnyListError):
    """Raised when a requested AnyList object is not found."""


class AnyListStoreExistsError(AnyListError):
    """Raised when a store name is taken on the target list."""


class AnyListStoreSelectionChangedError(AnyListError):
    """Raised when submitted store names no longer identify the expected stores."""


class AnyListItemNameChangedError(AnyListError):
    """Raised when an item no longer matches its pending add's name."""


class AnyListItemConfirmationError(AnyListError):
    """Raised when a guarded item does not have the expected assignments."""

    def __init__(self, reason: str) -> None:
        """Keep the action's translation key with the client error."""
        super().__init__(reason)
        self.reason = reason


class AnyListCollectionError(AnyListError):
    """A collection selection or membership update could not be confirmed."""

    def __init__(self, reason: str) -> None:
        """Keep a translation key without including private collection names."""
        super().__init__(reason)
        self.reason = reason


@dataclass(slots=True)
class ListCategory:
    """An AnyList category for a shopping list."""

    id: str
    list_id: str
    category_group_id: str
    name: str
    match_id: str
    icon: str | None = None
    sort_index: int = 0


@dataclass(slots=True)
class CategorySet:
    """A list's category set, including its default category."""

    id: str
    list_id: str
    name: str = ""
    default_category_id: str | None = None


@dataclass(slots=True)
class ItemCategoryAssignment:
    """An AnyList item-name to category assignment."""

    id: str
    category_group_id: str
    category_id: str
    list_id: str | None = None
    item_name: str | None = None
    category_name: str | None = None
    category_match_id: str | None = None


@dataclass(slots=True)
class ListItem:
    """A shopping list item with IDs for its assigned stores."""

    id: str
    list_id: str
    name: str
    details: str = ""
    is_checked: bool = False
    quantity: str | None = None
    category: str | None = None
    category_assignment: ItemCategoryAssignment | None = None
    user_id: str | None = None
    product_upc: str | None = None
    category_assignments: list[ItemCategoryAssignment] = field(default_factory=list)
    store_ids: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ListStoreFilter:
    """The name, store memberships, and visibility settings of an AnyList filter."""

    store_ids: list[str]
    includes_unassigned_items: bool = False
    shows_all_items: bool = False
    name: str | None = None


@dataclass(slots=True)
class ShoppingList:
    """A shopping list with its store names and filters indexed by AnyList ID."""

    id: str
    name: str
    items: list[ListItem] = field(default_factory=list)
    categories: list[ListCategory] = field(default_factory=list)
    category_assignments: list[ItemCategoryAssignment] = field(default_factory=list)
    sort_order: str = SORT_ORDER_MANUAL
    # False while the list itself stores no sort order and the value above
    # comes from the per-user list settings or the default.
    sort_order_is_set: bool = False
    new_item_position: str = NEW_ITEM_POSITION_BOTTOM
    category_sets: list[CategorySet] = field(default_factory=list)
    stores: dict[str, str] = field(default_factory=dict)
    store_filters: dict[str, ListStoreFilter] = field(default_factory=dict)


def inserts_new_items_at_top(shopping_list: Any) -> bool:
    """Return whether the AnyList app would add new items at the top.

    The app only honours the position on manually sorted lists.
    """
    return (
        getattr(shopping_list, "sort_order", SORT_ORDER_MANUAL) == SORT_ORDER_MANUAL
        and getattr(shopping_list, "new_item_position", NEW_ITEM_POSITION_BOTTOM)
        == NEW_ITEM_POSITION_TOP
    )


@dataclass(slots=True)
class FavouriteItem:
    """A favourite item."""

    id: str
    list_id: str
    name: str
    quantity: str | None = None
    details: str | None = None
    category: str | None = None
    category_assignments: list[ItemCategoryAssignment] = field(default_factory=list)


@dataclass(slots=True)
class FavouritesList:
    """A favourites list."""

    id: str
    name: str
    items: list[FavouriteItem] = field(default_factory=list)
    shopping_list_id: str | None = None


@dataclass(slots=True)
class Ingredient:
    """A recipe ingredient, or a heading that groups the ingredients after it.

    AnyList keeps headings in the same ordered list as ingredients and marks
    them with ``is_heading``. A heading uses only ``name`` and ``id``. ``id``
    is AnyList's identifier for the entry, or None when none is stored.
    """

    name: str
    quantity: str | None = None
    note: str | None = None
    raw_ingredient: str | None = None
    is_heading: bool = False
    id: str | None = None


@dataclass(slots=True)
class RecipeCollection:
    """An AnyList recipe collection, including empty collections."""

    id: str
    name: str
    recipe_ids: list[str] = field(default_factory=list)


def select_recipe_collection(
    collections: list[RecipeCollection],
    collection_id: str | None = None,
    collection_name: str | None = None,
) -> RecipeCollection:
    """Resolve an exact ID or a unique name, ignoring name case and spacing."""
    if (collection_id is None) == (collection_name is None):
        raise AnyListCollectionError("collection_selector_required")
    if collection_id is not None:
        matches = [value for value in collections if value.id == collection_id]
    else:
        name = " ".join(
            unicodedata.normalize("NFKC", collection_name or "").split()
        ).casefold()
        matches = [
            value
            for value in collections
            if name
            and " ".join(unicodedata.normalize("NFKC", value.name).split()).casefold()
            == name
        ]
    if not matches:
        raise AnyListCollectionError("collection_not_found")
    if len(matches) > 1:
        raise AnyListCollectionError("collection_ambiguous")
    return matches[0]


@dataclass(slots=True)
class Recipe:
    """A recipe."""

    id: str
    name: str
    ingredients: list[Ingredient] = field(default_factory=list)
    preparation_steps: list[str] = field(default_factory=list)
    note: str | None = None
    source_name: str | None = None
    source_url: str | None = None
    servings: str | None = None
    prep_time: int | None = None
    cook_time: int | None = None
    rating: int | None = None
    photo_urls: list[str] = field(default_factory=list)
    collections: list[RecipeCollection] = field(default_factory=list)


@dataclass(slots=True)
class ICalendarInfo:
    """iCalendar export information."""

    enabled: bool
    url: str | None = None
    token: str | None = None


@dataclass(slots=True)
class _OperationDeadline:
    """Carry the caller's deadline and cancellation into its executor worker."""

    expires: float
    cancelled: threading.Event = field(default_factory=threading.Event)


def _check_operation_deadline() -> None:
    """Stop expired or cancelled workers before starting another cloud request."""
    operation = getattr(_CALL_CONTEXT, "operation", None)
    if operation is not None and (
        operation.cancelled.is_set() or time.monotonic() >= operation.expires
    ):
        raise AnyListTimeoutError("AnyList operation expired before the request could start")


async def async_call_with_timeout(
    hass: Any,
    func: Callable[..., _T],
    *args: Any,
    timeout: float = ANYLIST_REQUEST_TIMEOUT,
) -> _T:
    """Cap a call and prevent its worker from starting requests after expiry."""
    operation = _OperationDeadline(time.monotonic() + timeout)

    def run() -> _T:
        """Make cancellation visible even after wait_for releases its caller."""
        previous = getattr(_CALL_CONTEXT, "operation", None)
        _CALL_CONTEXT.operation = operation
        try:
            _check_operation_deadline()
            return func(*args)
        finally:
            _CALL_CONTEXT.operation = previous

    try:
        return await asyncio.wait_for(
            hass.async_add_executor_job(run),
            timeout=timeout,
        )
    except asyncio.TimeoutError as err:
        name = getattr(func, "__name__", repr(func))
        raise AnyListTimeoutError(f"Timed out waiting for AnyList operation {name}") from err
    finally:
        operation.cancelled.set()


def _generate_id() -> str:
    """Return an AnyList-style UUID."""
    return uuid.uuid4().hex


def new_store_ids() -> tuple[str, str]:
    """Allocate the store and filter IDs before either record is written."""
    return _generate_id(), _generate_id()


def _current_timestamp() -> float:
    """Return seconds since the Unix epoch."""
    return time.time()


def _encode_varint(value: int) -> bytes:
    """Encode a protobuf varint."""
    value = int(value)
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _read_varint(data: bytes, index: int) -> tuple[int, int]:
    """Read a protobuf varint."""
    shift = 0
    value = 0
    while index < len(data):
        byte = data[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, index
        shift += 7
        if shift >= 64:
            raise AnyListError("Invalid protobuf varint")
    raise AnyListError("Unexpected end of protobuf varint")


def _field_key(number: int, wire_type: int) -> bytes:
    """Encode a protobuf field key."""
    return _encode_varint((number << 3) | wire_type)


def _field_string(number: int, value: str | None) -> bytes:
    """Encode an optional string field."""
    if value is None:
        return b""
    raw = value.encode("utf-8")
    return _field_key(number, 2) + _encode_varint(len(raw)) + raw


def _field_bytes(number: int, value: bytes | None) -> bytes:
    """Encode an optional bytes field."""
    if value is None:
        return b""
    return _field_key(number, 2) + _encode_varint(len(value)) + value


def _field_message(number: int, value: bytes | None) -> bytes:
    """Encode an optional embedded message field."""
    return _field_bytes(number, value)


def _field_bool(number: int, value: bool | None) -> bytes:
    """Encode an optional bool field."""
    if value is None:
        return b""
    return _field_key(number, 0) + _encode_varint(1 if value else 0)


def _field_int32(number: int, value: int | None) -> bytes:
    """Encode an optional int32 field."""
    if value is None:
        return b""
    return _field_key(number, 0) + _encode_varint(value)


def _field_double(number: int, value: float | None) -> bytes:
    """Encode an optional double field."""
    if value is None:
        return b""
    return _field_key(number, 1) + struct.pack("<d", value)


def _parse_fields(data: bytes) -> dict[int, list[tuple[int, Any]]]:
    """Parse protobuf fields into raw values by field number."""
    fields: dict[int, list[tuple[int, Any]]] = {}
    index = 0
    while index < len(data):
        key, index = _read_varint(data, index)
        number = key >> 3
        wire_type = key & 0x07

        if wire_type == 0:
            value, index = _read_varint(data, index)
        elif wire_type == 1:
            value = data[index : index + 8]
            index += 8
        elif wire_type == 2:
            length, index = _read_varint(data, index)
            value = data[index : index + length]
            index += length
        elif wire_type == 5:
            value = data[index : index + 4]
            index += 4
        else:
            raise AnyListError(f"Unsupported protobuf wire type {wire_type}")

        if index > len(data):
            raise AnyListError("Unexpected end of protobuf field")
        fields.setdefault(number, []).append((wire_type, value))
    return fields


def _first_value(fields: dict[int, list[tuple[int, Any]]], number: int) -> Any | None:
    """Return the first raw value for a parsed field."""
    values = fields.get(number)
    if not values:
        return None
    return values[0][1]


def _all_values(fields: dict[int, list[tuple[int, Any]]], number: int) -> list[Any]:
    """Return all raw values for a parsed field."""
    return [value for _, value in fields.get(number, [])]


def _first_string(fields: dict[int, list[tuple[int, Any]]], number: int) -> str | None:
    """Return the first string value for a parsed field."""
    value = _first_value(fields, number)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return None


def _first_bool(
    fields: dict[int, list[tuple[int, Any]]], number: int, default: bool = False
) -> bool:
    """Return the first bool value for a parsed field."""
    value = _first_value(fields, number)
    if value is None:
        return default
    return bool(value)


def _first_int(fields: dict[int, list[tuple[int, Any]]], number: int) -> int | None:
    """Return the first integer value for a parsed field."""
    value = _first_value(fields, number)
    if isinstance(value, int):
        return value
    return None


def _string_values(fields: dict[int, list[tuple[int, Any]]], number: int) -> list[str]:
    """Read the nonempty strings in a repeated protobuf field."""
    return [
        raw.decode("utf-8", errors="replace")
        for raw in _all_values(fields, number)
        if isinstance(raw, bytes) and raw
    ]


def _parse_list_item(data: bytes, fallback_list_id: str | None = None) -> ListItem | None:
    """Parse a PBListItem."""
    fields = _parse_fields(data)
    item_id = _first_string(fields, 1)
    name = _first_string(fields, 4)
    list_id = _first_string(fields, 3) or fallback_list_id

    if not item_id or not name or not list_id:
        return None

    category_assignments = [
        assignment
        for raw in _all_values(fields, 20)
        if isinstance(raw, bytes)
        and (assignment := _parse_item_category_assignment(raw)) is not None
    ]

    return ListItem(
        id=item_id,
        list_id=list_id,
        name=name,
        details=_first_string(fields, 5) or "",
        is_checked=_first_bool(fields, 6),
        quantity=_parse_item_quantity(fields),
        category=_first_string(fields, 13) or _first_string(fields, 11),
        category_assignment=category_assignments[0] if category_assignments else None,
        user_id=_first_string(fields, 12),
        product_upc=_first_string(fields, 30),
        category_assignments=category_assignments,
        store_ids=_string_values(fields, 16),
    )


def _parse_item_quantity(fields: dict[int, list[tuple[int, Any]]]) -> str | None:
    """Read the current quantity message, falling back to the legacy string."""
    quantity = _first_value(fields, 21)
    if not isinstance(quantity, bytes):
        return _first_string(fields, 18)
    quantity_fields = _parse_fields(quantity)
    raw = _first_string(quantity_fields, 3)
    if raw is not None:
        return raw
    return " ".join(
        value for number in (1, 2)
        if (value := _first_string(quantity_fields, number))
    ) or None


def _parse_list_category(
    data: bytes,
    fallback_list_id: str | None = None,
    fallback_category_group_id: str | None = None,
) -> ListCategory | None:
    """Parse a PBListCategory."""
    fields = _parse_fields(data)
    category_id = _first_string(fields, 1)
    category_group_id = _first_string(fields, 3) or fallback_category_group_id
    list_id = _first_string(fields, 4) or fallback_list_id
    name = _first_string(fields, 5)
    # PBListCategory field 6 is an icon, not a matching identifier. The web
    # client uses systemCategory (7), or a normalized custom category name.
    match_id = _first_string(fields, 7)

    if not category_id or not category_group_id or not list_id or not name:
        return None

    return ListCategory(
        id=category_id,
        list_id=list_id,
        category_group_id=category_group_id,
        name=name,
        match_id=match_id or _custom_category_match_id(name),
        icon=_first_string(fields, 6),
        sort_index=_first_int(fields, 9) or 0,
    )


def _custom_category_match_id(name: str) -> str:
    """Normalize a custom category name using the web client's matching rules."""
    name = name.lower().strip().replace("&", " and ", 1)
    characters = []
    for character in name:
        kind = unicodedata.category(character)
        if kind in {"Ll", "Lu", "Lt", "Lo", "Nd"} or character == "-":
            characters.append(character)
        elif character in "\t\n\f\r" or kind.startswith("Z"):
            characters.append(" ")
    return re.sub(r"[ -]+", "-", "".join(characters))


def _parse_item_category_assignment(
    data: bytes,
    *,
    fallback_list_id: str | None = None,
) -> ItemCategoryAssignment | None:
    """Parse a PBListItemCategoryAssignment."""
    fields = _parse_fields(data)
    assignment_id = _first_string(fields, 1)
    is_rule = 6 in fields
    category_group_id = _first_string(fields, 4 if is_rule else 2)
    category_id = _first_string(fields, 6 if is_rule else 3)

    if not assignment_id or not category_group_id or category_id is None:
        return None

    return ItemCategoryAssignment(
        id=assignment_id,
        list_id=_first_string(fields, 3) if is_rule else fallback_list_id,
        category_group_id=category_group_id,
        item_name=_first_string(fields, 5),
        category_id=category_id,
    )


def _parse_list_category_data(
    fields: dict[int, list[tuple[int, Any]]],
) -> tuple[str | None, list[ListCategory], list[ItemCategoryAssignment], list[CategorySet]]:
    """Parse category data attached to shopping lists."""
    list_id = _first_string(fields, 1)
    categories: list[ListCategory] = []
    assignments: list[ItemCategoryAssignment] = []
    category_sets: list[CategorySet] = []

    for raw_category_group_container in _all_values(fields, 7):
        if not isinstance(raw_category_group_container, bytes):
            continue
        container_fields = _parse_fields(raw_category_group_container)
        for raw_category_group in _all_values(container_fields, 1):
            if not isinstance(raw_category_group, bytes):
                continue

            category_group_fields = _parse_fields(raw_category_group)
            category_group_id = _first_string(category_group_fields, 1)
            group_list_id = _first_string(category_group_fields, 3) or list_id
            if not category_group_id or not group_list_id or group_list_id != list_id:
                continue
            category_sets.append(
                CategorySet(
                    id=category_group_id,
                    list_id=group_list_id,
                    name=_first_string(category_group_fields, 4) or "",
                    default_category_id=_first_string(category_group_fields, 8),
                )
            )
            group_categories = []
            for raw_category in _all_values(category_group_fields, 5):
                if not isinstance(raw_category, bytes):
                    continue
                category = _parse_list_category(
                    raw_category,
                    fallback_list_id=group_list_id,
                    fallback_category_group_id=category_group_id,
                )
                if (
                    category is not None
                    and category.list_id == list_id
                    and category.category_group_id == category_group_id
                ):
                    group_categories.append(category)
            categories.extend(sorted(group_categories, key=lambda value: value.sort_index))

    categories_by_id = {
        (category.category_group_id, category.id): category for category in categories
    }
    for raw_assignment in _all_values(fields, 13):
        if not isinstance(raw_assignment, bytes):
            continue
        assignment = _parse_item_category_assignment(
            raw_assignment,
            fallback_list_id=list_id,
        )
        if assignment is None:
            continue

        category = categories_by_id.get(
            (assignment.category_group_id, assignment.category_id)
        )
        if category is not None:
            assignment.category_name = category.name
            assignment.category_match_id = category.match_id
        assignments.append(assignment)

    return list_id, categories, assignments, category_sets


def _list_store_records(
    fields: dict[int, list[tuple[int, Any]]], number: int, list_id: str
) -> dict[str, dict[int, list[tuple[int, Any]]]]:
    """Index the store or filter records belonging to this shopping list."""
    records = {}
    for raw in _all_values(fields, number):
        if not isinstance(raw, bytes):
            continue
        record = _parse_fields(raw)
        identifier = _first_string(record, 1)
        if identifier and (_first_string(record, 3) or list_id) == list_id:
            records[identifier] = record
    return records


def _list_store_names(
    fields: dict[int, list[tuple[int, Any]]], list_id: str
) -> dict[str, str]:
    """Read the named stores in one shopping list's metadata."""
    return {
        store_id: name
        for store_id, record in _list_store_records(fields, 9, list_id).items()
        if (name := _first_string(record, 4))
    }


def _find_list_metadata(
    fields: dict[int, list[tuple[int, Any]]], list_id: str
) -> dict[int, list[tuple[int, Any]]]:
    """Find the list's metadata in a merged shopping list response."""
    for raw in _all_values(fields, 6):
        if isinstance(raw, bytes):
            metadata = _parse_fields(raw)
            if _first_string(metadata, 1) == list_id:
                return metadata
    return {}


def _check_list_store_selection(
    fields: dict[int, list[tuple[int, Any]]],
    list_id: str,
    store_ids: Sequence[str] | None,
    store_names: Sequence[str],
) -> None:
    """Require each submitted store name to match its selected ID in this snapshot."""
    stores = _list_store_names(_find_list_metadata(fields, list_id), list_id)
    matches = [
        [identifier for identifier, name in stores.items() if name == requested]
        for requested in dict.fromkeys(store_names)
    ]
    if matches != [[identifier] for identifier in store_ids or ()]:
        raise AnyListStoreSelectionChangedError(
            "The selected stores changed before writing the item"
        )


def _check_item_category_selection(
    fields: dict[int, list[tuple[int, Any]]],
    list_id: str,
    item: dict[int, list[tuple[int, Any]]],
    category_selector: _CategorySelector,
) -> None:
    """Resolve the submitted category and require its assignment in this snapshot."""
    _, categories, _, category_sets = _parse_list_category_data(
        _find_list_metadata(fields, list_id)
    )
    catalog = ShoppingList(list_id, "", categories=categories, category_sets=category_sets)
    name, category_id, category_set_id = category_selector
    try:
        expected = select_category(
            catalog, name=name, category_id=category_id, category_set_id=category_set_id
        )
    except CategorySelectionError as err:
        raise AnyListItemConfirmationError("item_category_unconfirmed") from err
    if not any(
        assignment.category_group_id == expected.category_group_id
        and assignment.category_id == expected.id
        for raw in _all_values(item, 20)
        if isinstance(raw, bytes)
        and (assignment := _parse_item_category_assignment(raw)) is not None
    ):
        raise AnyListItemConfirmationError("item_category_unconfirmed")


def _parse_shopping_list(data: bytes) -> ShoppingList | None:
    """Parse a PBShoppingList."""
    fields = _parse_fields(data)
    list_id = _first_string(fields, 1)
    name = _first_string(fields, 3)

    if not list_id or not name:
        return None

    items = [
        item
        for raw_item in _all_values(fields, 4)
        if isinstance(raw_item, bytes)
        for item in [_parse_list_item(raw_item, list_id)]
        if item is not None
    ]
    sort_order = _first_int(fields, 17)
    return ShoppingList(
        id=list_id,
        name=name,
        items=items,
        sort_order=(
            SORT_ORDER_ALPHABETICAL if sort_order == 1 else SORT_ORDER_MANUAL
        ),
        sort_order_is_set=sort_order is not None,
        new_item_position=(
            NEW_ITEM_POSITION_TOP
            if _first_int(fields, 18) == 1
            else NEW_ITEM_POSITION_BOTTOM
        ),
    )


def _apply_user_list_settings(
    shopping_lists: list[ShoppingList], data: bytes
) -> None:
    """Apply per-user sort orders from a PBListSettingsList.

    The AnyList apps prefer the sort order stored on the list and fall back to
    the older per-user setting only while the list has none.
    """
    lists_by_id = {shopping_list.id: shopping_list for shopping_list in shopping_lists}
    for raw_settings in _all_values(_parse_fields(data), 2):
        if not isinstance(raw_settings, bytes):
            continue
        settings = _parse_fields(raw_settings)
        shopping_list = lists_by_id.get(_first_string(settings, 3) or "")
        if shopping_list is None or shopping_list.sort_order_is_set:
            continue
        if _first_string(settings, 9) == _USER_SORT_ORDER_ALPHABETICAL:
            shopping_list.sort_order = SORT_ORDER_ALPHABETICAL


def _parse_user_data_lists(data: bytes) -> list[ShoppingList]:
    """Parse the shopping lists in a PBUserDataResponse."""
    fields = _parse_fields(data)
    raw_response = _first_value(fields, 1)
    if not isinstance(raw_response, bytes):
        return []
    shopping_lists = _parse_shopping_lists_response(raw_response)
    raw_settings = _first_value(fields, 9)
    if isinstance(raw_settings, bytes):
        _apply_user_list_settings(shopping_lists, raw_settings)
    return shopping_lists


def _parse_shopping_lists_response(data: bytes) -> list[ShoppingList]:
    """Parse a PBShoppingListsResponse."""
    fields = _parse_fields(data)
    raw_lists = _all_values(fields, 1) + _all_values(fields, 2)
    shopping_lists = [
        shopping_list
        for raw_list in raw_lists
        if isinstance(raw_list, bytes)
        for shopping_list in [_parse_shopping_list(raw_list)]
        if shopping_list is not None
    ]
    lists_by_id = {shopping_list.id: shopping_list for shopping_list in shopping_lists}

    for raw_list_data in _all_values(fields, 6):
        if not isinstance(raw_list_data, bytes):
            continue

        list_data = _parse_fields(raw_list_data)
        list_id, categories, assignments, category_sets = _parse_list_category_data(
            list_data
        )
        if list_id is None or list_id not in lists_by_id:
            continue

        shopping_list = lists_by_id[list_id]
        shopping_list.categories = categories
        shopping_list.category_assignments = assignments
        shopping_list.category_sets = category_sets
        shopping_list.stores = _list_store_names(list_data, list_id)
        shopping_list.store_filters = {
            filter_id: ListStoreFilter(
                store_ids=_string_values(record, 5),
                includes_unassigned_items=_first_bool(record, 6),
                shows_all_items=_first_bool(record, 9),
                name=_first_string(record, 4),
            )
            for filter_id, record in _list_store_records(list_data, 11, list_id).items()
        }

    return shopping_lists


def _parse_favourite_item(data: bytes, list_id: str) -> FavouriteItem | None:
    """Parse a favourite, which AnyList stores as an ordinary PBListItem."""
    item = _parse_list_item(data, list_id)
    if item is None:
        return None

    return FavouriteItem(
        id=item.id,
        list_id=list_id,
        name=item.name,
        quantity=item.quantity,
        details=item.details or None,
        category=item.category,
        category_assignments=item.category_assignments,
    )


def _parse_favourites_list(data: bytes) -> FavouritesList | None:
    """Parse a PBStarterList."""
    fields = _parse_fields(data)
    list_id = _first_string(fields, 1)
    if not list_id:
        return None

    items = [
        item
        for raw_item in _all_values(fields, 4)
        if isinstance(raw_item, bytes)
        for item in [_parse_favourite_item(raw_item, list_id)]
        if item is not None
    ]
    return FavouritesList(
        id=list_id,
        name=_first_string(fields, 3) or "",
        items=items,
        shopping_list_id=_first_string(fields, 6),
    )


def _parse_favourites_lists_response(data: bytes) -> list[FavouritesList]:
    """Parse a PBStarterListsResponseV2."""
    fields = _parse_fields(data)
    batch = _first_value(fields, 3)
    if not isinstance(batch, bytes):
        return []

    batch_fields = _parse_fields(batch)
    lists: list[FavouritesList] = []
    for raw_response in _all_values(batch_fields, 1):
        if not isinstance(raw_response, bytes):
            continue
        response_fields = _parse_fields(raw_response)
        raw_list = _first_value(response_fields, 1)
        if not isinstance(raw_list, bytes):
            continue
        favourites_list = _parse_favourites_list(raw_list)
        if favourites_list is not None:
            lists.append(favourites_list)
    return lists


def _parse_ingredient(data: bytes) -> Ingredient | None:
    """Parse a PBIngredient, which is either an ingredient or a heading.

    PBIngredient stores rawIngredient, name, quantity and note in fields 1-4,
    the identifier in field 6 and isHeading in field 7. Headings stay in the
    recipe's ingredient order. Entries without a name are skipped.
    Verified against AnyList's web client on 2026-11-01:
    https://www.anylist.com/static/webapp/js/app.min.js
    """
    fields = _parse_fields(data)
    name = _first_string(fields, 2)
    if not name:
        return None

    return Ingredient(
        name=name,
        quantity=_first_string(fields, 3),
        note=_first_string(fields, 4),
        raw_ingredient=_first_string(fields, 1),
        is_heading=_first_bool(fields, 7),
        id=_first_string(fields, 6) or None,
    )


def _parse_recipe(data: bytes) -> Recipe | None:
    """Parse a PBRecipe."""
    fields = _parse_fields(data)
    recipe_id = _first_string(fields, 1)
    name = _first_string(fields, 3)

    if not recipe_id or not name:
        return None

    ingredients = [
        ingredient
        for raw_ingredient in _all_values(fields, 8)
        if isinstance(raw_ingredient, bytes)
        for ingredient in [_parse_ingredient(raw_ingredient)]
        if ingredient is not None
    ]

    return Recipe(
        id=recipe_id,
        name=name,
        ingredients=ingredients,
        preparation_steps=[
            value.decode("utf-8", errors="replace")
            for value in _all_values(fields, 9)
            if isinstance(value, bytes)
        ],
        note=_first_string(fields, 5),
        source_name=_first_string(fields, 6),
        source_url=_first_string(fields, 7),
        servings=_first_string(fields, 20),
        prep_time=_first_int(fields, 19),
        cook_time=_first_int(fields, 18),
        rating=_first_int(fields, 15),
        photo_urls=(
            [
                f"{_PHOTO_BASE_URL}{value.decode('utf-8', errors='replace')}.jpg"
                for value in _all_values(fields, 11)
                if isinstance(value, bytes) and value
            ]
            or [
                value.decode("utf-8", errors="replace")
                for value in _all_values(fields, 13)
                if isinstance(value, bytes)
            ]
        ),
    )


def _parse_recipes_response(data: bytes) -> list[Recipe]:
    """Parse a PBRecipeDataResponse."""
    fields = _parse_fields(data)
    recipes = [
        recipe
        for raw_recipe in _all_values(fields, 3)
        if isinstance(raw_recipe, bytes)
        for recipe in [_parse_recipe(raw_recipe)]
        if recipe is not None
    ]
    memberships: dict[str, list[RecipeCollection]] = {}
    for collection in _parse_recipe_collections(fields):
        for recipe_id in dict.fromkeys(collection.recipe_ids):
            memberships.setdefault(recipe_id, []).append(collection)
    for recipe in recipes:
        recipe.collections = memberships.get(recipe.id, [])
    return recipes


def _parse_recipe_collections(
    fields: dict[int, list[tuple[int, Any]]],
) -> list[RecipeCollection]:
    """Read user collections in app order, excluding the system All Recipes view.

    PBRecipeDataResponse.recipeCollections is field 5; field 4 orders them.
    PBRecipeCollection stores identifier/name/recipeIds in fields 1/3/4.
    Verified against AnyList's web client on 2026-10-25:
    https://www.anylist.com/static/webapp/js/app.min.js
    """
    collections = {}
    for raw in _all_values(fields, 5):
        if not isinstance(raw, bytes):
            continue
        values = _parse_fields(raw)
        identifier = _first_string(values, 1)
        if identifier:
            collections[identifier] = RecipeCollection(
                id=identifier,
                name=_first_string(values, 3) or "",
                recipe_ids=[
                    value.decode("utf-8", errors="replace")
                    for value in _all_values(values, 4)
                    if isinstance(value, bytes)
                ],
            )
    ordered_ids = dict.fromkeys(
        value.decode("utf-8", errors="replace")
        for value in _all_values(fields, 4)
        if isinstance(value, bytes)
    )
    ordered_ids.update(dict.fromkeys(collections))
    return [collections[key] for key in ordered_ids if key in collections]


def _preserve_message_fields(data: bytes, replaced_fields: set[int]) -> bytes:
    """Copy known and future protobuf fields outside a targeted update."""
    payload = []
    for number, values in _parse_fields(data).items():
        if number in replaced_fields:
            continue
        for wire_type, value in values:
            if wire_type == 2:
                payload.append(_field_bytes(number, value))
            elif wire_type == 0:
                payload.append(_field_key(number, wire_type) + _encode_varint(value))
            else:
                payload.append(_field_key(number, wire_type) + value)
    return b"".join(payload)


def _pb_operation_metadata(
    operation_id: str, handler_id: str, user_id: str, operation_class: int = 0
) -> bytes:
    """Build PBOperationMetadata."""
    return b"".join(
        (
            _field_string(1, operation_id),
            _field_string(2, handler_id),
            _field_string(3, user_id),
            _field_int32(4, operation_class),
        )
    )


def _pb_list_item_category_assignment(
    category_assignment: ItemCategoryAssignment | None,
) -> bytes | None:
    """Build PBListItemCategoryAssignment."""
    if category_assignment is None:
        return None

    return b"".join(
        (
            _field_string(1, category_assignment.id),
            _field_string(2, category_assignment.category_group_id),
            _field_string(3, category_assignment.category_id),
        )
    )


def _assignment_for_category(category: ListCategory) -> ItemCategoryAssignment:
    """Use the web client's deterministic assignment identity for this set."""
    namespace = uuid.UUID("08e5c5bdcd694454a1ffd611b6d9abc0")
    return ItemCategoryAssignment(
        id=uuid.uuid5(namespace, category.category_group_id).hex,
        category_group_id=category.category_group_id,
        category_id=category.id,
        list_id=category.list_id,
        category_name=category.name,
        category_match_id=category.match_id,
    )


def _preserved_fields(
    fields: dict[int, list[tuple[int, Any]]], excluded: set[int]
) -> bytes:
    """Re-encode unchanged protobuf fields, retaining unknown future metadata."""
    parts = []
    for number, values in fields.items():
        if number in excluded:
            continue
        for wire_type, value in values:
            if wire_type == 2:
                parts.append(_field_bytes(number, value))
            elif wire_type == 0:
                parts.append(_field_key(number, wire_type) + _encode_varint(value))
            else:
                parts.append(_field_key(number, wire_type) + value)
    return b"".join(parts)


def _pb_item_quantity(quantity: str) -> bytes:
    """Keep quantity text verbatim and expose common amounts to AnyList totals.

    PBItemQuantity has amount, unit, and rawQuantity string fields. The raw text
    is authoritative for display, including quantities the app cannot parse.
    """
    fields = [_field_string(3, quantity)]
    match = re.fullmatch(
        r"(\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)(?:\s+(.+))?", quantity
    )
    if match:
        fields.extend((_field_string(1, match[1]), _field_string(2, match[2])))
    return b"".join(fields)


def _pb_list_item(
    *,
    item_id: str,
    list_id: str,
    name: str,
    user_id: str,
    checked: bool,
    quantity: str | None = None,
    details: str | None = None,
    category: str | None = None,
    category_match_id: str | None = None,
    category_assignment: ItemCategoryAssignment | None = None,
    product_upc: str | None = None,
    category_assignments: list[ItemCategoryAssignment] | None = None,
    store_ids: Sequence[str] = (),
) -> bytes:
    """Build PBListItem."""
    return b"".join(
        (
            _field_string(1, item_id),
            _field_double(2, _current_timestamp()),
            _field_string(3, list_id),
            _field_string(4, name),
            _field_string(18, quantity),
            _field_message(21, _pb_item_quantity(quantity) if quantity is not None else None),
            _field_string(5, details),
            _field_bool(6, checked),
            _field_string(11, category),
            _field_string(12, user_id),
            _field_string(13, category_match_id),
            b"".join(_field_string(16, store_id) for store_id in store_ids),
            _field_int32(17, 0),
            b"".join(
                _field_message(20, _pb_list_item_category_assignment(assignment))
                for assignment in (
                    category_assignments
                    if category_assignments is not None
                    else ([category_assignment] if category_assignment else [])
                )
            ),
            _field_string(30, product_upc),
        )
    )


def _pb_list_operation(
    *,
    handler_id: str,
    user_id: str,
    list_id: str,
    list_item_id: str | None = None,
    list_item: bytes | None = None,
    updated_value: str | None = None,
    original_value: str | None = None,
    shopping_list: bytes | None = None,
    operation_class: int = 0,
    updated_category: bytes | None = None,
    updated_store: bytes | None = None,
    updated_store_filter: bytes | None = None,
) -> bytes:
    """Build PBListOperation."""
    return b"".join(
        (
            _field_message(
                1,
                _pb_operation_metadata(
                    _generate_id(), handler_id, user_id, operation_class
                ),
            ),
            _field_string(2, list_id),
            _field_string(3, list_item_id),
            _field_string(4, updated_value),
            _field_string(5, original_value),
            _field_message(6, list_item),
            _field_message(7, shopping_list),
            _field_message(10, updated_store),
            _field_message(13, updated_store_filter),
            _field_message(17, updated_category),
        )
    )


def _pb_shopping_list_setting(list_id: str, number: int, value: int) -> bytes:
    """Build a PBShoppingList carrying one list-level setting."""
    return _field_string(1, list_id) + _field_int32(number, value)


def _pb_list_operation_list(operations: list[bytes]) -> bytes:
    """Build PBListOperationList."""
    return b"".join(_field_message(1, operation) for operation in operations)


def _pb_shopping_list_with_items(list_id: str, items: list[ListItem], user_id: str) -> bytes:
    """Build a PBShoppingList containing items for bulk deletion."""
    payload = [_field_string(1, list_id)]
    for item in items:
        payload.append(
            _field_message(
                4,
                _pb_list_item(
                    item_id=item.id,
                    list_id=item.list_id,
                    name=item.name,
                    user_id=item.user_id or user_id,
                    checked=item.is_checked,
                    quantity=item.quantity,
                    details=item.details or None,
                    category=item.category,
                    category_match_id=item.category,
                    category_assignment=item.category_assignment,
                    product_upc=item.product_upc,
                ),
            )
        )
    return b"".join(payload)


def _pb_ingredient(ingredient: Ingredient) -> bytes:
    """Build PBIngredient with its identifier, marking headings with isHeading.

    Like the AnyList apps, isHeading (field 7) is written only for headings.
    """
    return b"".join(
        (
            _field_string(1, ingredient.raw_ingredient),
            _field_string(2, ingredient.name),
            _field_string(3, ingredient.quantity),
            _field_string(4, ingredient.note),
            _field_string(6, ingredient.id),
            _field_bool(7, True if ingredient.is_heading else None),
        )
    )


def _with_unique_ingredient_ids(ingredients: list[Ingredient]) -> list[Ingredient]:
    """Return copies of the ingredients in which every ID is unique.

    The AnyList apps give each ingredient and heading an identifier and use it
    to find the entry while editing a recipe. Keep each supplied ID the first
    time it appears; give missing and repeated IDs a new one.
    """
    used_ids: set[str] = set()
    result: list[Ingredient] = []
    for ingredient in ingredients:
        identifier = ingredient.id
        if not identifier or identifier in used_ids:
            identifier = _generate_id()
        used_ids.add(identifier)
        result.append(replace(ingredient, id=identifier))
    return result


def _pb_recipe(
    *,
    recipe_id: str,
    name: str,
    ingredients: list[Ingredient],
    preparation_steps: list[str],
    photo_id: str | None = None,
) -> bytes:
    """Build PBRecipe."""
    timestamp = _current_timestamp()
    payload = [
        _field_string(1, recipe_id),
        _field_double(2, timestamp),
        _field_string(3, name),
        _field_string(11, photo_id),
    ]
    payload.extend(_field_message(8, _pb_ingredient(ingredient)) for ingredient in ingredients)
    payload.extend(_field_string(9, step) for step in preparation_steps)
    payload.extend(
        (
            _field_double(14, 1.0),
            _field_double(16, timestamp),
        )
    )
    return b"".join(payload)


def _pb_recipe_operation(
    *,
    handler_id: str,
    user_id: str,
    recipe: bytes | None = None,
    recipe_ids: list[str] | None = None,
    recipe_data_id: str | None = None,
    recipe_collection: bytes | None = None,
) -> bytes:
    """Build PBRecipeOperation."""
    payload = [
        _field_message(1, _pb_operation_metadata(_generate_id(), handler_id, user_id)),
        _field_string(2, recipe_data_id),
        _field_message(3, recipe),
        _field_message(4, recipe_collection),
        _field_bool(8, False),
    ]
    for recipe_id in recipe_ids or []:
        payload.append(_field_string(9, recipe_id))
    return b"".join(payload)


def _pb_recipe_operation_list(operations: list[bytes]) -> bytes:
    """Build PBRecipeOperationList."""
    return b"".join(_field_message(1, operation) for operation in operations)


def _encode_multipart(
    fields: dict[str, str] | None = None,
    files: dict[str, bytes] | None = None,
) -> tuple[bytes, str]:
    """Build a multipart/form-data body."""
    boundary = f"----AnyList{uuid.uuid4().hex}"
    chunks: list[bytes] = []

    for name, value in (fields or {}).items():
        chunks.extend(
            (
                f"--{boundary}\r\n".encode("ascii"),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(
                    "ascii"
                ),
                value.encode("utf-8"),
                b"\r\n",
            )
        )

    for name, value in (files or {}).items():
        chunks.extend(
            (
                f"--{boundary}\r\n".encode("ascii"),
                f'Content-Disposition: form-data; name="{name}"\r\n'.encode(
                    "ascii"
                ),
                b"Content-Type: application/octet-stream\r\n\r\n",
                value,
                b"\r\n",
            )
        )

    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _decode_error_body(body: bytes) -> str:
    """Return a compact error body for diagnostics."""
    if not body:
        return ""
    return body[:500].decode("utf-8", errors="replace")


def _parse_icalendar_info(data: bytes) -> ICalendarInfo:
    """Read PBAccountInfoResponse.icalendarId without matching household IDs."""
    fields = _parse_fields(data)
    if _first_int(fields, 1) != 0:
        raise AnyListError("AnyList calendar account information was not successful")

    raw_token = _first_value(fields, 12)
    if raw_token is None or raw_token == b"":
        return ICalendarInfo(enabled=False, url=None, token=None)
    if not isinstance(raw_token, bytes):
        raise AnyListError("AnyList returned an invalid calendar ID")
    try:
        token = raw_token.decode("ascii")
    except UnicodeDecodeError as err:
        raise AnyListError("AnyList returned an invalid calendar ID") from err
    if not _ICALENDAR_TOKEN_RE.fullmatch(token):
        raise AnyListError("AnyList returned an invalid calendar ID")
    return ICalendarInfo(
        enabled=True,
        url=f"https://icalendar.anylist.com/{token}.ics",
        token=token,
    )


def _scale_quantity(quantity: str, scale: float) -> str:
    """Scale the first numeric token in a quantity string."""
    parts = quantity.split()
    if not parts:
        return quantity

    try:
        number = float(parts[0])
    except ValueError:
        return quantity

    scaled = number * scale
    scaled_text = str(int(scaled)) if scaled.is_integer() else str(scaled)
    rest = " ".join(parts[1:])
    return f"{scaled_text} {rest}" if rest else scaled_text


def _serialized(method: Callable[..., _T]) -> Callable[..., _T]:
    """Keep a read/modify/write operation atomic across executor threads."""
    @wraps(method)
    def serialized(self, *args, **kwargs):
        """Serialize the operation and reject an active account cooldown."""
        with self._sync.gate.lock:
            self._sync.check()
            return method(self, *args, **kwargs)

    return serialized


def _retry_after(headers: Any, body: str) -> float:
    """Honor both rate-limit formats, using a conservative fallback if missing."""
    values = []
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        payload = {}
    if isinstance(payload, dict):
        value = payload.get("retry_after")
        try:
            if not isinstance(value, bool):
                seconds = float(value)
                if math.isfinite(seconds) and seconds >= 0:
                    values.append(seconds)
        except (TypeError, ValueError, OverflowError):
            pass
    header = headers.get("Retry-After") if headers is not None else None
    if header is not None:
        try:
            seconds = float(header)
        except (TypeError, ValueError, OverflowError):
            try:
                seconds = parsedate_to_datetime(header).timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                seconds = math.nan
        if math.isfinite(seconds):
            values.append(max(0, seconds))
    return max(1, max(values)) if values else 3600


class AnyListClient:
    """Timeout-safe local AnyList client."""

    def __init__(
        self,
        *,
        access_token: str,
        refresh_token: str,
        user_id: str,
        is_premium_user: bool,
        client_identifier: str,
    ) -> None:
        """Initialize the client with authenticated tokens."""
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._user_id = user_id
        self._is_premium_user = is_premium_user
        self._client_identifier = client_identifier
        self._closed = False
        # Import after client.py is initialized so the wire helpers also remain
        # usable by the protocol merger without importing Home Assistant.
        from .sync import AnyListSync

        self._sync = AnyListSync(self)

    def configure_sync(self, state: dict, on_change: Callable, gate: Any) -> None:
        """Attach account-scoped persistence and restore coherent raw snapshots."""
        self._sync.gate = gate
        self._sync.restore(state)
        self._sync.on_change = on_change

    def export_sync_state(self) -> dict:
        """Return cached data and cursors without authentication credentials."""
        return self._sync.export()

    def sync_diagnostics(self) -> dict:
        """Return aggregate request counts, cache sizes and cooldown status."""
        return self._sync.diagnostics()

    def close(self) -> None:
        """Prevent queued executor work from starting requests after unload."""
        self._closed = True

    @_serialized
    def request_refresh(self) -> None:
        """Make the next read of each loaded resource revalidate its snapshot."""
        for resource in self._sync.resources.values():
            if resource.data is not None:
                resource.dirty = True

    def _read_resource(self, name: str, *, force_refresh: bool = False) -> bytes:
        """Read one resource conditionally, keeping secondary reads cached."""
        if force_refresh:
            return self._sync.fetch(name, max_age=0)
        return self._sync.fetch(name)

    @classmethod
    def login(cls, email: str, password: str) -> "AnyListClient":
        """Create a client by logging in with email and password."""
        _LOGGER.debug("AnyList login started")
        client_identifier = _generate_id()

        try:
            response = cls._request_multipart(
                "/auth/token",
                fields={"email": email, "password": password},
                headers=cls._base_headers(client_identifier),
                timeout=ANYLIST_LOGIN_TIMEOUT,
            )
            payload = json.loads(response.decode("utf-8"))
            client = cls(
                access_token=payload["access_token"],
                refresh_token=payload["refresh_token"],
                user_id=payload["user_id"],
                is_premium_user=bool(payload.get("is_premium_user", False)),
                client_identifier=client_identifier,
            )
        except AnyListError:
            _LOGGER.debug("AnyList login failed", exc_info=True)
            raise
        except (KeyError, json.JSONDecodeError) as err:
            _LOGGER.debug("AnyList login failed due to invalid response", exc_info=True)
            raise AnyListAuthError("AnyList login returned an invalid response") from err

        _LOGGER.debug("AnyList login succeeded")
        return client

    def user_id(self) -> str:
        """Return the authenticated user ID."""
        return self._user_id

    def is_premium_user(self) -> bool:
        """Return whether the account is premium."""
        return self._is_premium_user

    def get_lists(self) -> list[ShoppingList]:
        """Revalidate shopping lists without fetching recipes or favourites."""
        lists = _parse_shopping_lists_response(
            self._read_resource("lists", force_refresh=True)
        )
        if any(not shopping_list.sort_order_is_set for shopping_list in lists):
            _apply_user_list_settings(lists, self._read_resource("settings"))
        return lists

    def get_list_by_id(self, list_id: str) -> ShoppingList:
        """Get a shopping list by ID."""
        for shopping_list in self.get_lists():
            if shopping_list.id == list_id:
                return shopping_list
        raise AnyListNotFoundError(f"AnyList shopping list '{list_id}' was not found")

    def get_list_by_name(self, name: str) -> ShoppingList:
        """Get a shopping list by exact name."""
        for shopping_list in self.get_lists():
            if shopping_list.name == name:
                return shopping_list
        raise AnyListNotFoundError(f"AnyList shopping list '{name}' was not found")

    def get_favourites_lists(self) -> list[FavouritesList]:
        """Get favourites from their own conditional, five-minute cache."""
        return _parse_favourites_lists_response(self._read_resource("favourites"))

    def get_recipes(
        self,
        collection_id: str | None = None,
        collection_name: str | None = None,
    ) -> list[Recipe]:
        """Get recipes and memberships from one snapshot, optionally by collection."""
        raw_response = self._read_resource("recipes")
        recipe_fields = _parse_fields(raw_response)
        recipes = _parse_recipes_response(raw_response)
        if collection_id is not None or collection_name is not None:
            collection = select_recipe_collection(
                _parse_recipe_collections(recipe_fields), collection_id, collection_name
            )
            recipe_ids = set(collection.recipe_ids)
            recipes = [recipe for recipe in recipes if recipe.id in recipe_ids]
        return recipes

    def get_collections(self) -> list[RecipeCollection]:
        """Get all user recipe collections, including empty ones."""
        return _parse_recipe_collections(self._get_recipe_data_fields())

    def add_recipe_to_collection(
        self,
        recipe_id: str,
        collection_id: str | None = None,
        collection_name: str | None = None,
    ) -> RecipeCollection:
        """Add a recipe to a collection and confirm the saved membership."""
        return self._change_recipe_collection_membership(
            recipe_id, collection_id, collection_name, add=True
        )

    def remove_recipe_from_collection(
        self,
        recipe_id: str,
        collection_id: str | None = None,
        collection_name: str | None = None,
    ) -> RecipeCollection:
        """Remove a collection membership while retaining the recipe."""
        return self._change_recipe_collection_membership(
            recipe_id, collection_id, collection_name, add=False
        )

    @_serialized
    def _change_recipe_collection_membership(
        self,
        recipe_id: str,
        collection_id: str | None,
        collection_name: str | None,
        *,
        add: bool,
    ) -> RecipeCollection:
        """Send the web client's membership delta, preserving collection metadata."""
        fields = self._get_recipe_data_fields(force_refresh=True)
        collection = select_recipe_collection(
            _parse_recipe_collections(fields), collection_id, collection_name
        )
        self._find_raw_recipe(fields, recipe_id)
        if (recipe_id in collection.recipe_ids) == add:
            return collection
        raw_collection = next(
            raw
            for raw in _all_values(fields, 5)
            if isinstance(raw, bytes)
            and _first_string(_parse_fields(raw), 1) == collection.id
        )
        # The operation contains only the changed IDs, not the full membership.
        payload = _preserve_message_fields(raw_collection, {4}) + _field_string(
            4, recipe_id
        )
        operation = _pb_recipe_operation(
            handler_id=(
                "add-recipes-to-collection" if add else "remove-recipes-from-collection"
            ),
            user_id=self._user_id,
            recipe_data_id=self._recipe_data_id(fields),
            recipe_collection=payload,
        )
        self.post("data/user-recipe-data/update", _pb_recipe_operation_list([operation]))
        try:
            collections = self.get_collections()
        except AnyListError as err:
            raise AnyListCollectionError("collection_update_unconfirmed") from err
        saved = next(
            (value for value in collections if value.id == collection.id), None
        )
        if saved is None or (recipe_id in saved.recipe_ids) != add:
            raise AnyListCollectionError("collection_update_unconfirmed")
        return saved

    def get_recipe_by_id(self, recipe_id: str) -> Recipe:
        """Get a recipe by ID."""
        for recipe in self.get_recipes():
            if recipe.id == recipe_id:
                return recipe
        raise AnyListNotFoundError(f"AnyList recipe '{recipe_id}' was not found")

    def get_recipe_by_name(self, name: str) -> Recipe:
        """Get a recipe by exact name."""
        for recipe in self.get_recipes():
            if recipe.name == name:
                return recipe
        raise AnyListNotFoundError(f"AnyList recipe '{name}' was not found")

    def add_item(self, list_id: str, name: str, at_top: bool = False) -> ListItem:
        """Add an item to a shopping list."""
        return self.add_item_with_details(
            list_id, name, None, None, None, None, at_top
        )

    def _build_item_add(
        self,
        list_id: str,
        name: str,
        quantity: str | None = None,
        details: str | None = None,
        category: str | None = None,
        category_assignment: ItemCategoryAssignment | None = None,
        at_top: bool = False,
        store_ids: Sequence[str] = (),
        item_id: str | None = None,
        product_upc: str | None = None,
        *,
        category_assignments: Sequence[ItemCategoryAssignment] | None = None,
    ) -> tuple[bytes, ListItem]:
        """Build one add operation and its item without sending a request."""
        assignments = (
            list(category_assignments)
            if category_assignments is not None
            else ([category_assignment] if category_assignment is not None else [])
        )
        primary_assignment = assignments[0] if assignments else None
        category_match_id = (
            primary_assignment.category_match_id if primary_assignment is not None else category
        )
        if item_id is None:
            item_id = _generate_id()
        item = _pb_list_item(
            item_id=item_id,
            list_id=list_id,
            name=name,
            user_id=self._user_id,
            checked=False,
            quantity=quantity,
            details=details,
            category=category,
            category_match_id=category_match_id,
            category_assignments=assignments,
            store_ids=store_ids,
            product_upc=product_upc,
        )
        operation = _pb_list_operation(
            handler_id="add-shopping-list-item",
            user_id=self._user_id,
            list_id=list_id,
            list_item_id=item_id,
            list_item=item,
            shopping_list=(
                _pb_shopping_list_setting(
                    list_id, 18, _NEW_ITEM_POSITION_VALUES[NEW_ITEM_POSITION_TOP]
                )
                if at_top
                else None
            ),
        )
        return operation, ListItem(
            id=item_id,
            list_id=list_id,
            name=name,
            details=details or "",
            is_checked=False,
            quantity=quantity,
            category=category_match_id,
            category_assignment=primary_assignment,
            user_id=self._user_id,
            product_upc=product_upc,
            category_assignments=assignments,
            store_ids=list(store_ids),
        )

    @_serialized
    def add_item_with_details(
        self,
        list_id: str,
        name: str,
        quantity: str | None = None,
        details: str | None = None,
        category: str | None = None,
        category_assignment: ItemCategoryAssignment | None = None,
        at_top: bool = False,
        store_ids: Sequence[str] = (),
        item_id: str | None = None,
        store_names: Sequence[str] | None = None,
        product_upc: str | None = None,
        *,
        category_assignments: Sequence[ItemCategoryAssignment] | None = None,
    ) -> ListItem:
        """Add an item with its categories, stores, and optional UPC."""
        if store_names is not None and (store_names or store_ids):
            fields = _parse_fields(self._read_resource("lists", force_refresh=True))
            _check_list_store_selection(fields, list_id, store_ids, store_names)
        operation, item = self._build_item_add(
            list_id,
            name,
            quantity,
            details,
            category,
            category_assignment,
            at_top,
            store_ids,
            item_id,
            product_upc,
            category_assignments=category_assignments,
        )
        self.post("data/shopping-lists/update", _pb_list_operation_list([operation]))
        return item

    def add_item_to_category(
        self,
        list_id: str,
        name: str,
        category: ListCategory,
        quantity: str | None = None,
        details: str | None = None,
        at_top: bool = False,
        store_ids: Sequence[str] = (),
        item_id: str | None = None,
        store_names: Sequence[str] | None = None,
        product_upc: str | None = None,
    ) -> ListItem:
        """Create an item with an exact category, optional stores, and a UPC."""
        if category.list_id != list_id:
            raise AnyListError("The selected category belongs to another list")
        return self.add_item_with_details(
            list_id,
            name,
            quantity,
            details,
            category.match_id or "other",
            _assignment_for_category(category),
            at_top,
            store_ids,
            item_id,
            store_names,
            product_upc,
        )

    @_serialized
    def create_category(
        self, list_id: str, category_set_id: str, name: str, sort_index: int
    ) -> ListCategory:
        """Append a custom category using the native v2 category operation.

        PBListOperation.updatedCategory is field 17 and ListCategoryOperation
        is operation class 3. Category matching is derived from the name; the
        shopping_cart icon is independent of that matching identifier.
        """
        if not list_id or not category_set_id or not name.strip():
            raise AnyListError("A list, category set, and category name are required")
        category = ListCategory(
            id=_generate_id(),
            list_id=list_id,
            category_group_id=category_set_id,
            name=name.strip(),
            match_id=_custom_category_match_id(name.strip()),
            icon="shopping_cart",
            sort_index=sort_index,
        )
        payload = b"".join(
            (
                _field_string(1, category.id),
                _field_string(3, category.category_group_id),
                _field_string(4, category.list_id),
                _field_string(5, category.name),
                _field_string(6, category.icon),
                _field_int32(9, category.sort_index),
            )
        )
        operation = _pb_list_operation(
            handler_id="create-category",
            user_id=self._user_id,
            list_id=list_id,
            operation_class=3,
            updated_category=payload,
        )
        self.post("data/shopping-lists/update-v2", _pb_list_operation_list([operation]))
        return category

    @_serialized
    def create_store(
        self, list_id: str, name: str, ids: tuple[str, str], observed_ids: Sequence[str] = ()
    ) -> bool:
        """Revalidate a store and filter reservation and report whether it needed a write."""
        if not list_id or not name.strip():
            raise AnyListError("A list and store name are required")

        # Revalidate under the account lock before computing either position.
        lists = _parse_fields(self._read_resource("lists", force_refresh=True))
        list_data = {}
        for raw in _all_values(lists, 6):
            if not isinstance(raw, bytes):
                continue
            record = _parse_fields(raw)
            if _first_string(record, 1) == list_id:
                list_data = record
                break

        stores = _list_store_records(list_data, 9, list_id)
        filters = _list_store_records(list_data, 11, list_id)
        store_id, filter_id = ids
        saved_store = stores.get(store_id)
        if saved_store is None and store_id in observed_ids:
            raise AnyListError("The saved AnyList store was removed. Repeat the action to use fresh IDs")
        if saved_store is not None and _first_string(saved_store, 4) != name:
            raise AnyListError("The previously created store has a different name")
        normalized_name = normalize_item_name(name)
        if any(
            identifier != store_id
            and normalize_item_name(_first_string(record, 4)) == normalized_name
            for identifier, record in stores.items()
        ):
            raise AnyListStoreExistsError("A store with that name already exists")

        if saved_store is not None and any(
            store_id in _string_values(record, 5) and not _first_bool(record, 9)
            for record in filters.values()
        ):
            return False
        if filter_id in observed_ids and filter_id not in filters:
            raise AnyListError("The saved AnyList filter was removed. Repeat the action to use a fresh ID")

        operations = []
        if saved_store is None:
            store_index = 1 + max(
                (_first_int(value, 5) or 0 for value in stores.values()), default=-1
            )
            store = (
                _field_string(1, store_id)
                + _field_string(3, list_id)
                + _field_string(4, name)
                + _field_int32(5, store_index)
            )
            operations.append(
                _pb_list_operation(
                    handler_id="new-store",
                    user_id=self._user_id,
                    list_id=list_id,
                    operation_class=1,
                    updated_store=store,
                )
            )
        if filter_id not in filters:
            filter_index = 1 + max(
                (_first_int(value, 7) or 0 for value in filters.values()), default=-1
            )
            store_filter = (
                _field_string(1, filter_id)
                + _field_string(3, list_id)
                + _field_string(4, f"{name} Items")
                + _field_string(5, store_id)
                + _field_bool(6, False)
                + _field_int32(7, filter_index)
            )
            operations.append(
                _pb_list_operation(
                    handler_id="new-store-filter",
                    user_id=self._user_id,
                    list_id=list_id,
                    operation_class=2,
                    updated_store_filter=store_filter,
                )
            )
        if operations:
            self.post("data/shopping-lists/update-v2", _pb_list_operation_list(operations))
        return bool(operations)

    @_serialized
    def update_item_details(
        self,
        list_id: str,
        item_id: str,
        quantity: str | None = None,
        details: str | None = None,
        original_details: str | None = None,
        store_ids: Sequence[str] | None = None,
        store_names: Sequence[str] | None = None,
        expected_item_name: str | None = None,
        product_upc: str | None = None,
    ) -> None:
        """Change supplied details, store membership, or UPC in one request.

        Empty strings clear text fields. An empty sequence clears stores.
        When supplied, store names must still identify the requested store IDs.
        A supplied item name guards retry writes against a concurrent rename.
        Use the web app's field-specific operations to preserve other item data.
        """
        operations = self._item_detail_operations(
            list_id, item_id, quantity, details, original_details
        )
        if any(value is not None for value in (store_ids, expected_item_name, product_upc)):
            item = _parse_fields(
                self._find_raw_list_item(
                    list_id, item_id, store_ids, store_names, expected_item_name
                )
            )
            if store_ids is not None:
                operations.extend(
                    self._item_store_operations(list_id, item_id, item, store_ids)
                )
            operations.extend(self._item_upc_operations(list_id, item_id, item, product_upc))
        if operations:
            self.post("data/shopping-lists/update", _pb_list_operation_list(operations))

    def _item_detail_operations(
        self,
        list_id: str,
        item_id: str,
        quantity: str | None,
        details: str | None,
        original_details: str | None,
    ) -> list[bytes]:
        """Build field-specific quantity and notes updates for one request."""
        operations = []
        if quantity is not None:
            item = b"".join((
                _field_string(1, item_id),
                _field_string(3, list_id),
                _field_string(18, quantity),
                _field_message(21, _pb_item_quantity(quantity)),
            ))
            operations.append(_pb_list_operation(
                handler_id="set-list-item-quantity-v2",
                user_id=self._user_id,
                list_id=list_id,
                list_item_id=item_id,
                list_item=item,
            ))
        if details is not None:
            operations.append(_pb_list_operation(
                handler_id="set-list-item-details",
                user_id=self._user_id,
                list_id=list_id,
                list_item_id=item_id,
                updated_value=details,
                original_value=original_details,
            ))
        return operations

    def _item_store_operations(
        self,
        list_id: str,
        item_id: str,
        item: dict[int, list[tuple[int, Any]]],
        store_ids: Sequence[str],
    ) -> list[bytes]:
        """Build the dedicated operations for store memberships that change."""
        current = set(_string_values(item, 16))
        requested = set(store_ids)
        changes = (
            ("remove-list-item-store-id", current - requested),
            ("add-list-item-store-id", requested - current),
        )
        return [
            _pb_list_operation(
                handler_id=handler_id,
                user_id=self._user_id,
                list_id=list_id,
                list_item_id=item_id,
                updated_value=store_id,
            )
            for handler_id, changed_ids in changes
            for store_id in sorted(changed_ids)
        ]

    def _item_upc_operations(
        self,
        list_id: str,
        item_id: str,
        item: dict[int, list[tuple[int, Any]]],
        product_upc: str | None,
    ) -> list[bytes]:
        """Build AnyList Web's dedicated UPC operation for a changed barcode."""
        original_upc = _first_string(item, 30)
        if product_upc is None or product_upc == (original_upc or ""):
            return []
        return [
            _pb_list_operation(
                handler_id="set-list-item-product-upc",
                user_id=self._user_id,
                list_id=list_id,
                list_item_id=item_id,
                updated_value=product_upc,
                original_value=original_upc,
            )
        ]

    @_serialized
    def update_item_category(
        self,
        list_id: str,
        item_id: str,
        category: ListCategory,
        quantity: str | None = None,
        details: str | None = None,
        original_details: str | None = None,
        store_ids: Sequence[str] | None = None,
        store_names: Sequence[str] | None = None,
        expected_item_name: str | None = None,
        product_upc: str | None = None,
    ) -> None:
        """Change one category assignment and any other supplied item fields.

        The web client sends a complete, freshly read ListItem to its dedicated
        update-list-item-category-assignment handler. Retain all unknown fields
        and all other sets' assignments instead of rebuilding a partial item.
        When supplied, store names must still identify the requested store IDs.
        A supplied item name guards retry writes against a concurrent rename.
        """
        if category.list_id != list_id:
            raise AnyListError("The selected category belongs to another list")
        item = _parse_fields(
            self._find_raw_list_item(
                list_id, item_id, store_ids, store_names, expected_item_name
            )
        )
        assignment = _pb_list_item_category_assignment(_assignment_for_category(category))
        assert assignment is not None
        assignments = []
        replaced = False
        for raw in _all_values(item, 20):
            if not isinstance(raw, bytes):
                continue
            fields = _parse_fields(raw)
            if _first_string(fields, 2) == category.category_group_id:
                if not replaced:
                    assignments.append(assignment + _preserved_fields(fields, {1, 2, 3}))
                    replaced = True
            else:
                assignments.append(raw)
        if not replaced:
            assignments.append(assignment)
        payload = _preserved_fields(item, {20}) + b"".join(
            _field_message(20, value) for value in assignments
        )
        operations = [
            _pb_list_operation(
                handler_id="update-list-item-category-assignment",
                user_id=self._user_id,
                list_id=list_id,
                list_item_id=item_id,
                list_item=payload,
            )
        ]
        operations.extend(
            self._item_detail_operations(
                list_id, item_id, quantity, details, original_details
            )
        )
        if store_ids is not None:
            operations.extend(
                self._item_store_operations(list_id, item_id, item, store_ids)
            )
        operations.extend(self._item_upc_operations(list_id, item_id, item, product_upc))
        self.post("data/shopping-lists/update", _pb_list_operation_list(operations))

    def _find_raw_list_item(
        self,
        list_id: str,
        item_id: str,
        store_ids: Sequence[str] | None = None,
        store_names: Sequence[str] | None = None,
        expected_item_name: str | None = None,
        category_selector: _CategorySelector | None = None,
    ) -> bytes:
        """Read the item protobuf and verify the supplied selections in that snapshot."""
        response = self._read_resource("lists", force_refresh=True)
        if response:
            fields = _parse_fields(response)
            if store_names is not None:
                _check_list_store_selection(fields, list_id, store_ids, store_names)
            for raw_list in _all_values(fields, 1) + _all_values(fields, 2):
                if not isinstance(raw_list, bytes):
                    continue
                shopping_list = _parse_fields(raw_list)
                if _first_string(shopping_list, 1) != list_id:
                    continue
                for raw_item in _all_values(shopping_list, 4):
                    if not isinstance(raw_item, bytes):
                        continue
                    item = _parse_fields(raw_item)
                    if _first_string(item, 1) != item_id:
                        continue
                    if (
                        expected_item_name is not None
                        and (_first_string(item, 4) or "").lower() != expected_item_name.lower()
                    ):
                        raise AnyListItemNameChangedError(
                            "The item was renamed before the pending update"
                        )
                    if category_selector is not None:
                        _check_item_category_selection(fields, list_id, item, category_selector)
                    return raw_item
        raise AnyListNotFoundError("The AnyList item was not found before updating it")

    @_serialized
    def update_item(
        self,
        list_id: str,
        item_id: str,
        name: str,
        quantity: str | None = None,
        details: str | None = None,
        category: str | None = None,
        category_assignment: ItemCategoryAssignment | None = None,
    ) -> None:
        """Update a list item."""
        category_match_id = (
            category_assignment.category_match_id if category_assignment else category
        )
        item = _pb_list_item(
            item_id=item_id,
            list_id=list_id,
            name=name,
            user_id=self._user_id,
            checked=False,
            quantity=quantity,
            details=details,
            category=category,
            category_match_id=category_match_id,
            category_assignment=category_assignment,
        )
        operation = _pb_list_operation(
            handler_id="update-list-item",
            user_id=self._user_id,
            list_id=list_id,
            list_item_id=item_id,
            list_item=item,
        )
        self.post("data/shopping-lists/update", _pb_list_operation_list([operation]))

    @_serialized
    def rename_item(
        self, list_id: str, item_id: str, name: str, original_name: str | None = None
    ) -> None:
        """Rename a list item, leaving its other fields untouched."""
        operation = _pb_list_operation(
            handler_id="set-list-item-name",
            user_id=self._user_id,
            list_id=list_id,
            list_item_id=item_id,
            updated_value=name,
            original_value=original_name,
        )
        self.post("data/shopping-lists/update", _pb_list_operation_list([operation]))

    @_serialized
    def move_item(
        self, list_id: str, item_id: str, previous_item_id: str | None = None
    ) -> None:
        """Move a list item directly after another one, or to the top.

        AnyList moves items by index, so the indexes are taken from a fresh
        copy of the list instead of possibly stale polled data.
        """
        item_ids = [item.id for item in self.get_list_by_id(list_id).items]
        if item_id not in item_ids:
            raise AnyListNotFoundError(f"AnyList item '{item_id}' was not found")

        from_index = item_ids.index(item_id)
        item_ids.pop(from_index)
        if previous_item_id is None:
            to_index = 0
        elif previous_item_id in item_ids:
            # The target is the index the item has once it is back in the list.
            to_index = item_ids.index(previous_item_id) + 1
        else:
            raise AnyListNotFoundError(
                f"AnyList item '{previous_item_id}' was not found"
            )
        if to_index == from_index:
            return

        operation = _pb_list_operation(
            handler_id="move-shopping-list-item-to-index",
            user_id=self._user_id,
            list_id=list_id,
            list_item_id=item_id,
            updated_value=str(to_index),
            original_value=str(from_index),
        )
        self.post("data/shopping-lists/update", _pb_list_operation_list([operation]))

    def set_list_sort_order(self, list_id: str, sort_order: str) -> None:
        """Set whether a list is sorted manually or alphabetically."""
        self._set_list_setting(
            list_id, "set-list-item-sort-order", 17, _SORT_ORDER_VALUES[sort_order]
        )

    def set_new_item_position(
        self, list_id: str, position: str, set_manual_sort_order: bool = False
    ) -> None:
        """Set whether new items are inserted at the top or bottom of a list.

        The apps also store a manual sort order on a list that has none yet;
        set_manual_sort_order does the same.
        """
        if set_manual_sort_order:
            self.set_list_sort_order(list_id, SORT_ORDER_MANUAL)
        self._set_list_setting(
            list_id,
            "set-new-list-item-position",
            18,
            _NEW_ITEM_POSITION_VALUES[position],
        )

    @_serialized
    def _set_list_setting(
        self, list_id: str, handler_id: str, number: int, value: int
    ) -> None:
        """Write one list-level setting shared by everyone using the list."""
        operation = _pb_list_operation(
            handler_id=handler_id,
            user_id=self._user_id,
            list_id=list_id,
            shopping_list=_pb_shopping_list_setting(list_id, number, value),
        )
        self.post("data/shopping-lists/update", _pb_list_operation_list([operation]))

    def cross_off_item(self, list_id: str, item_id: str) -> None:
        """Check off a list item."""
        self._set_item_checked(list_id, item_id, True)

    @_serialized
    def uncheck_item(
        self,
        list_id: str,
        item_id: str,
        expected_item_name: str | None = None,
        store_ids: Sequence[str] | None = None,
        store_names: Sequence[str] | None = None,
        category_selector: _CategorySelector | None = None,
        product_upc: str | None = None,
    ) -> None:
        """Uncheck a list item after verifying any requested retry details."""
        if any(
            value is not None
            for value in (expected_item_name, store_ids, store_names, category_selector, product_upc)
        ):
            item = _parse_fields(
                self._find_raw_list_item(
                    list_id, item_id, store_ids, store_names, expected_item_name, category_selector
                )
            )
            if store_ids is not None and set(_string_values(item, 16)) != set(store_ids):
                raise AnyListItemConfirmationError("item_stores_unconfirmed")
            if product_upc is not None and (_first_string(item, 30) or "") != product_upc:
                raise AnyListItemConfirmationError("item_upc_unconfirmed")
        self._set_item_checked(list_id, item_id, False)

    def delete_item(self, list_id: str, item_id: str) -> None:
        """Delete a list item."""
        self.bulk_delete_items(list_id, [item_id])

    @_serialized
    def bulk_delete_items(self, list_id: str, item_ids: list[str]) -> None:
        """Delete multiple list items."""
        if not item_ids:
            return

        shopping_list = self.get_list_by_id(list_id)
        item_id_set = set(item_ids)
        items = [item for item in shopping_list.items if item.id in item_id_set]
        if not items:
            raise AnyListNotFoundError("No matching AnyList items were found")

        operation = _pb_list_operation(
            handler_id="bulk-remove-list-items",
            user_id=self._user_id,
            list_id=list_id,
            shopping_list=_pb_shopping_list_with_items(list_id, items, self._user_id),
        )
        self.post("data/shopping-lists/update", _pb_list_operation_list([operation]))

    @_serialized
    def delete_all_crossed_off_items(self, list_id: str) -> None:
        """Delete all checked items from a list."""
        shopping_list = self.get_list_by_id(list_id)
        self.bulk_delete_items(
            list_id,
            [item.id for item in shopping_list.items if item.is_checked],
        )

    @_serialized
    def create_recipe(
        self,
        name: str,
        ingredients: list[Ingredient],
        preparation_steps: list[str],
        photo_id: str | None = None,
    ) -> Recipe:
        """Create a recipe, giving each ingredient and heading a unique ID.

        The returned recipe holds the ingredients exactly as saved.
        """
        recipe_id = _generate_id()
        ingredients = _with_unique_ingredient_ids(ingredients)
        recipe_payload = _pb_recipe(
            recipe_id=recipe_id,
            name=name,
            ingredients=ingredients,
            preparation_steps=preparation_steps,
            photo_id=photo_id,
        )
        operation = _pb_recipe_operation(
            handler_id="save-recipe",
            user_id=self._user_id,
            recipe=recipe_payload,
            recipe_data_id=self._recipe_data_id(self._get_recipe_data_fields(force_refresh=True)),
        )
        self.post("data/user-recipe-data/update", _pb_recipe_operation_list([operation]))
        return Recipe(
            id=recipe_id,
            name=name,
            ingredients=ingredients,
            preparation_steps=preparation_steps,
            photo_urls=[f"{_PHOTO_BASE_URL}{photo_id}.jpg"] if photo_id else [],
        )

    def upload_recipe_photo(self, image_url: str) -> str:
        """Import an image using the AnyList web app's upload-url flow."""
        try:
            parsed = urlsplit(image_url)
            valid = parsed.scheme in {"http", "https"} and bool(parsed.hostname)
        except ValueError:
            valid = False
        if not valid:
            raise AnyListError("Recipe image URL must be an HTTP or HTTPS URL")

        photo_id = _generate_id()
        # The web app uploads the URL first, then saves PBRecipe.photoIds (11).
        # PBRecipe.photoUrls (13) alone does not attach an uploaded photo.
        # Verified against https://www.anylist.com/static/webapp/js/app.min.js.
        self.post_multipart(
            "/data/photos/upload-url",
            fields={"photo_url": image_url, "photo_id": photo_id},
        )
        self._wait_for_recipe_photo(photo_id)
        return photo_id

    @staticmethod
    def _wait_for_recipe_photo(photo_id: str) -> None:
        """Wait a bounded time for AnyList to finish processing the image."""
        deadline = time.monotonic() + _PHOTO_READY_TIMEOUT
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                # Only the AnyList-hosted image is fetched here, without credentials.
                with request.urlopen(
                    f"{_PHOTO_BASE_URL}{photo_id}.jpg", timeout=min(5, remaining)
                ) as response:
                    if (
                        response.status == 200
                        and response.headers.get("Content-Type", "").startswith("image/")
                        and response.read(1)
                    ):
                        return
                    raise AnyListError("AnyList did not return a valid recipe image")
            except urlerror.HTTPError as err:
                status = err.code
                err.close()
                if status not in {403, 404}:
                    raise AnyListHTTPError(
                        status, f"Recipe image check failed with HTTP {status}"
                    ) from err
            except (urlerror.URLError, socket.timeout, TimeoutError) as err:
                raise AnyListError("Could not verify the uploaded recipe image") from err
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        raise AnyListTimeoutError(
            "Timed out waiting for AnyList to process the recipe image"
        )

    def _get_recipe_data_fields(self, *, force_refresh: bool = False) -> dict[int, list[tuple[int, Any]]]:
        """Read the recipe collection metadata needed by recipe operations."""
        return _parse_fields(self._read_resource("recipes", force_refresh=force_refresh))

    @staticmethod
    def _recipe_data_id(fields: dict[int, list[tuple[int, Any]]]) -> str:
        """Require the recipe data ID used by the AnyList web app."""
        recipe_data_id = _first_string(fields, 9)
        if not recipe_data_id:
            raise AnyListError("AnyList did not return a recipe data ID")
        return recipe_data_id

    @_serialized
    def update_recipe(
        self,
        recipe_id: str,
        name: str,
        ingredients: list[Ingredient],
        preparation_steps: list[str],
        photo_id: str | None = None,
    ) -> None:
        """Update recipe content, preserving photos unless a new one is supplied.

        ``ingredients`` replaces the whole ingredient list, headings included.
        Supplied ingredient IDs are kept; missing or repeated IDs get new ones.
        """
        fields = self._get_recipe_data_fields(force_refresh=True)
        raw_recipe = self._find_raw_recipe(fields, recipe_id)
        # The web app edits a copy of the original PBRecipe. Preserve fields
        # outside this action's scope, including photos and creation metadata.
        replaced_fields = {2, 3, 8, 9}
        if photo_id is not None:
            replaced_fields.update({11, 13})
        payload = [_preserve_message_fields(raw_recipe, replaced_fields)]
        payload.extend((_field_double(2, _current_timestamp()), _field_string(3, name)))
        payload.extend(
            _field_message(8, _pb_ingredient(item))
            for item in _with_unique_ingredient_ids(ingredients)
        )
        payload.extend(_field_string(9, step) for step in preparation_steps)
        if photo_id is not None:
            payload.append(_field_string(11, photo_id))
        operation = _pb_recipe_operation(
            handler_id="save-recipe",
            user_id=self._user_id,
            recipe=b"".join(payload),
            recipe_data_id=self._recipe_data_id(fields),
        )
        self.post("data/user-recipe-data/update", _pb_recipe_operation_list([operation]))

    @_serialized
    def delete_recipe(self, recipe_id: str) -> None:
        """Delete a recipe."""
        fields = self._get_recipe_data_fields(force_refresh=True)
        raw_recipe = self._find_raw_recipe(fields, recipe_id)
        operation = _pb_recipe_operation(
            handler_id="remove-recipe",
            user_id=self._user_id,
            recipe=raw_recipe,
            recipe_data_id=self._recipe_data_id(fields),
        )
        self.post("data/user-recipe-data/update", _pb_recipe_operation_list([operation]))

    @staticmethod
    def _find_raw_recipe(
        fields: dict[int, list[tuple[int, Any]]], recipe_id: str
    ) -> bytes:
        """Find the original recipe message without losing unmodeled fields."""
        raw_recipe = next(
            (
                raw
                for raw in _all_values(fields, 3)
                if isinstance(raw, bytes)
                and _first_string(_parse_fields(raw), 1) == recipe_id
            ),
            None,
        )
        if raw_recipe is None:
            raise AnyListNotFoundError(f"AnyList recipe '{recipe_id}' was not found")
        return raw_recipe

    @_serialized
    def add_recipe_to_list(
        self,
        recipe_id: str,
        list_id: str,
        scale_factor: float | None = None,
    ) -> None:
        """Add a recipe's ingredients to a shopping list, skipping headings."""
        recipe_fields = self._get_recipe_data_fields(force_refresh=True)
        recipe = _parse_recipe(self._find_raw_recipe(recipe_fields, recipe_id))
        if recipe is None:
            raise AnyListError("AnyList returned an invalid recipe")
        at_top = any(
            shopping_list.id == list_id and inserts_new_items_at_top(shopping_list)
            for shopping_list in self.get_lists()
        )
        # Like the apps, skip headings and add in reverse at the top to keep
        # the recipe's order.
        ingredients = [item for item in recipe.ingredients if not item.is_heading]
        if at_top:
            ingredients.reverse()
        operations = []
        for ingredient in ingredients:
            quantity = ingredient.quantity
            if quantity is not None and scale_factor is not None:
                quantity = _scale_quantity(quantity, scale_factor)

            operation, _ = self._build_item_add(
                list_id,
                ingredient.name,
                quantity,
                ingredient.note,
                at_top=at_top,
            )
            operations.append(operation)
        if operations:
            self.post("data/shopping-lists/update", _pb_list_operation_list(operations))

    def get_icalendar_info(self) -> ICalendarInfo:
        """Read the existing calendar export without changing sharing settings."""
        try:
            response = self._authenticated_get("/data/account/info")
        except AnyListHTTPError as err:
            if err.status != 401:
                raise
            self._refresh_tokens()
            response = self._authenticated_get("/data/account/info")
        return _parse_icalendar_info(response)

    def enable_icalendar(self) -> ICalendarInfo:
        """Enable iCalendar export for meal planning."""
        body = _field_bool(1, True)
        response = self.post_multipart(
            "/data/meal-planning-calendar/set-icalendar-enabled",
            "icalendar_request",
            body,
        )
        fields = _parse_fields(response)
        if _first_int(fields, 1) != 0:
            raise AnyListError("AnyList did not enable calendar export")
        account_info = _first_value(fields, 2)
        if not isinstance(account_info, bytes):
            raise AnyListError("AnyList returned no calendar account information")
        info = _parse_icalendar_info(account_info)
        if not info.enabled:
            raise AnyListError("AnyList returned no calendar ID after enabling export")
        return info

    def post(self, endpoint: str, body: bytes) -> bytes:
        """Post an AnyList operations request."""
        return self.post_multipart(f"/{endpoint}", "operations", body)

    @_serialized
    def post_multipart(
        self,
        endpoint: str,
        field_name: str | None = None,
        body: bytes | None = None,
        *,
        fields: dict[str, str] | None = None,
        files: dict[str, bytes] | None = None,
    ) -> bytes:
        """Guard multipart reads/writes, including multi-part timestamp requests."""
        self._sync.invalidate(endpoint)
        kwargs: dict[str, Any] = {"fields": fields}
        if files is not None:
            kwargs["files"] = files

        def send() -> bytes:
            """Send one attempt through the account's cooldown and counters."""
            return self._sync.request(
                lambda: self._authenticated_multipart(endpoint, field_name, body, **kwargs)
            )

        try:
            return send()
        except AnyListHTTPError as err:
            if err.status != 401:
                raise

        _LOGGER.debug("Refreshing AnyList access token after authorization failure")
        self._refresh_tokens()
        return send()

    def _set_item_checked(self, list_id: str, item_id: str, checked: bool) -> None:
        """Set a list item's checked state."""
        operation = _pb_list_operation(
            handler_id="set-list-item-checked",
            user_id=self._user_id,
            list_id=list_id,
            list_item_id=item_id,
            updated_value="y" if checked else "n",
        )
        self.post("data/shopping-lists/update", _pb_list_operation_list([operation]))

    def _authenticated_get(self, endpoint: str) -> bytes:
        """Read an authenticated endpoint with the normal request timeout."""
        headers = self._base_headers(self._client_identifier)
        headers["Authorization"] = f"Bearer {self._access_token}"
        req = request.Request(
            f"{_API_BASE_URL}{endpoint}", headers=headers, method="GET"
        )
        return self._sync.request(lambda: self._request(req, timeout=ANYLIST_REQUEST_TIMEOUT))

    def _authenticated_multipart(
        self,
        endpoint: str,
        field_name: str | None,
        body: bytes | None,
        *,
        fields: dict[str, str] | None = None,
        files: dict[str, bytes] | None = None,
    ) -> bytes:
        """Send an authenticated multipart request."""
        headers = self._base_headers(self._client_identifier)
        headers["Authorization"] = f"Bearer {self._access_token}"
        request_files = dict(files or {})
        if field_name is not None and body is not None:
            request_files[field_name] = body
        return self._request_multipart(
            endpoint,
            files=request_files or None,
            fields=fields,
            headers=headers,
            timeout=ANYLIST_REQUEST_TIMEOUT,
        )

    def _refresh_tokens(self) -> None:
        """Refresh access and refresh tokens."""
        try:
            response = self._sync.request(
                lambda: self._request_multipart(
                    "/auth/token/refresh",
                    fields={"refresh_token": self._refresh_token},
                    headers=self._base_headers(self._client_identifier),
                    timeout=ANYLIST_REQUEST_TIMEOUT,
                )
            )
            payload = json.loads(response.decode("utf-8"))
            self._access_token = payload["access_token"]
            self._refresh_token = payload["refresh_token"]
        except AnyListError:
            raise
        except (KeyError, json.JSONDecodeError) as err:
            raise AnyListAuthError(
                "AnyList token refresh returned an invalid response"
            ) from err

    @staticmethod
    def _base_headers(client_identifier: str) -> dict[str, str]:
        """Return AnyList API headers."""
        return {
            "X-AnyLeaf-API-Version": _API_VERSION,
            "X-AnyLeaf-Client-Identifier": client_identifier,
            "User-Agent": "ha-anylist",
        }

    @staticmethod
    def _request_multipart(
        endpoint: str,
        *,
        headers: dict[str, str],
        fields: dict[str, str] | None = None,
        files: dict[str, bytes] | None = None,
        timeout: float,
    ) -> bytes:
        """Send a multipart request with a hard socket timeout."""
        body, content_type = _encode_multipart(fields=fields, files=files)
        request_headers = dict(headers)
        request_headers["Content-Type"] = content_type
        request_headers["Content-Length"] = str(len(body))

        req = request.Request(
            f"{_API_BASE_URL}{endpoint}",
            data=body,
            headers=request_headers,
            method="POST",
        )
        return AnyListClient._request(req, timeout=timeout)

    @staticmethod
    def _request(req: request.Request, *, timeout: float) -> bytes:
        """Send a request with shared HTTP error handling and a socket timeout."""
        _check_operation_deadline()
        try:
            with request.urlopen(req, timeout=timeout) as response:
                status = response.status
                response_body = response.read()
        except urlerror.HTTPError as err:
            body_text = _decode_error_body(err.read())
            raise AnyListHTTPError(
                err.code,
                f"AnyList request failed with HTTP {err.code}: {body_text}",
                retry_after=_retry_after(err.headers, body_text) if err.code == 429 else None,
            ) from err
        except urlerror.URLError as err:
            if isinstance(err.reason, (socket.timeout, TimeoutError)):
                raise AnyListTimeoutError("Timed out connecting to AnyList") from err
            raise AnyListError(f"Failed to connect to AnyList: {err.reason}") from err
        except (socket.timeout, TimeoutError) as err:
            raise AnyListTimeoutError("Timed out waiting for AnyList") from err

        if status < 200 or status >= 300:
            raise AnyListHTTPError(status, f"AnyList request failed with HTTP {status}")

        return response_body
