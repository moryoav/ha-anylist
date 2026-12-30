"""The AnyList integration."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta
import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.service import (
    async_register_platform_entity_service,
    remove_entity_service_fields,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import (
    AnyListAuthError,
    AnyListClient,
    AnyListCollectionError,
    AnyListError,
    AnyListHTTPError,
    AnyListTimeoutError,
    Ingredient,
    async_call_with_timeout,
)
from .const import (
    ANYLIST_DEFAULT_POLL_INTERVAL,
    ANYLIST_MAX_POLL_INTERVAL,
    ANYLIST_MIN_POLL_INTERVAL,
    ANYLIST_PHOTO_TIMEOUT,
    ANYLIST_REFRESH_TIMEOUT,
    ANYLIST_REQUEST_TIMEOUT,
    ATTR_CATEGORY,
    ATTR_CATEGORY_ID,
    ATTR_CATEGORY_SET_ID,
    ATTR_COLLECTION_ID,
    ATTR_COLLECTION_NAME,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_ID,
    ATTR_IMAGE_URL,
    ATTR_INGREDIENTS,
    ATTR_INCLUDE_INGREDIENTS,
    ATTR_INCLUDE_COUNTS,
    ATTR_INCLUDE_STEPS,
    ATTR_IS_HEADING,
    ATTR_ITEM,
    ATTR_LIMIT,
    ATTR_LIST_ID,
    ATTR_LIST_NAME,
    ATTR_NAME,
    ATTR_NOTE,
    ATTR_NOTES,
    ATTR_PRODUCT_UPC,
    ATTR_PREPARATION_STEPS,
    ATTR_QUERY,
    ATTR_QUANTITY,
    ATTR_RAW_INGREDIENT,
    ATTR_RECIPE_ID,
    ATTR_RECIPE_NAME,
    ATTR_SCALE_FACTOR,
    ATTR_STORES,
    CONF_EMAIL,
    CONF_MEAL_PLAN_CALENDAR,
    CONF_PASSWORD,
    CONF_POLL_INTERVAL,
    CONF_SELECTED_LISTS,
    DOMAIN,
    SERVICE_ADD_ITEM,
    SERVICE_ADD_RECIPE_TO_COLLECTION,
    SERVICE_ADD_RECIPE_TO_LIST,
    SERVICE_CREATE_RECIPE,
    SERVICE_CREATE_CATEGORY,
    SERVICE_CREATE_STORE,
    SERVICE_DELETE_RECIPE,
    SERVICE_GET_CATEGORIES,
    SERVICE_GET_COLLECTIONS,
    SERVICE_GET_FAVOURITES,
    SERVICE_GET_RECIPE,
    SERVICE_GET_RECIPES,
    SERVICE_REFRESH,
    SERVICE_REMOVE_RECIPE_FROM_COLLECTION,
    SERVICE_SEARCH_RECIPES,
    SERVICE_UPDATE_RECIPE,
    SERVICE_UPDATE_ITEM,
)
from .entity import account_device_info, selected_list_ids
from .recipe_search import (
    DEFAULT_SEARCH_LIMIT,
    MAX_SEARCH_LIMIT,
    normalize_search_text,
    search_recipes,
)
from .sync_storage import (
    AnyListSyncStore,
    async_create_client,
    async_remove_sync_store,
)

if TYPE_CHECKING:
    from .todo import AnyListTodoEntity

_LOGGER = logging.getLogger(__name__)

# Base platforms always loaded
BASE_PLATFORMS: list[Platform] = [Platform.SELECT, Platform.TODO]


@dataclass(slots=True)
class AnyListRuntimeData:
    """Runtime data for a loaded AnyList config entry."""

    client: AnyListClient
    coordinator: DataUpdateCoordinator[dict[str, Any]]
    icalendar_url: str | None
    sync_store: AnyListSyncStore | None = None


_INGREDIENT_ONLY_FIELDS = (ATTR_QUANTITY, ATTR_NOTE, ATTR_RAW_INGREDIENT)


def _validate_heading_fields(value: dict[str, Any]) -> dict[str, Any]:
    """Reject ingredient-only fields on a heading instead of saving them unseen.

    AnyList shows only a heading's name, so a quantity, note, or raw
    ingredient on a heading is almost certainly a mistake.
    """
    if value[ATTR_IS_HEADING] and any(
        _value_is_set(value.get(key)) for key in _INGREDIENT_ONLY_FIELDS
    ):
        raise vol.Invalid(
            "A heading supports only name and id; remove quantity, note, and "
            "raw_ingredient"
        )
    return value


INGREDIENT_INPUT_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required(ATTR_NAME): cv.string,
            vol.Optional(ATTR_QUANTITY): vol.Any(None, cv.string),
            vol.Optional(ATTR_NOTE): vol.Any(None, cv.string),
            vol.Optional(ATTR_RAW_INGREDIENT): vol.Any(None, cv.string),
            vol.Optional(ATTR_IS_HEADING, default=False): cv.boolean,
            vol.Optional(ATTR_ID): vol.Any(None, cv.string),
        }
    ),
    _validate_heading_fields,
)

REFRESH_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)

GET_RECIPES_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_QUERY): cv.string,
        vol.Exclusive(ATTR_COLLECTION_ID, "collection"): vol.All(
            cv.string, vol.Length(min=1)
        ),
        vol.Exclusive(ATTR_COLLECTION_NAME, "collection"): vol.All(
            cv.string, vol.Length(min=1)
        ),
        vol.Optional(ATTR_INCLUDE_INGREDIENTS, default=True): cv.boolean,
        vol.Optional(ATTR_INCLUDE_STEPS, default=False): cv.boolean,
    }
)


def _validate_search_limit(value: Any) -> int:
    """Accept only whole numeric limits, including number-selector values."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 1 <= value <= MAX_SEARCH_LIMIT
        or value != int(value)
    ):
        raise vol.Invalid(f"Limit must be a whole number from 1 to {MAX_SEARCH_LIMIT}")
    return int(value)


