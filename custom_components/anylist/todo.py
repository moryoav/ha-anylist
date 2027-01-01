"""Todo platform for AnyList integration."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from functools import partial
import hashlib
import json
import logging
from typing import Any

from homeassistant.components.todo import (
    TodoItem,
    TodoItemStatus,
    TodoListEntity,
    TodoListEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .category import (
    favourite_category_name,
    normalize_item_name,
    resolve_category_for_item,
)
from .category_catalog import (
    CategorySelectionError,
    category_sets,
    item_category_in_set,
    list_categories,
    select_category,
    serialize_categories,
)
from .client import (
    AnyListItemConfirmationError,
    AnyListItemNameChangedError,
    AnyListStoreExistsError,
    AnyListStoreSelectionChangedError,
    AnyListTimeoutError,
    ListCategory,
    ListItem,
    ListStoreFilter,
    ShoppingList,
    SORT_ORDER_ALPHABETICAL,
    SORT_ORDER_MANUAL,
    _generate_id,
    async_call_with_timeout,
    inserts_new_items_at_top,
    new_store_ids,
)
from .const import ANYLIST_REQUEST_TIMEOUT, CONF_DASHBOARD_CATEGORY_SETS, DOMAIN
from .entity import AnyListListEntity, find_shopping_list, selected_list_ids
from .sync_storage import PendingCreation

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the AnyList todo platform."""
    runtime_data = config_entry.runtime_data
    coordinator = runtime_data.coordinator
    client = runtime_data.client

    # Track which list IDs we've created entities for
    known_list_ids: set[str] = set()

    # Get selected lists from config (empty list means all lists)
    selected_lists = selected_list_ids(config_entry)

    @callback
    def _async_add_new_lists() -> None:
        """Add entities for any new lists."""
        new_entities = []
        for shopping_list in coordinator.data.get("lists", []):
            # Skip if not in selected lists (unless no selection means all)
            if selected_lists and shopping_list.id not in selected_lists:
                continue
            if shopping_list.id not in known_list_ids:
                known_list_ids.add(shopping_list.id)
                new_entities.append(
                    AnyListTodoEntity(
                        coordinator=coordinator,
                        client=client,
                        shopping_list=shopping_list,
                        config_entry=config_entry,
                    )
                )
        if new_entities:
            async_add_entities(new_entities)

    # Add initial entities
    _async_add_new_lists()

    # Listen for coordinator updates to add new lists
    config_entry.async_on_unload(
        coordinator.async_add_listener(_async_add_new_lists)
    )


def _ordered_items(shopping_list: Any) -> list[Any]:
    """Return a list's items in the order the AnyList app shows them."""
    items = list(shopping_list.items)
    if (
        getattr(shopping_list, "sort_order", SORT_ORDER_MANUAL)
        == SORT_ORDER_ALPHABETICAL
    ):
        items.sort(key=lambda item: str(getattr(item, "name", "") or "").casefold())
    return items