SEARCH_RECIPES_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_QUERY): cv.string,
        vol.Exclusive(ATTR_COLLECTION_ID, "collection"): vol.All(
            cv.string, vol.Length(min=1)
        ),
        vol.Exclusive(ATTR_COLLECTION_NAME, "collection"): vol.All(
            cv.string, vol.Length(min=1)
        ),
        vol.Optional(ATTR_LIMIT, default=DEFAULT_SEARCH_LIMIT): _validate_search_limit,
        vol.Optional(ATTR_INCLUDE_INGREDIENTS, default=False): cv.boolean,
    }
)

GET_RECIPE_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_RECIPE_ID): cv.string,
        vol.Optional(ATTR_NAME): cv.string,
        vol.Optional(ATTR_INCLUDE_INGREDIENTS, default=True): cv.boolean,
        vol.Optional(ATTR_INCLUDE_STEPS, default=True): cv.boolean,
    }
)

GET_COLLECTIONS_SERVICE_SCHEMA = REFRESH_SERVICE_SCHEMA

RECIPE_COLLECTION_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_RECIPE_ID): vol.All(cv.string, vol.Length(min=1)),
        vol.Exclusive(ATTR_COLLECTION_ID, "collection"): vol.All(
            cv.string, vol.Length(min=1)
        ),
        vol.Exclusive(ATTR_COLLECTION_NAME, "collection"): vol.All(
            cv.string, vol.Length(min=1)
        ),
    }
)

ADD_RECIPE_TO_LIST_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_RECIPE_ID): cv.string,
        vol.Optional(ATTR_RECIPE_NAME): cv.string,
        vol.Optional(ATTR_LIST_ID): cv.string,
        vol.Optional(ATTR_LIST_NAME): cv.string,
        vol.Optional(ATTR_SCALE_FACTOR): vol.Any(None, vol.Coerce(float)),
    }
)

CREATE_RECIPE_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_NAME): cv.string,
        vol.Optional(ATTR_IMAGE_URL): cv.url,
        vol.Required(ATTR_INGREDIENTS): vol.All(
            cv.ensure_list,
            [INGREDIENT_INPUT_SCHEMA],
        ),
        vol.Required(ATTR_PREPARATION_STEPS): vol.All(
            cv.ensure_list,
            [cv.string],
        ),
    }
)

UPDATE_RECIPE_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_RECIPE_ID): cv.string,
        vol.Optional(ATTR_RECIPE_NAME): cv.string,
        vol.Required(ATTR_NAME): cv.string,
        vol.Optional(ATTR_IMAGE_URL): cv.url,
        vol.Required(ATTR_INGREDIENTS): vol.All(
            cv.ensure_list,
            [INGREDIENT_INPUT_SCHEMA],
        ),
        vol.Required(ATTR_PREPARATION_STEPS): vol.All(
            cv.ensure_list,
            [cv.string],
        ),
    }
)

DELETE_RECIPE_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_RECIPE_ID): cv.string,
        vol.Optional(ATTR_NAME): cv.string,
    }
)


def _entry_option(entry: ConfigEntry, key: str, default: Any = None) -> Any:
    """Return an option value, falling back to legacy data storage."""
    return entry.options.get(key, entry.data.get(key, default))


def get_poll_interval(entry: ConfigEntry) -> int:
    """Return the configured polling interval in seconds, clamped to safe bounds."""
    value = _entry_option(entry, CONF_POLL_INTERVAL, ANYLIST_DEFAULT_POLL_INTERVAL)
    try:
        interval = int(value)
    except (TypeError, ValueError, OverflowError):
        _LOGGER.warning(
            "Invalid AnyList poll interval %r, using %s seconds",
            value,
            ANYLIST_DEFAULT_POLL_INTERVAL,
        )
        return ANYLIST_DEFAULT_POLL_INTERVAL

    clamped = min(max(interval, ANYLIST_MIN_POLL_INTERVAL), ANYLIST_MAX_POLL_INTERVAL)
    if clamped != interval:
        _LOGGER.warning(
            "AnyList poll interval %s seconds is out of range, using %s seconds",
            interval,
            clamped,
        )
    return clamped


def get_platforms(entry: ConfigEntry) -> list[Platform]:
    """Get platforms to load based on config."""
    platforms = list(BASE_PLATFORMS)
    if _entry_option(entry, CONF_MEAL_PLAN_CALENDAR, False):
        platforms.append(Platform.SENSOR)
    return platforms


def _translated_error(
    translation_key: str,
    **placeholders: Any,
) -> HomeAssistantError:
    """Build a translated Home Assistant service error."""
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=translation_key,
        translation_placeholders={
            key: str(value)
            for key, value in placeholders.items()
            if value is not None
        },
    )


def _is_auth_error(err: Exception) -> bool:
    """Return whether an exception should trigger reauthentication."""
    return isinstance(err, AnyListAuthError) or (
        isinstance(err, AnyListHTTPError) and err.status in {400, 401, 403}
    )


def _value_is_set(value: Any) -> bool:
    """Return whether a service value should be treated as provided."""
    return value is not None and (not isinstance(value, str) or value.strip() != "")


def _normalize_optional_string(value: Any) -> str | None:
    """Normalize an optional string value for AnyList requests."""
    if not _value_is_set(value):
        return None
    return str(value)


def _serialize_ingredient(ingredient: Any) -> dict[str, Any]:
    """Serialize an AnyList ingredient or heading.

    The keys match the create_recipe and update_recipe ingredient input, so
    a recipe's ingredients can be passed back unchanged, headings and IDs
    included.
    """
    return {
        ATTR_NAME: getattr(ingredient, ATTR_NAME, None),
        ATTR_QUANTITY: getattr(ingredient, ATTR_QUANTITY, None),
        ATTR_NOTE: getattr(ingredient, ATTR_NOTE, None),
        ATTR_RAW_INGREDIENT: getattr(ingredient, ATTR_RAW_INGREDIENT, None),
        ATTR_IS_HEADING: bool(getattr(ingredient, ATTR_IS_HEADING, False)),
        ATTR_ID: getattr(ingredient, ATTR_ID, None),
    }


def _serialize_recipe(
    recipe: Any,
    *,
    include_ingredients: bool,
    include_steps: bool,
) -> dict[str, Any]:
    """Serialize an AnyList recipe for service responses."""
    ingredients = []
    if include_ingredients:
        ingredients = [
            _serialize_ingredient(ingredient)
            for ingredient in (getattr(recipe, ATTR_INGREDIENTS, []) or [])
        ]

    preparation_steps = []
    if include_steps:
        preparation_steps = list(getattr(recipe, ATTR_PREPARATION_STEPS, []) or [])

    return {
        "id": getattr(recipe, "id", None),
        ATTR_NAME: getattr(recipe, ATTR_NAME, None),
        ATTR_INGREDIENTS: ingredients,
        ATTR_PREPARATION_STEPS: preparation_steps,
        ATTR_NOTE: getattr(recipe, ATTR_NOTE, None),
        "source_name": getattr(recipe, "source_name", None),
        "source_url": getattr(recipe, "source_url", None),
        "servings": getattr(recipe, "servings", None),
        "prep_time": getattr(recipe, "prep_time", None),
        "cook_time": getattr(recipe, "cook_time", None),
        "rating": getattr(recipe, "rating", None),
        "photo_urls": list(getattr(recipe, "photo_urls", []) or []),
        "collections": [
            {"id": value.id, "name": value.name}
            for value in (getattr(recipe, "collections", []) or [])
        ],
    }


def _serialize_collection(collection: Any) -> dict[str, Any]:
    """Serialize a collection with its exact recipe IDs."""
    return {
        "id": collection.id,
        "name": collection.name,
        "recipe_ids": list(collection.recipe_ids),
    }


async def _async_load_recipes(
    hass: HomeAssistant, client: Any, call: ServiceCall
) -> list[Any]:
    """Load recipes with an optional collection filter from the same snapshot."""
    try:
        return await async_call_with_timeout(
            hass,
            client.get_recipes,
            call.data.get(ATTR_COLLECTION_ID),
            call.data.get(ATTR_COLLECTION_NAME),
            timeout=ANYLIST_REQUEST_TIMEOUT,
        )
    except AnyListCollectionError as err:
        raise _translated_error(err.reason) from err
    except Exception as err:
        raise _translated_error("recipes_load_failed", error=err) from err


def _build_ingredients(ingredients_data: list[dict[str, Any]]) -> list[Any]:
    """Build AnyList ingredients and headings from service data, in order."""
    return [
        Ingredient(
            name=ingredient_data[ATTR_NAME],
            quantity=_normalize_optional_string(ingredient_data.get(ATTR_QUANTITY)),
            note=_normalize_optional_string(ingredient_data.get(ATTR_NOTE)),
            raw_ingredient=_normalize_optional_string(
                ingredient_data.get(ATTR_RAW_INGREDIENT)
            ),
            is_heading=ingredient_data[ATTR_IS_HEADING],
            id=_normalize_optional_string(ingredient_data.get(ATTR_ID)),
        )
        for ingredient_data in ingredients_data
    ]


def _get_entry_runtime_data(
    hass: HomeAssistant,
    config_entry_id: str | None,
) -> tuple[str, AnyListRuntimeData]:
    """Resolve the AnyList runtime data for a service call."""
    entries: dict[str, AnyListRuntimeData] = {
        entry.entry_id: runtime_data
        for entry in hass.config_entries.async_entries(DOMAIN)
        if (runtime_data := getattr(entry, "runtime_data", None)) is not None
    }

    if not entries:
        raise _translated_error("no_loaded_entries")

    if _value_is_set(config_entry_id):
        assert config_entry_id is not None
        if entry_data := entries.get(config_entry_id):
            return config_entry_id, entry_data

        if hass.config_entries.async_get_entry(config_entry_id) is None:
            raise _translated_error(
                "config_entry_not_found",
                config_entry_id=config_entry_id,
            )

        raise _translated_error(
            "config_entry_not_loaded",
            config_entry_id=config_entry_id,
        )

    if len(entries) == 1:
        return next(iter(entries.items()))

    raise _translated_error("multiple_entries")