class AnyListTodoEntity(AnyListListEntity, TodoListEntity):
    """An AnyList shopping list as a Home Assistant todo entity."""

    _unrecorded_attributes = frozenset(
        {"available_categories", "available_stores", "available_filters"}
    )

    # The list is the main feature of its device and takes the device name.
    _attr_name = None

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        client,
        shopping_list,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize the todo entity."""
        super().__init__(coordinator, client, shopping_list, config_entry)
        self._attr_unique_id = f"anylist_{shopping_list.id}"
        self._item_action_lock = asyncio.Lock()

    @property
    def supported_features(self) -> TodoListEntityFeature:
        """Return the supported features; items only move on manually sorted lists."""
        features = (
            TodoListEntityFeature.CREATE_TODO_ITEM
            | TodoListEntityFeature.UPDATE_TODO_ITEM
            | TodoListEntityFeature.DELETE_TODO_ITEM
        )
        shopping_list = find_shopping_list(self.coordinator, self._list_id)
        if getattr(shopping_list, "sort_order", SORT_ORDER_MANUAL) == SORT_ORDER_MANUAL:
            features |= TodoListEntityFeature.MOVE_TODO_ITEM
        return features

    @property
    def todo_items(self) -> list[TodoItem]:
        """Return the todo items for this list."""
        items = []

        # Find our list in the coordinator data
        for shopping_list in self.coordinator.data.get("lists", []):
            if shopping_list.id == self._list_id:
                for item in _ordered_items(shopping_list):
                    # Build description from quantity and details
                    description_parts = []
                    if item.quantity:
                        description_parts.append(f"Qty: {item.quantity}")
                    if item.details:
                        description_parts.append(item.details)
                    description = " | ".join(description_parts) if description_parts else None

                    items.append(
                        TodoItem(
                            uid=item.id,
                            summary=item.name,
                            description=description,
                            status=(
                                TodoItemStatus.COMPLETED
                                if item.is_checked
                                else TodoItemStatus.NEEDS_ACTION
                            ),
                        )
                    )
                break

        return items

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return dynamic attributes for the todo entity."""
        entries: list[str] = []
        items_by_category: list[dict[str, Any]] = []
        shopping_list = self.shopping_list
        stores = getattr(shopping_list, "stores", {})

        if shopping_list is not None:
            groups: dict[str, list[dict[str, Any]]] = {}
            category_set_id = self._config_entry.options.get(
                CONF_DASHBOARD_CATEGORY_SETS, {}
            ).get(self._list_id)
            selected_set = None
            if category_set_id is not None:
                selected_set = next(
                    (
                        category_set
                        for category_set in category_sets(shopping_list)
                        if category_set["id"] == category_set_id
                    ),
                    None,
                )
            categories = (
                list_categories(shopping_list, selected_set["id"])
                if selected_set is not None
                else getattr(shopping_list, "categories", [])
            )
            group_order = self._category_order(categories)

            for item in _ordered_items(shopping_list):
                display_name = str(
                    getattr(item, "name", None) or getattr(item, "summary", "")
                ).strip()
                if not display_name:
                    continue

                completed = bool(
                    getattr(item, "completed", False)
                    or getattr(item, "is_checked", False)
                )
                status = "completed" if completed else "needs_action"
                entries.append(f"{display_name.lower()}|{status}")

                if selected_set is None:
                    category_name = self._native_category_name(shopping_list, item)
                else:
                    category = item_category_in_set(
                        item,
                        shopping_list.id,
                        selected_set["id"],
                        categories,
                        default_category_id=selected_set["default_category_id"],
                    )
                    category_name = (
                        category.name.strip() if category is not None else None
                    )
                if not category_name:
                    category_name = "Uncategorized"

                if category_name not in groups:
                    groups[category_name] = []
                    if category_name not in group_order:
                        group_order.append(category_name)

                item_state: dict[str, Any] = {
                    "uid": str(
                        getattr(item, "id", None)
                        or getattr(item, "uid", None)
                        or display_name
                    ),
                    "name": display_name,
                    "status": status,
                }
                store_names = {
                    stores[store_id]
                    for store_id in getattr(item, "store_ids", ())
                    if store_id in stores
                }
                if store_names:
                    item_state["stores"] = sorted(store_names)
                if product_upc := getattr(item, "product_upc", None):
                    item_state["product_upc"] = product_upc
                groups[category_name].append(item_state)

            if "Uncategorized" in group_order:
                group_order = [
                    name for name in group_order if name != "Uncategorized"
                ] + ["Uncategorized"]

            items_by_category = [
                {
                    "name": category_name,
                    "items": groups[category_name],
                }
                for category_name in group_order
                if groups.get(category_name)
            ]

        items_signature_raw = ",".join(sorted(entries))
        items_by_category_raw = json.dumps(
            items_by_category,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

        return {
            "available_categories": (
                serialize_categories(shopping_list, include_counts=True)["categories"]
                if shopping_list is not None else []
            ),
            "available_stores": sorted(stores.values()),
            "available_filters": [
                {
                    "id": filter_id,
                    "name": store_filter.name,
                    "stores": sorted({
                        stores[store_id]
                        for store_id in store_filter.store_ids
                        if store_id in stores
                    }),
                    "includes_unassigned_items": store_filter.includes_unassigned_items,
                    "shows_all_items": store_filter.shows_all_items,
                }
                for filter_id, store_filter in sorted(
                    getattr(shopping_list, "store_filters", {}).items(),
                    key=lambda pair: (pair[1].name or "", pair[0]),
                )
            ],
            "items_signature": hashlib.sha256(
                items_signature_raw.encode("utf-8")
            ).hexdigest(),
            "items_signature_raw": items_signature_raw,
            "items_by_category": items_by_category,
            "items_by_category_signature": hashlib.sha256(
                items_by_category_raw.encode("utf-8")
            ).hexdigest(),
        }

    def _category_order(self, categories: list[Any]) -> list[str]:
        """Return category names in configured order."""
        order: list[str] = []
        for category in categories:
            name = str(getattr(category, "name", "") or "").strip()
            if name and name not in order:
                order.append(name)
        return order

    def _native_category_name(self, shopping_list: Any, item: Any) -> str | None:
        """Return the category name AnyList exposes for an item."""
        category_assignment = getattr(item, "category_assignment", None)
        category_name = str(
            getattr(category_assignment, "category_name", "") or ""
        ).strip()
        if category_name:
            return category_name

        # Inline assignments carry IDs without a resolved category name.
        category_id = str(
            getattr(category_assignment, "category_id", "") or ""
        ).strip()
        category_group_id = getattr(category_assignment, "category_group_id", None)
        assignment_list_id = getattr(category_assignment, "list_id", None)
        if category_id and (
            not assignment_list_id or assignment_list_id == shopping_list.id
        ):
            for category in getattr(shopping_list, "categories", []):
                if str(getattr(category, "id", "") or "").strip() != category_id:
                    continue
                if category_group_id and (
                    getattr(category, "category_group_id", None) != category_group_id
                ):
                    continue
                name = str(getattr(category, "name", "") or "").strip()
                if name:
                    return name

        category_value = str(getattr(item, "category", "") or "").strip()
        if not category_value:
            return None

        for category in getattr(shopping_list, "categories", []):
            for attr in ("id", "match_id", "name"):
                value = str(getattr(category, attr, "") or "").strip()
                if value and value == category_value:
                    name = str(getattr(category, "name", "") or "").strip()
                    return name or None

        return None

    async def async_create_todo_item(self, item: TodoItem) -> None:
        """Add a new item to the list.

        Following AnyList best practices, we first check if there's an existing
        checked-off item with the same name and reuse it by unchecking instead
        of creating a duplicate.
        """
        await self._async_create_item(item)

    async def async_add_item(
        self,
        name: str,
        quantity: str | None = None,
        notes: str | None = None,
        category: str | None = None,
        category_id: str | None = None,
        category_set_id: str | None = None,
        stores: list[str] | None = None,
        product_upc: str | None = None,
        *,
        confirm_active: bool = False,
    ) -> dict[str, str | bool]:
        """Add an item and return its UID and whether it was newly created.

        Omitted fields retain their values when a checked item is reused;
        supplied empty strings clear them. The description stays read only.
        A supplied category overrides known categorization, including on a
        reused checked item. Invalid or ambiguous categories reject the action.
        Supplied stores or a UPC replace those values on a reused item.
        Require an active UID in readback when a response is requested. A
        resumed add reports the original creation or checked-item reuse.
        """
        if not name.strip():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="empty_item_name"
            )
        async with self._item_action_lock:
            await self._async_refresh_list()
            store_ids = self._resolve_store_ids(stores)
            creation_key = None
            creation_aliases: tuple[str, ...] = ()
            item_id = None
            keep_retry_uid = confirm_active or product_upc is not None
            if store_ids is not None or keep_retry_uid:
                # A store can be renamed or recreated while a retry is pending.
                item_fields: tuple[str | None, ...] = (
                    name, quantity, notes, category, category_id, category_set_id,
                )
                if product_upc is not None:
                    # Keep the original keys for store-aware adds without a UPC.
                    item_fields += (product_upc,)
                name_key = self._creation_key(
                    "item", *item_fields, None if stores is None else sorted(set(stores))
                )
                store_id_key = self._creation_key(
                    "item_store_ids", *item_fields, None if store_ids is None else sorted(store_ids)
                )
                creation_key = name_key
                creation_aliases = (name_key, store_id_key)
                sync_store = self._config_entry.runtime_data.sync_store
                match = await sync_store.async_match_pending_creation(creation_aliases)
                self._check_store_selection(stores, store_ids)
                if match is not None:
                    creation_key, pending = match
                    values = pending["values"]
                    item_id = values[0]
                    saved = next(
                        (item for item in self.shopping_list.items if item.id == item_id),
                        None,
                    )
                    if saved is not None:
                        await sync_store.async_set_pending_creation(
                            creation_key,
                            values,
                            aliases=creation_aliases,
                            observed_ids=(item_id,),
                        )
                        # Native to-do actions can delete the item during the save.
                        saved = await self._async_get_retry_item(item_id, name, creation_key)
                        self._check_store_selection(stores, store_ids)
                        selected = self._resolve_item_category(category, category_id, category_set_id)
                        category_change = (
                            selected
                            if selected is not None and not self._item_has_category(saved, selected)
                            else None
                        )
                        reusing = values[1:] == ["uncheck"]
                        quantity_change = (
                            quantity if reusing and quantity != (saved.quantity or "") else None
                        )
                        notes_change = (
                            notes if reusing and notes != (saved.details or "") else None
                        )
                        upc_change = (
                            product_upc
                            if product_upc is not None and product_upc != (saved.product_upc or "")
                            else None
                        )
                        stores_changed = store_ids is not None and set(saved.store_ids) != set(store_ids)
                        if stores_changed or any(
                            change is not None
                            for change in (category_change, quantity_change, notes_change, upc_change)
                        ):
                            await self._async_update_item_fields(
                                saved, quantity_change, notes_change, category_change, store_ids, stores,
                                product_upc=upc_change,
                                expected_item_name=name, rename_retry_key=creation_key,
                            )
                            await self._async_refresh_after_mutation(item_id, store_ids, stores, product_upc)
                            saved = await self._async_get_retry_item(item_id, name, creation_key)
                            selected = self._confirm_item_category(
                                item_id, category, category_id, category_set_id
                            )
                        if saved.is_checked:
                            await self._async_uncheck_reused_item(
                                item_id, store_ids, stores, name=name,
                                creation_key=creation_key,
                                category_selector=(category, category_id, category_set_id)
                                if selected is not None else None,
                                product_upc=product_upc,
                            )
                            self._confirm_item_category(item_id, category, category_id, category_set_id)
                        await sync_store.async_finish_pending_creation(creation_key)
                        return {"uid": item_id, "created": not reusing}
                    if item_id in pending["observed_ids"] or values[1:] == ["uncheck"]:
                        await sync_store.async_set_pending_creation(creation_key, None)
                        self._check_store_selection(stores, store_ids)
                        creation_key = name_key
                        item_id = None

            # Keep the reserved UID for response and UPC retries even if a
            # different same-named item has since been checked off.
            if item_id is None or not keep_retry_uid:
                matches = [
                    item for item in self.shopping_list.items
                    if item.is_checked and item.name.lower() == name.lower()
                ]
                if len(matches) > 1:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="ambiguous_todo_item",
                    )
                if matches:
                    item_id = None
            return await self._async_create_item(
                TodoItem(summary=name, description=notes),
                quantity,
                category=category,
                category_id=category_id,
                category_set_id=category_set_id,
                store_ids=store_ids,
                store_names=stores,
                creation_key=creation_key,
                creation_aliases=creation_aliases,
                item_id=item_id,
                product_upc=product_upc,
                confirm_active=confirm_active,
            )

    async def _async_get_retry_item(
        self, item_id: str, requested_name: str, creation_key: str
    ) -> ListItem:
        """Return the current retry target or reject a missing or renamed item."""
        shopping_list = self.shopping_list
        saved = next((item for item in getattr(shopping_list, "items", ()) if item.id == item_id), None)
        sync_store = self._config_entry.runtime_data.sync_store
        if saved is None:
            if shopping_list is not None:
                await sync_store.async_set_pending_creation(creation_key, None)
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="todo_item_not_found"
            )
        if saved.name.lower() != requested_name.lower():
            await sync_store.async_set_pending_creation(creation_key, None)
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="item_retry_name_changed"
            )
        return saved

    def _creation_key(self, *parts: Any) -> str:
        """Identify the request within its list without storing item details."""
        return hashlib.sha256(
            json.dumps([self._list_id, *parts], ensure_ascii=False).encode("utf-8")
        ).hexdigest()

    async def async_get_categories(
        self, category_set_id: str | None = None, include_counts: bool = False
    ) -> dict[str, Any]:
        """Return a fresh category catalog, optionally counting items per set."""
        async with self._item_action_lock:
            await self._async_refresh_list()
            try:
                return serialize_categories(
                    self.shopping_list,
                    category_set_id=category_set_id,
                    include_counts=include_counts,
                )
            except CategorySelectionError as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key=err.reason
                ) from err

    async def async_get_favourites(self) -> dict[str, Any]:
        """Return the favourites AnyList keeps for this shopping list.

        Favourites keep their own five-minute cache, so this refresh reads
        them again only when that cache is due.
        """
        await self._async_refresh_list()
        shopping_list = self.shopping_list
        return {
            "list_id": self._list_id,
            "favourites": [
                {
                    "id": item.id,
                    "name": item.name,
                    "quantity": item.quantity,
                    "notes": item.details,
                    "category": favourite_category_name(shopping_list, item),
                }
                for favourites_list in self.coordinator.data.get("favourites", [])
                if favourites_list.shopping_list_id == self._list_id
                for item in favourites_list.items
            ],
        }

    async def async_create_category(
        self, name: str, category_set_id: str | None = None
    ) -> dict[str, Any]:
        """Create a custom category in one exact set and read it back.

        A list with one set needs no set selector. Multiple sets require an
        explicit ID. Reject duplicate normalized names within the chosen set
        before writing, then verify the new ID in an authoritative refresh.
        """
        if not name.strip():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="empty_category_name"
            )
        async with self._item_action_lock:
            await self._async_refresh_list()
            sets = category_sets(self.shopping_list)
            if category_set_id is None:
                if len(sets) != 1:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="category_set_required",
                    )
                category_set_id = sets[0]["id"]
            try:
                categories = list_categories(self.shopping_list, category_set_id)
            except CategorySelectionError as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key=err.reason
                ) from err
            if any(
                normalize_item_name(value.name) == normalize_item_name(name)
                for value in categories
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="category_already_exists"
                )
            index = max((value.sort_index for value in categories), default=-1) + 1
            created = await self._async_call_client(
                "create category",
                self._client.create_category,
                self._list_id,
                category_set_id,
                name.strip(),
                index,
            )
            await self._async_refresh_list()
            records = serialize_categories(
                self.shopping_list, category_set_id=category_set_id
            )["categories"]
            match = next(
                (value for value in records if value["id"] == created.id), None
            )
            if match is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="category_creation_unconfirmed",
                )
            return match

    async def async_create_store(self, name: str) -> dict[str, str]:
        """Create and verify a store and filter, preserving filter edits on retry."""
        name = name.strip()
        if not name:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="empty_store_name"
            )
        normalized = normalize_item_name(name)
        creation_key = self._creation_key("store", normalized)
        async with self._item_action_lock:
            sync_store = self._config_entry.runtime_data.sync_store
            pending = await sync_store.async_get_pending_creation(creation_key)
            await self._async_refresh_list()
            shopping_list = self.shopping_list
            stores = shopping_list.stores
            filters = shopping_list.store_filters
            observed_ids = pending["observed_ids"] if pending else []
            saved_name, store_id, filter_id = (
                pending["values"] if pending else [name, *new_store_ids()]
            )
            if stores.get(store_id, saved_name) != saved_name or (
                store_id in observed_ids and store_id not in stores
            ):
                saved_name = name
                store_id, filter_id = new_store_ids()
            elif filter_id in observed_ids and filter_id not in filters:
                filter_id = _generate_id()
            if any(
                identifier != store_id and normalize_item_name(existing) == normalized
                for identifier, existing in stores.items()
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="store_already_exists"
                )
            if stores.get(store_id) == saved_name:
                if await self._async_has_confirmed_store_filter(
                    shopping_list, store_id, pending, creation_key
                ):
                    await sync_store.async_finish_pending_creation(
                        creation_key,
                        observed_ids=(store_id, filter_id) if filter_id in filters else (store_id,),
                    )
                    return {"id": store_id, "name": saved_name}
                if filter_id in filters:
                    # Preserve the existing filter settings on the duplicate store.
                    with suppress(HomeAssistantError):
                        await sync_store.async_finish_pending_creation(creation_key)
                    raise ServiceValidationError(
                        translation_domain=DOMAIN, translation_key="store_already_exists"
                    )
            # The server might save a record before the request times out.
            values = [saved_name, store_id, filter_id]
            observed_now = tuple(
                identifier
                for identifier, records in ((store_id, stores), (filter_id, filters))
                if identifier in records
            )
            await sync_store.async_set_pending_creation(
                creation_key, values, observed_ids=observed_now,
            )
            try:
                wrote = await self._async_call_client(
                    "create store",
                    self._client.create_store,
                    self._list_id,
                    saved_name,
                    (store_id, filter_id),
                    observed_now,
                )
            except HomeAssistantError as err:
                if isinstance(err.__cause__, AnyListTimeoutError):
                    with suppress(HomeAssistantError):
                        await self._async_refresh_list()
                        await self._async_record_store_readback(creation_key, values, self.shopping_list)
                raise
            await self._async_refresh_list()
            shopping_list = self.shopping_list
            store_saved = shopping_list.stores.get(store_id) == saved_name
            saved_filter = shopping_list.store_filters.get(filter_id)
            filter_saved = self._is_store_only_filter(saved_filter, store_id)
            if not wrote and store_saved:
                filter_saved = await self._async_has_confirmed_store_filter(
                    shopping_list, store_id, pending, creation_key
                )
            if not (store_saved and filter_saved):
                await self._async_record_store_readback(creation_key, values, shopping_list)
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="store_creation_unconfirmed",
                )
            await sync_store.async_finish_pending_creation(
                creation_key,
                observed_ids=(store_id, filter_id) if saved_filter is not None else (store_id,),
            )
            return {"id": store_id, "name": saved_name}

    async def _async_record_store_readback(
        self, creation_key: str, values: list[str], shopping_list: ShoppingList
    ) -> None:
        """Save visible IDs and the filter shape observed before confirmation."""
        _, store_id, filter_id = values
        saved_filter = shopping_list.store_filters.get(filter_id)
        sync_store = self._config_entry.runtime_data.sync_store
        await sync_store.async_set_pending_creation(
            creation_key,
            values,
            observed_ids=tuple(
                identifier for identifier, records in (
                    (store_id, shopping_list.stores), (filter_id, shopping_list.store_filters)
                )
                if identifier in records
            ),
            unconfirmed_filter_key=(
                self._store_filter_key(saved_filter) if saved_filter is not None else None
            ),
        )

    async def _async_has_confirmed_store_filter(
        self, shopping_list: ShoppingList, store_id: str, pending: PendingCreation | None,
        creation_key: str,
    ) -> bool:
        """Accept the requested filter, a replacement, or a verified edit."""
        matching = [
            (identifier, store_filter)
            for identifier, store_filter in shopping_list.store_filters.items()
            if store_id in store_filter.store_ids and not store_filter.shows_all_items
        ]
        if not matching or pending is None:
            return bool(matching)
        key = pending.get("unconfirmed_filter_key")
        if any(
            identifier != pending["values"][2]
            or self._is_store_only_filter(store_filter, store_id)
            or (key is not None and self._store_filter_key(store_filter) != key)
            for identifier, store_filter in matching
        ):
            return True
        if key is None:
            await self._async_record_store_readback(creation_key, pending["values"], shopping_list)
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="store_creation_unconfirmed"
        )

    @staticmethod
    def _is_store_only_filter(store_filter: ListStoreFilter | None, store_id: str) -> bool:
        """Check the generated filter's visibility without using its display name."""
        return (
            store_filter is not None
            and store_filter.store_ids == [store_id]
            and not store_filter.includes_unassigned_items
            and not store_filter.shows_all_items
        )

    def _store_filter_key(self, store_filter: ListStoreFilter) -> str:
        """Identify a filter's membership settings to distinguish later edits."""
        return self._creation_key(
            "store_filter", sorted(store_filter.store_ids),
            store_filter.includes_unassigned_items, store_filter.shows_all_items,
        )

    async def async_update_item(
        self,
        item: str,
        quantity: str | None = None,
        notes: str | None = None,
        category: str | None = None,
        category_id: str | None = None,
        category_set_id: str | None = None,
        stores: list[str] | None = None,
        product_upc: str | None = None,
    ) -> None:
        """Update one item by UID or exact name without changing other fields.

        At least one field must be supplied. Omitted fields are preserved and
        empty strings clear quantity, notes, or the UPC. An empty list clears stores.
        Duplicate item names require a UID.
        A supplied category is an explicit move within its set. Validate it
        before changing any field, and preserve assignments in all other sets.
        """
        if all(
            value is None for value in (quantity, notes, category, category_id, stores, product_upc)
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="item_fields_required"
            )
        async with self._item_action_lock:
            await self._async_refresh_list()
            items = self.shopping_list.items
            matches = [candidate for candidate in items if candidate.id == item]
            if not matches:
                matches = [candidate for candidate in items if candidate.name == item]
            if not matches:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="todo_item_not_found"
                )
            if len(matches) > 1:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="ambiguous_todo_item"
                )
            current = matches[0]
            store_ids = self._resolve_store_ids(stores)
            selected = self._resolve_item_category(category, category_id, category_set_id)
            await self._async_update_item_fields(
                current, quantity, notes, selected, store_ids, stores, product_upc=product_upc,
            )
            await self._async_refresh_after_mutation(current.id, store_ids, stores, product_upc)

    def _resolve_item_category(
        self, name: str | None, category_id: str | None, category_set_id: str | None
    ) -> ListCategory | None:
        """Resolve an explicit category against the current shopping list."""
        if name is None and category_id is None and category_set_id is None:
            return None
        try:
            return select_category(
                self.shopping_list,
                name=name,
                category_id=category_id,
                category_set_id=category_set_id,
            )
        except CategorySelectionError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key=err.reason
            ) from err

    def _resolve_store_ids(self, names: list[str] | None) -> list[str] | None:
        """Resolve unique exact store names from the freshly loaded list."""
        if names is None:
            return None
        shopping_list = self.shopping_list
        if shopping_list is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="shopping_list_not_found",
                translation_placeholders={"identifier": self._list_id},
            )
        stores = shopping_list.stores
        selected = []
        for name in dict.fromkeys(names):
            matches = [store_id for store_id, value in stores.items() if value == name]
            if len(matches) != 1:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="store_ambiguous" if matches else "store_not_found",
                    translation_placeholders={"name": name},
                )
            selected.append(matches[0])
        return selected

    def _check_store_selection(
        self, names: list[str] | None, expected_ids: list[str] | None
    ) -> None:
        """Require the store names to resolve to the IDs used for retry lookup."""
        if self._resolve_store_ids(names) != expected_ids:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="store_selection_changed"
            )

    @staticmethod
    def _item_has_category(item: ListItem, category: ListCategory) -> bool:
        """Check for the exact category assignment in the requested set."""
        assignments = getattr(item, "category_assignments", ()) or (item.category_assignment,)
        return any(
            assignment is not None
            and assignment.category_group_id == category.category_group_id
            and assignment.category_id == category.id
            for assignment in assignments
        )

    def _confirm_item_category(
        self, item_id: str | None, name: str | None, category_id: str | None,
        category_set_id: str | None,
    ) -> ListCategory | None:
        """Verify the saved assignment against the current explicit selector."""
        selected = self._resolve_item_category(name, category_id, category_set_id)
        if selected is not None and not any(
            item.id == item_id and self._item_has_category(item, selected)
            for item in self.shopping_list.items
        ):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="item_category_unconfirmed"
            )
        return selected

    async def _async_update_item_fields(
        self,
        current: ListItem,
        quantity: str | None,
        notes: str | None,
        category: ListCategory | None,
        store_ids: list[str] | None,
        store_names: list[str] | None,
        *,
        product_upc: str | None = None,
        expected_item_name: str | None = None,
        rename_retry_key: str | None = None,
    ) -> None:
        """Apply supplied details, stores, and UPC, with any category change."""
        if category is not None:
            await self._async_call_client(
                "update todo category and supplied fields",
                self._client.update_item_category,
                self._list_id,
                current.id,
                category,
                quantity,
                notes,
                current.details,
                store_ids,
                store_names,
                expected_item_name,
                product_upc,
                rename_retry_key=rename_retry_key,
            )
            return
        await self._async_call_client(
            "update todo fields",
            self._client.update_item_details,
            self._list_id,
            current.id,
            quantity,
            notes,
            current.details,
            store_ids,
            store_names,
            expected_item_name,
            product_upc,
            rename_retry_key=rename_retry_key,
        )

    async def _async_create_item(
        self,
        item: TodoItem,
        quantity: str | None = None,
        *,
        category: str | None = None,
        category_id: str | None = None,
        category_set_id: str | None = None,
        store_ids: list[str] | None = None,
        store_names: list[str] | None = None,
        creation_key: str | None = None,
        creation_aliases: tuple[str, ...] = (),
        item_id: str | None = None,
        product_upc: str | None = None,
        confirm_active: bool = False,
    ) -> dict[str, str | bool]:
        """Apply the requested fields and report the affected item's UID."""
        selected = self._resolve_item_category(category, category_id, category_set_id)
        # Check for existing checked-off item with same name (case insensitive)
        existing_item = (
            self._find_checked_item_by_name(item.summary)
            if item.summary and item_id is None
            else None
        )

        if existing_item:
            # Every TodoItem built by this entity carries its AnyList ID.
            assert existing_item.uid is not None
            if creation_key is not None:
                sync_store = self._config_entry.runtime_data.sync_store
                # Keep the original UID even if the first field write partly saves.
                await sync_store.async_set_pending_creation(
                    creation_key, [existing_item.uid, "uncheck"], aliases=creation_aliases,
                    observed_ids=(existing_item.uid,),
                )
                await self._async_get_retry_item(existing_item.uid, item.summary, creation_key)
                self._check_store_selection(store_names, store_ids)
                selected = self._resolve_item_category(category, category_id, category_set_id)
            if (
                selected is not None
                or quantity is not None
                or item.description is not None
                or store_ids is not None
                or product_upc is not None
            ):
                current = next(
                    candidate
                    for candidate in self.shopping_list.items
                    if candidate.id == existing_item.uid
                )
                await self._async_update_item_fields(
                    current, quantity, item.description, selected, store_ids, store_names,
                    product_upc=product_upc,
                    expected_item_name=item.summary if creation_key is not None else None,
                    rename_retry_key=creation_key,
                )
            # Reuse existing item by unchecking it
            _LOGGER.debug(
                "Reusing existing checked item '%s' instead of creating duplicate",
                item.summary,
            )
            if creation_key is not None:
                await self._async_refresh_after_mutation(
                    existing_item.uid, store_ids, store_names, product_upc,
                )
                await self._async_get_retry_item(existing_item.uid, item.summary, creation_key)
                selected = self._confirm_item_category(
                    existing_item.uid, category, category_id, category_set_id
                )
            await self._async_uncheck_reused_item(
                existing_item.uid, store_ids, store_names,
                name=item.summary, creation_key=creation_key,
                category_selector=(category, category_id, category_set_id)
                if selected is not None else None,
                product_upc=product_upc,
            )
            if creation_key is not None:
                self._confirm_item_category(existing_item.uid, category, category_id, category_set_id)
                await sync_store.async_finish_pending_creation(creation_key)
            return {"uid": existing_item.uid, "created": False}

        if creation_key is not None:
            if item_id is None:
                item_id = _generate_id()
            sync_store = self._config_entry.runtime_data.sync_store
            await sync_store.async_set_pending_creation(
                creation_key, [item_id], aliases=creation_aliases
            )
            self._check_store_selection(store_names, store_ids)
            if selected is not None:
                selected = self._resolve_item_category(category, category_id, category_set_id)

        at_top = inserts_new_items_at_top(self.shopping_list)
        if selected is not None:
            created = await self._async_call_client(
                "create todo item in category",
                self._client.add_item_to_category,
                self._list_id,
                item.summary,
                selected,
                quantity,
                item.description,
                at_top,
                store_ids or (),
                item_id,
                store_names,
                product_upc,
            )
        else:
            category_resolution = resolve_category_for_item(
                item.summary,
                self._list_id,
                self.coordinator.data.get("lists", []),
                self.coordinator.data.get("favourites", []),
            )

            if (
                not item.description
                and quantity is None
                and category_resolution is None
                and store_ids is None
                and item_id is None
                and product_upc is None
            ):
                created = await self._async_call_client(
                    "create todo item",
                    self._client.add_item,
                    self._list_id,
                    item.summary,
                    at_top,
                )
                await self._async_refresh_after_mutation()
                return {"uid": created.id, "created": True}

            add_item = self._client.add_item_with_details
            if category_resolution and len(category_resolution.category_assignments) > 1:
                add_item = partial(
                    add_item, category_assignments=category_resolution.category_assignments
                )
            created = await self._async_call_client(
                "create todo item with details",
                add_item,
                self._list_id,
                item.summary,
                quantity,
                item.description,  # details
                category_resolution.category if category_resolution else None,
                (
                    category_resolution.category_assignment
                    if category_resolution
                    else None
                ),
                at_top,
                store_ids or (),
                item_id,
                store_names,
                product_upc,
            )
        await self._async_refresh_list()
        try:
            if store_ids is not None:
                self._confirm_item_stores(created.id, store_ids, store_names)
            self._confirm_item_upc(created.id, product_upc)
            if creation_key is not None:
                self._confirm_item_category(created.id, category, category_id, category_set_id)
            if confirm_active and not any(
                item.id == created.id and not item.is_checked for item in self.shopping_list.items
            ):
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="item_add_unconfirmed"
                )
        except HomeAssistantError:
            if (
                creation_key is not None
                and any(item.id == created.id for item in self.shopping_list.items)
            ):
                await sync_store.async_set_pending_creation(
                    creation_key,
                    [created.id],
                    aliases=creation_aliases,
                    observed_ids=(created.id,),
                )
            raise
        if creation_key is not None:
            await sync_store.async_finish_pending_creation(creation_key, observed_ids=(created.id,))
        return {"uid": created.id, "created": True}

    async def _async_uncheck_reused_item(
        self, item_id: str | None, store_ids: list[str] | None, store_names: list[str] | None, *,
        name: str, creation_key: str | None,
        category_selector: tuple[str | None, str | None, str | None] | None,
        product_upc: str | None = None,
    ) -> None:
        """Reopen a reused item and confirm it when the add is tracked for retry."""
        retry_args = (
            (name, store_ids, store_names, category_selector, product_upc)
            if creation_key is not None else ()
        )
        await self._async_call_client(
            "uncheck reused todo item", self._client.uncheck_item, self._list_id, item_id,
            *retry_args, rename_retry_key=creation_key,
        )
        await self._async_refresh_after_mutation(item_id, store_ids, store_names, product_upc)
        if creation_key is not None and item_id is not None:
            await self._async_get_retry_item(item_id, name, creation_key)
        if creation_key is not None and not any(
            item.id == item_id and not item.is_checked
            for item in self.shopping_list.items
        ):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="item_uncheck_unconfirmed"
            )

    def _find_checked_item_by_name(self, name: str) -> TodoItem | None:
        """Find an existing checked-off item by name (case insensitive)."""
        name_lower = name.lower()
        for todo_item in self.todo_items:
            if (
                todo_item.status == TodoItemStatus.COMPLETED
                and todo_item.summary
                and todo_item.summary.lower() == name_lower
            ):
                return todo_item
        return None

    async def async_update_todo_item(self, item: TodoItem) -> None:
        """Update an item on the list."""
        current = next(
            (
                todo_item
                for todo_item in self.todo_items
                if todo_item.uid == item.uid
            ),
            None,
        )
        if (
            current is not None
            and item.summary
            and item.summary != current.summary
        ):
            await self._async_call_client(
                "rename todo item",
                self._client.rename_item,
                self._list_id,
                item.uid,
                item.summary,
                current.summary,
            )
            if item.status == current.status:
                await self._async_refresh_after_mutation()
                return

        if item.status == TodoItemStatus.COMPLETED:
            await self._async_call_client(
                "complete todo item",
                self._client.cross_off_item,
                self._list_id,
                item.uid,
            )
        else:
            await self._async_call_client(
                "uncheck todo item",
                self._client.uncheck_item,
                self._list_id,
                item.uid,
            )
        await self._async_refresh_after_mutation()

    async def async_delete_todo_items(self, uids: list[str]) -> None:
        """Delete items from the list."""
        await self._async_call_client(
            "delete todo items",
            self._client.bulk_delete_items,
            self._list_id,
            uids,
        )
        await self._async_refresh_after_mutation()

    async def async_move_todo_item(
        self, uid: str, previous_uid: str | None = None
    ) -> None:
        """Move an item directly after another one, or to the top of the list."""
        await self._async_call_client(
            "move todo item",
            self._client.move_item,
            self._list_id,
            uid,
            previous_uid,
        )
        await self._async_refresh_after_mutation()

    async def _async_refresh_list(self) -> None:
        """Fetch an immediate snapshot and report failed readback explicitly."""
        # A debounced request can return during its cooldown without fetching.
        # That leaves just-created items missing from the next update/remove
        # service, or exposes stale completion states to synchronization.
        await self.coordinator.async_refresh()
        if not self.coordinator.last_update_success:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="refresh_failed",
                translation_placeholders={
                    "error": str(
                        self.coordinator.last_exception
                        or "Unable to read back the AnyList update"
                    )
                },
            )
        if self.shopping_list is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="shopping_list_not_found",
                translation_placeholders={"identifier": self._list_id},
            )

    async def _async_refresh_after_mutation(
        self, item_id: str | None = None, store_ids: list[str] | None = None,
        store_names: list[str] | None = None,
        product_upc: str | None = None,
    ) -> None:
        """Publish the latest list and confirm requested stores and UPC."""
        await self._async_refresh_list()
        if store_ids is not None:
            self._confirm_item_stores(item_id, store_ids, store_names)
        self._confirm_item_upc(item_id, product_upc)

    def _confirm_item_upc(self, item_id: str | None, product_upc: str | None) -> None:
        """Require readback of the requested UPC on the exact item."""
        if product_upc is not None and not any(
            item.id == item_id and (item.product_upc or "") == product_upc
            for item in self.shopping_list.items
        ):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="item_upc_unconfirmed"
            )

    def _confirm_item_stores(
        self, item_id: str | None, store_ids: list[str], store_names: list[str] | None
    ) -> None:
        """Confirm store names and item memberships against the same list."""
        if store_names is not None:
            self._check_store_selection(store_names, store_ids)
        requested = set(store_ids)
        if not any(
            item.id == item_id and set(item.store_ids) == requested
            for item in self.shopping_list.items
        ):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="item_stores_unconfirmed"
            )

    async def _async_call_client(
        self, action: str, func, *args, rename_retry_key: str | None = None
    ) -> Any:
        """Run a todo mutation with logging and timeout protection."""
        _LOGGER.debug("AnyList todo mutation started: %s", action)
        try:
            result = await async_call_with_timeout(
                self.hass,
                func,
                *args,
                timeout=ANYLIST_REQUEST_TIMEOUT,
            )
        except AnyListStoreExistsError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="store_already_exists"
            ) from err
        except AnyListStoreSelectionChangedError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="store_selection_changed"
            ) from err
        except AnyListItemNameChangedError as err:
            if rename_retry_key is not None:
                sync_store = self._config_entry.runtime_data.sync_store
                await sync_store.async_set_pending_creation(rename_retry_key, None)
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="item_retry_name_changed"
            ) from err
        except AnyListItemConfirmationError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key=err.reason) from err
        except Exception as err:
            _LOGGER.warning("AnyList todo mutation failed: %s: %s", action, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="todo_mutation_failed",
                translation_placeholders={
                    "action": action,
                    "error": str(err),
                },
            ) from err
        _LOGGER.debug("AnyList todo mutation succeeded: %s", action)
        return result