def _validate_exactly_one(
    first_value: Any,
    second_value: Any,
    *,
    first_label: str,
    second_label: str,
) -> None:
    """Validate that exactly one of two service fields is set."""
    if _value_is_set(first_value) == _value_is_set(second_value):
        raise _translated_error(
            "exactly_one_field",
            first_label=first_label,
            second_label=second_label,
        )


async def _async_resolve_recipe(
    hass: HomeAssistant,
    client: Any,
    *,
    recipe_id: str | None,
    recipe_name: str | None,
    name_label: str,
) -> Any:
    """Resolve a recipe by ID or name."""
    _validate_exactly_one(
        recipe_id,
        recipe_name,
        first_label=ATTR_RECIPE_ID,
        second_label=name_label,
    )

    identifier = recipe_id if _value_is_set(recipe_id) else recipe_name

    try:
        if _value_is_set(recipe_id):
            recipe = await async_call_with_timeout(
                hass,
                client.get_recipe_by_id,
                recipe_id,
                timeout=ANYLIST_REQUEST_TIMEOUT,
            )
        else:
            recipe = await async_call_with_timeout(
                hass,
                client.get_recipe_by_name,
                recipe_name,
                timeout=ANYLIST_REQUEST_TIMEOUT,
            )
    except Exception as err:
        raise _translated_error(
            "recipe_load_failed",
            identifier=identifier,
            error=err,
        ) from err

    if recipe is None:
        raise _translated_error("recipe_not_found", identifier=identifier)

    return recipe


async def _async_resolve_list(
    hass: HomeAssistant,
    client: Any,
    *,
    list_id: str | None,
    list_name: str | None,
) -> Any:
    """Resolve a shopping list by ID or exact name."""
    _validate_exactly_one(
        list_id,
        list_name,
        first_label=ATTR_LIST_ID,
        second_label=ATTR_LIST_NAME,
    )

    try:
        lists = await async_call_with_timeout(
            hass,
            client.get_lists,
            timeout=ANYLIST_REQUEST_TIMEOUT,
        )
    except Exception as err:
        raise _translated_error("shopping_lists_load_failed", error=err) from err

    for shopping_list in lists:
        if _value_is_set(list_id) and shopping_list.id == list_id:
            return shopping_list
        if _value_is_set(list_name) and shopping_list.name == list_name:
            return shopping_list

    identifier = list_id if _value_is_set(list_id) else list_name
    raise _translated_error("shopping_list_not_found", identifier=identifier)


async def _async_fetch_data(hass: HomeAssistant, client: Any) -> dict[str, Any]:
    """Fetch AnyList data for the coordinator."""
    _LOGGER.debug("Starting AnyList data fetch")
    try:
        return await asyncio.wait_for(
            _async_fetch_data_stages(hass, client),
            timeout=ANYLIST_REFRESH_TIMEOUT,
        )
    except asyncio.TimeoutError as err:
        raise UpdateFailed("Timed out fetching AnyList data") from err


async def _async_fetch_data_stages(
    hass: HomeAssistant,
    client: Any,
) -> dict[str, Any]:
    """Fetch AnyList data with stage-level logging and errors."""
    try:
        _LOGGER.debug("Fetching AnyList lists")
        lists = await async_call_with_timeout(
            hass,
            client.get_lists,
            timeout=ANYLIST_REQUEST_TIMEOUT,
        )
    except AnyListTimeoutError as err:
        raise UpdateFailed("Timed out fetching AnyList lists") from err
    except Exception as err:
        if isinstance(err, AnyListHTTPError) and err.status == 429:
            raise UpdateFailed(
                "AnyList syncing is temporarily paused by the server",
                retry_after=err.retry_after or 3600,
            ) from err
        if _is_auth_error(err):
            raise ConfigEntryAuthFailed("AnyList authentication failed") from err
        raise UpdateFailed(f"Error fetching AnyList lists: {err}") from err

    _LOGGER.debug("Fetched %s AnyList list(s)", len(lists))

    try:
        _LOGGER.debug("Fetching AnyList favourites")
        favourites = await async_call_with_timeout(
            hass,
            client.get_favourites_lists,
            timeout=ANYLIST_REQUEST_TIMEOUT,
        )
    except AnyListTimeoutError as err:
        raise UpdateFailed("Timed out fetching AnyList favourites") from err
    except Exception as err:
        if isinstance(err, AnyListHTTPError) and err.status == 429:
            raise UpdateFailed(
                "AnyList syncing is temporarily paused by the server",
                retry_after=err.retry_after or 3600,
            ) from err
        if _is_auth_error(err):
            raise ConfigEntryAuthFailed("AnyList authentication failed") from err
        raise UpdateFailed(f"Error fetching AnyList favourites: {err}") from err

    _LOGGER.debug("Fetched %s AnyList favourites list(s)", len(favourites))
    _LOGGER.debug("AnyList data fetch complete")
    return {
        "lists": lists,
        "favourites": favourites,
    }


async def _async_refresh_entry(hass: HomeAssistant, entry_id: str) -> dict[str, Any]:
    """Refresh coordinator data for a loaded AnyList config entry."""
    runtime = _get_entry_runtime_data(hass, entry_id)[1]
    coordinator = runtime.coordinator
    _LOGGER.debug("AnyList refresh started for config entry %s", entry_id)
    try:
        await async_call_with_timeout(hass, runtime.client.request_refresh)
        await asyncio.wait_for(
            coordinator.async_refresh(),
            timeout=ANYLIST_REFRESH_TIMEOUT,
        )
    except asyncio.TimeoutError as err:
        _LOGGER.warning("AnyList refresh timed out for config entry %s", entry_id)
        raise _translated_error("refresh_timed_out") from err
    except Exception as err:
        _LOGGER.warning(
            "AnyList refresh failed for config entry %s: %s",
            entry_id,
            err,
        )
        if isinstance(err, HomeAssistantError):
            raise
        raise _translated_error("refresh_failed", error=err) from err

    if not coordinator.last_update_success:
        error = coordinator.last_exception or UpdateFailed(
            "AnyList coordinator refresh failed without an exception"
        )
        _LOGGER.warning(
            "AnyList refresh failed for config entry %s: %s",
            entry_id,
            error,
        )
        raise _translated_error("refresh_failed", error=error) from error

    _LOGGER.debug("AnyList refresh succeeded for config entry %s", entry_id)
    return coordinator.data


def _async_register_services(hass: HomeAssistant) -> None:
    """Register AnyList services."""
    if hass.services.has_service(DOMAIN, SERVICE_GET_RECIPES):
        return

    async def async_handle_refresh(call: ServiceCall) -> None:
        """Refresh AnyList coordinator data."""
        entry_id, _ = _get_entry_runtime_data(
            hass,
            call.data.get(ATTR_CONFIG_ENTRY_ID),
        )
        _LOGGER.debug("Refreshing AnyList data for config entry %s", entry_id)
        await _async_refresh_entry(hass, entry_id)

    async def async_handle_get_recipes(call: ServiceCall) -> ServiceResponse:
        """Return AnyList recipes for automations."""
        _, entry_data = _get_entry_runtime_data(
            hass,
            call.data.get(ATTR_CONFIG_ENTRY_ID),
        )
        client = entry_data.client
        include_ingredients = call.data[ATTR_INCLUDE_INGREDIENTS]
        include_steps = call.data[ATTR_INCLUDE_STEPS]
        query = call.data.get(ATTR_QUERY)

        recipes = await _async_load_recipes(hass, client, call)

        if query:
            query_lower = query.lower()
            recipes = [
                recipe
                for recipe in recipes
                if query_lower in (getattr(recipe, ATTR_NAME, "") or "").lower()
            ]

        return {
            "recipes": [
                _serialize_recipe(
                    recipe,
                    include_ingredients=include_ingredients,
                    include_steps=include_steps,
                )
                for recipe in recipes
            ]
        }

    async def async_handle_search_recipes(call: ServiceCall) -> ServiceResponse:
        """Search locally and return candidates for a subsequent get_recipe call."""
        query = call.data[ATTR_QUERY]
        if not normalize_search_text(query):
            raise _translated_error("empty_search_query")
        _, entry_data = _get_entry_runtime_data(
            hass, call.data.get(ATTR_CONFIG_ENTRY_ID)
        )
        recipes = await _async_load_recipes(hass, entry_data.client, call)

        return await hass.async_add_executor_job(
            lambda: search_recipes(
                recipes,
                query,
                limit=call.data[ATTR_LIMIT],
                include_ingredients=call.data[ATTR_INCLUDE_INGREDIENTS],
            )
        )

    async def async_handle_get_recipe(call: ServiceCall) -> ServiceResponse:
        """Return a single AnyList recipe."""
        _, entry_data = _get_entry_runtime_data(
            hass,
            call.data.get(ATTR_CONFIG_ENTRY_ID),
        )
        client = entry_data.client
        recipe = await _async_resolve_recipe(
            hass,
            client,
            recipe_id=call.data.get(ATTR_RECIPE_ID),
            recipe_name=call.data.get(ATTR_NAME),
            name_label=ATTR_NAME,
        )

        return {
            "recipe": _serialize_recipe(
                recipe,
                include_ingredients=call.data[ATTR_INCLUDE_INGREDIENTS],
                include_steps=call.data[ATTR_INCLUDE_STEPS],
            )
        }

    async def async_handle_get_collections(call: ServiceCall) -> ServiceResponse:
        """Return user collections with their recipe IDs, including empty ones."""
        _, entry_data = _get_entry_runtime_data(
            hass, call.data.get(ATTR_CONFIG_ENTRY_ID)
        )
        try:
            collections = await async_call_with_timeout(
                hass, entry_data.client.get_collections, timeout=ANYLIST_REQUEST_TIMEOUT
            )
        except Exception as err:
            raise _translated_error("collections_load_failed", error=err) from err
        return {"collections": [_serialize_collection(value) for value in collections]}

    async def async_handle_recipe_collection(call: ServiceCall) -> ServiceResponse | None:
        """Add or remove one membership and return the confirmed collection."""
        _validate_exactly_one(
            call.data.get(ATTR_COLLECTION_ID),
            call.data.get(ATTR_COLLECTION_NAME),
            first_label=ATTR_COLLECTION_ID,
            second_label=ATTR_COLLECTION_NAME,
        )
        _, entry_data = _get_entry_runtime_data(
            hass, call.data.get(ATTR_CONFIG_ENTRY_ID)
        )
        client = entry_data.client
        change = (
            client.add_recipe_to_collection
            if call.service == SERVICE_ADD_RECIPE_TO_COLLECTION
            else client.remove_recipe_from_collection
        )
        try:
            collection = await async_call_with_timeout(
                hass,
                change,
                call.data[ATTR_RECIPE_ID],
                call.data.get(ATTR_COLLECTION_ID),
                call.data.get(ATTR_COLLECTION_NAME),
                timeout=ANYLIST_REFRESH_TIMEOUT,
            )
        except AnyListCollectionError as err:
            raise _translated_error(err.reason) from err
        except Exception as err:
            raise _translated_error("collection_update_failed", error=err) from err
        if not call.return_response:
            return None
        return {"collection": _serialize_collection(collection)}

    async def async_handle_add_recipe_to_list(
        call: ServiceCall,
    ) -> ServiceResponse | None:
        """Add a recipe to a shopping list."""
        entry_id, entry_data = _get_entry_runtime_data(
            hass,
            call.data.get(ATTR_CONFIG_ENTRY_ID),
        )
        client = entry_data.client
        recipe = await _async_resolve_recipe(
            hass,
            client,
            recipe_id=call.data.get(ATTR_RECIPE_ID),
            recipe_name=call.data.get(ATTR_RECIPE_NAME),
            name_label=ATTR_RECIPE_NAME,
        )
        shopping_list = await _async_resolve_list(
            hass,
            client,
            list_id=call.data.get(ATTR_LIST_ID),
            list_name=call.data.get(ATTR_LIST_NAME),
        )

        _LOGGER.debug(
            "Adding recipe '%s' to AnyList shopping list '%s'",
            getattr(recipe, ATTR_NAME, recipe.id),
            shopping_list.name,
        )

        try:
            await async_call_with_timeout(
                hass,
                client.add_recipe_to_list,
                recipe.id,
                shopping_list.id,
                call.data.get(ATTR_SCALE_FACTOR),
                timeout=ANYLIST_REFRESH_TIMEOUT,
            )
        except Exception as err:
            raise _translated_error(
                "add_recipe_to_list_failed",
                recipe=getattr(recipe, ATTR_NAME, recipe.id),
                shopping_list=shopping_list.name,
                error=err,
            ) from err

        await _async_refresh_entry(hass, entry_id)

        if not call.return_response:
            return None

        return {
            "recipe_id": recipe.id,
            "recipe_name": getattr(recipe, ATTR_NAME, None),
            "list_id": shopping_list.id,
            "list_name": shopping_list.name,
            ATTR_SCALE_FACTOR: call.data.get(ATTR_SCALE_FACTOR),
        }

    async def async_handle_create_recipe(call: ServiceCall) -> ServiceResponse | None:
        """Create an AnyList recipe."""
        _, entry_data = _get_entry_runtime_data(
            hass,
            call.data.get(ATTR_CONFIG_ENTRY_ID),
        )
        client = entry_data.client
        ingredients = _build_ingredients(call.data[ATTR_INGREDIENTS])
        preparation_steps = call.data[ATTR_PREPARATION_STEPS]

        _LOGGER.debug("Creating AnyList recipe '%s'", call.data[ATTR_NAME])

        try:
            photo_id = None
            if image_url := call.data.get(ATTR_IMAGE_URL):
                photo_id = await async_call_with_timeout(
                    hass,
                    client.upload_recipe_photo,
                    image_url,
                    timeout=ANYLIST_PHOTO_TIMEOUT,
                )
            recipe = await async_call_with_timeout(
                hass,
                client.create_recipe,
                call.data[ATTR_NAME],
                ingredients,
                preparation_steps,
                photo_id,
                timeout=ANYLIST_REFRESH_TIMEOUT,
            )
        except Exception as err:
            raise _translated_error(
                "create_recipe_failed",
                recipe=call.data[ATTR_NAME],
                error=err,
            ) from err

        if not call.return_response:
            return None

        return {
            "recipe": _serialize_recipe(
                recipe,
                include_ingredients=True,
                include_steps=True,
            )
        }

    async def async_handle_update_recipe(call: ServiceCall) -> ServiceResponse | None:
        """Update an AnyList recipe."""
        _, entry_data = _get_entry_runtime_data(
            hass,
            call.data.get(ATTR_CONFIG_ENTRY_ID),
        )
        client = entry_data.client
        recipe = await _async_resolve_recipe(
            hass,
            client,
            recipe_id=call.data.get(ATTR_RECIPE_ID),
            recipe_name=call.data.get(ATTR_RECIPE_NAME),
            name_label=ATTR_RECIPE_NAME,
        )
        ingredients = _build_ingredients(call.data[ATTR_INGREDIENTS])
        preparation_steps = call.data[ATTR_PREPARATION_STEPS]

        _LOGGER.debug(
            "Updating AnyList recipe '%s'",
            getattr(recipe, ATTR_NAME, recipe.id),
        )

        try:
            photo_id = None
            if image_url := call.data.get(ATTR_IMAGE_URL):
                photo_id = await async_call_with_timeout(
                    hass,
                    client.upload_recipe_photo,
                    image_url,
                    timeout=ANYLIST_PHOTO_TIMEOUT,
                )
            await async_call_with_timeout(
                hass,
                client.update_recipe,
                recipe.id,
                call.data[ATTR_NAME],
                ingredients,
                preparation_steps,
                photo_id,
                timeout=ANYLIST_REFRESH_TIMEOUT,
            )
        except Exception as err:
            raise _translated_error(
                "update_recipe_failed",
                recipe=getattr(recipe, ATTR_NAME, recipe.id),
                error=err,
            ) from err

        if not call.return_response:
            return None

        updated_recipe = await _async_resolve_recipe(
            hass,
            client,
            recipe_id=recipe.id,
            recipe_name=None,
            name_label=ATTR_RECIPE_NAME,
        )
        return {
            "recipe": _serialize_recipe(
                updated_recipe,
                include_ingredients=True,
                include_steps=True,
            )
        }

    async def async_handle_delete_recipe(call: ServiceCall) -> ServiceResponse | None:
        """Delete an AnyList recipe."""
        _, entry_data = _get_entry_runtime_data(
            hass,
            call.data.get(ATTR_CONFIG_ENTRY_ID),
        )
        client = entry_data.client
        recipe = await _async_resolve_recipe(
            hass,
            client,
            recipe_id=call.data.get(ATTR_RECIPE_ID),
            recipe_name=call.data.get(ATTR_NAME),
            name_label=ATTR_NAME,
        )

        _LOGGER.debug(
            "Deleting AnyList recipe '%s'",
            getattr(recipe, ATTR_NAME, recipe.id),
        )

        try:
            await async_call_with_timeout(
                hass,
                client.delete_recipe,
                recipe.id,
                timeout=ANYLIST_REFRESH_TIMEOUT,
            )
        except Exception as err:
            raise _translated_error(
                "delete_recipe_failed",
                recipe=getattr(recipe, ATTR_NAME, recipe.id),
                error=err,
            ) from err

        if not call.return_response:
            return None

        return {
            "recipe_id": recipe.id,
            "recipe_name": getattr(recipe, ATTR_NAME, None),
        }

    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH,
        async_handle_refresh,
        schema=REFRESH_SERVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_RECIPES,
        async_handle_get_recipes,
        schema=GET_RECIPES_SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEARCH_RECIPES,
        async_handle_search_recipes,
        schema=SEARCH_RECIPES_SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_RECIPE,
        async_handle_get_recipe,
        schema=GET_RECIPE_SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_COLLECTIONS,
        async_handle_get_collections,
        schema=GET_COLLECTIONS_SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    for service in (
        SERVICE_ADD_RECIPE_TO_COLLECTION,
        SERVICE_REMOVE_RECIPE_FROM_COLLECTION,
    ):
        hass.services.async_register(
            DOMAIN,
            service,
            async_handle_recipe_collection,
            schema=RECIPE_COLLECTION_SERVICE_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ADD_RECIPE_TO_LIST,
        async_handle_add_recipe_to_list,
        schema=ADD_RECIPE_TO_LIST_SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CREATE_RECIPE,
        async_handle_create_recipe,
        schema=CREATE_RECIPE_SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_UPDATE_RECIPE,
        async_handle_update_recipe,
        schema=UPDATE_RECIPE_SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DELETE_RECIPE,
        async_handle_delete_recipe,
        schema=DELETE_RECIPE_SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )


async def _async_add_item(entity: AnyListTodoEntity, call: ServiceCall) -> ServiceResponse:
    """Bind adds with a response or UPC to one explicit entity so retries stay on it."""
    data = remove_entity_service_fields(call)
    if (call.return_response or ATTR_PRODUCT_UPC in data) and (
        cv.ensure_list(call.data.get(ATTR_ENTITY_ID)) != [entity.entity_id]
        or call.data.keys() - data.keys() != {ATTR_ENTITY_ID}
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="item_add_single_entity_id"
        )
    return await entity.async_add_item(**data, confirm_active=call.return_response)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Set up the AnyList integration."""
    _async_register_services(hass)
    optional_item_fields = {
        vol.Optional(ATTR_QUANTITY): cv.string,
        vol.Optional(ATTR_NOTES): cv.string,
        vol.Optional(ATTR_STORES): vol.All(vol.Any([cv.string], cv.string), cv.ensure_list),
        vol.Optional(ATTR_PRODUCT_UPC): vol.All(str, vol.Match(r"[0-9]*\Z")),
        vol.Exclusive(ATTR_CATEGORY, "category_selector"): cv.string,
        vol.Exclusive(ATTR_CATEGORY_ID, "category_selector"): cv.string,
        vol.Optional(ATTR_CATEGORY_SET_ID): cv.string,
    }
    optional_item_field_names = {marker.schema for marker in optional_item_fields}

    def omit_null_item_fields(data: dict[str, Any]) -> dict[str, Any]:
        """Drop optional nulls before field and category selector validation."""
        return {
            field: value
            for field, value in data.items()
            if value is not None or field not in optional_item_field_names
        }

    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_ADD_ITEM,
        entity_domain=Platform.TODO,
        schema=vol.All(
            dict,
            omit_null_item_fields,
            cv.make_entity_service_schema(
                {vol.Required(ATTR_NAME): cv.string, **optional_item_fields}
            ),
        ),
        func=_async_add_item,
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_UPDATE_ITEM,
        entity_domain=Platform.TODO,
        schema={vol.Required(ATTR_ITEM): cv.string, **optional_item_fields},
        func="async_update_item",
    )
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_GET_CATEGORIES,
        entity_domain=Platform.TODO,
        schema={
            vol.Optional(ATTR_CATEGORY_SET_ID): cv.string,
            vol.Optional(ATTR_INCLUDE_COUNTS, default=False): cv.boolean,
        },
        func="async_get_categories",
        supports_response=SupportsResponse.ONLY,
    )
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_GET_FAVOURITES,
        entity_domain=Platform.TODO,
        schema=None,
        func="async_get_favourites",
        supports_response=SupportsResponse.ONLY,
    )
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_CREATE_CATEGORY,
        entity_domain=Platform.TODO,
        schema={
            vol.Required(ATTR_NAME): cv.string,
            vol.Optional(ATTR_CATEGORY_SET_ID): cv.string,
        },
        func="async_create_category",
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_CREATE_STORE,
        entity_domain=Platform.TODO,
        schema={vol.Required(ATTR_NAME): cv.string},
        func="async_create_store",
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True


async def _async_update_listener(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> None:
    """Reload AnyList when options are changed."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old AnyList config entries."""
    _LOGGER.debug(
        "Migrating AnyList config entry from version %s.%s",
        entry.version,
        entry.minor_version,
    )

    if entry.version > 1:
        return False

    data = dict(entry.data)
    options = dict(entry.options)

    if entry.minor_version < 2:
        for key in (CONF_SELECTED_LISTS, CONF_MEAL_PLAN_CALENDAR):
            if key in data and key not in options:
                options[key] = data.pop(key)

        hass.config_entries.async_update_entry(
            entry,
            data=data,
            options=options,
            version=1,
            minor_version=2,
        )

    _LOGGER.debug("Migration to AnyList config entry version 1.2 successful")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up AnyList from a config entry."""
    email = entry.data[CONF_EMAIL]
    password = entry.data[CONF_PASSWORD]

    try:
        client, sync_store = await async_create_client(
            hass, email, password, account_id=entry.unique_id
        )
    except Exception as err:
        if _is_auth_error(err):
            raise ConfigEntryAuthFailed("AnyList authentication failed") from err

        if isinstance(err, AnyListError):
            raise ConfigEntryNotReady(f"Failed to connect to AnyList: {err}") from err

        raise ConfigEntryNotReady(f"Unexpected AnyList setup failure: {err}") from err

    icalendar_url = None
    if _entry_option(entry, CONF_MEAL_PLAN_CALENDAR, False):
        try:
            info = await async_call_with_timeout(
                hass,
                client.get_icalendar_info,
                timeout=ANYLIST_REQUEST_TIMEOUT,
            )
            if not info.enabled:
                info = await async_call_with_timeout(
                    hass,
                    client.enable_icalendar,
                    timeout=ANYLIST_REQUEST_TIMEOUT,
                )
            icalendar_url = info.url
            if icalendar_url:
                _LOGGER.debug("AnyList meal plan calendar URL retrieved")
            else:
                _LOGGER.warning("Failed to get iCalendar URL from AnyList")
        except Exception as err:
            _LOGGER.warning("Failed to get iCalendar URL: %s", err)

    async def async_update_data() -> dict[str, Any]:
        """Fetch data from AnyList."""
        return await _async_fetch_data(hass, client)

    poll_interval = get_poll_interval(entry)
    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=DOMAIN,
        update_method=async_update_data,
        update_interval=timedelta(seconds=poll_interval),
        always_update=True,
    )

    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = AnyListRuntimeData(
        client=client,
        coordinator=coordinator,
        icalendar_url=icalendar_url,
        sync_store=sync_store,
    )
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # Shopping list devices are reached through the account device.
    device_registry = dr.async_get(hass)
    device_info = account_device_info(entry)
    if isinstance(device_info, dict):
        # Before Home Assistant 2026.11, DeviceInfo was a TypedDict.
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id, **device_info
        )
    else:
        device_registry.async_get_or_create_from_info(
            config_entry_id=entry.entry_id, device_info=device_info
        )
    _async_remove_stale_devices(hass, entry, coordinator.data.get("lists", []))

    platforms = get_platforms(entry)
    await hass.config_entries.async_forward_entry_setups(entry, platforms)
    _LOGGER.debug(
        "AnyList polling enabled for config entry %s every %s seconds",
        entry.entry_id,
        poll_interval,
    )

    return True


def _list_id_from_device(entry: ConfigEntry, device: dr.DeviceEntry) -> str | None:
    """Return the shopping list ID a device stands for, if it is a list device."""
    prefix = f"{entry.entry_id}_"
    for domain, identifier in device.identifiers:
        if domain == DOMAIN and identifier.startswith(prefix):
            return identifier.removeprefix(prefix)
    return None


def _async_remove_stale_devices(
    hass: HomeAssistant, entry: ConfigEntry, lists: list[Any]
) -> None:
    """Remove devices of lists that were deselected or no longer exist."""
    selected_lists = selected_list_ids(entry)
    current_list_ids = {shopping_list.id for shopping_list in lists}
    device_registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        list_id = _list_id_from_device(entry, device)
        if list_id is None:
            continue
        deselected = bool(selected_lists) and list_id not in selected_lists
        # An empty response is not trusted as proof that every list was deleted.
        deleted = bool(current_list_ids) and list_id not in current_list_ids
        if deselected or deleted:
            device_registry.async_remove_device(device.id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Allow removing the device of a list that is no longer provided."""
    list_id = _list_id_from_device(entry, device)
    if list_id is None:
        return False

    runtime_data = getattr(entry, "runtime_data", None)
    lists = (
        (runtime_data.coordinator.data or {}).get("lists", [])
        if runtime_data is not None
        else []
    )
    selected_lists = selected_list_ids(entry)
    return not any(
        shopping_list.id == list_id
        and (not selected_lists or list_id in selected_lists)
        for shopping_list in lists
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    platforms = get_platforms(entry)
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, platforms):
        runtime = entry.runtime_data
        runtime.client.close()
        if runtime.sync_store is not None:
            state = await hass.async_add_executor_job(runtime.client.export_sync_state)
            await runtime.sync_store.async_save(state)
        entry.runtime_data = None

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove saved account data after the integration is deleted."""
    await async_remove_sync_store(hass, entry.data[CONF_EMAIL], account_id=entry.unique_id)
