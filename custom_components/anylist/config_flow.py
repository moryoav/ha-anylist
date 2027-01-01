"""Config flow for AnyList integration."""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from . import get_poll_interval
from .category_catalog import category_sets
from .client import (
    AnyListAuthError,
    AnyListClient,
    AnyListHTTPError,
    ShoppingList,
    async_call_with_timeout,
)
from .const import (
    ANYLIST_DEFAULT_POLL_INTERVAL,
    ANYLIST_MAX_POLL_INTERVAL,
    ANYLIST_MIN_POLL_INTERVAL,
    ANYLIST_REQUEST_TIMEOUT,
    CONF_DASHBOARD_CATEGORY_SETS,
    CONF_MEAL_PLAN_CALENDAR,
    CONF_POLL_INTERVAL,
    CONF_SELECTED_LISTS,
    DOMAIN,
)
from .sync_storage import async_create_client

_LOGGER = logging.getLogger(__name__)

_CATEGORY_GROUPING_LIST = "category_grouping_list"
_CURRENT_GROUPING = "__current_grouping__"


class CannotConnect(Exception):
    """Error to indicate we cannot connect."""


class InvalidAuth(Exception):
    """Error to indicate there is invalid auth."""


def _credentials_schema(
    *,
    email: str | None = None,
) -> vol.Schema:
    """Return a credentials form schema."""
    email_key = (
        vol.Required(CONF_EMAIL, default=email)
        if email is not None
        else vol.Required(CONF_EMAIL)
    )
    return vol.Schema(
        {
            email_key: str,
            vol.Required(CONF_PASSWORD): str,
        }
    )


def _poll_interval_selector() -> vol.All:
    """Return the selector used for the polling interval option."""
    return vol.All(
        NumberSelector(
            NumberSelectorConfig(
                min=ANYLIST_MIN_POLL_INTERVAL,
                max=ANYLIST_MAX_POLL_INTERVAL,
                step=1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="seconds",
            )
        ),
        vol.Coerce(int),
    )


async def _async_validate_credentials(
    hass,
    email: str,
    password: str,
    *,
    account_id: str | None = None,
) -> tuple[str, AnyListClient, list[tuple[str, str]]]:
    """Validate credentials and return account information."""
    try:
        client, _ = await async_create_client(
            hass, email, password, account_id=account_id, persist_snapshots=False
        )
        lists = await async_call_with_timeout(
            hass,
            client.get_lists,
            timeout=ANYLIST_REQUEST_TIMEOUT,
        )
    except (AnyListAuthError, AnyListHTTPError) as err:
        if isinstance(err, AnyListHTTPError) and err.status not in {400, 401, 403}:
            raise CannotConnect from err
        raise InvalidAuth from err
    except Exception as err:
        raise CannotConnect from err

    return client.user_id(), client, [(lst.id, lst.name) for lst in lists]


def _entry_option(
    config_entry: config_entries.ConfigEntry,
    key: str,
    default: Any = None,
) -> Any:
    """Return an option value, falling back to legacy config entry data."""
    return config_entry.options.get(key, config_entry.data.get(key, default))


class AnyListConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for AnyList."""

    VERSION = 1
    MINOR_VERSION = 2

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._user_input: dict[str, Any] = {}
        self._available_lists: list[tuple[str, str]] = []  # (id, name) pairs

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            email = user_input[CONF_EMAIL]
            password = user_input[CONF_PASSWORD]

            try:
                user_id, _, self._available_lists = await _async_validate_credentials(
                    self.hass, email, password
                )
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except CannotConnect:
                errors["base"] = "cannot_connect"
            else:
                # Check if already configured
                await self.async_set_unique_id(user_id)
                self._abort_if_unique_id_configured()

                # Store for next steps
                self._user_input = user_input
                return await self.async_step_select_lists()

        return self.async_show_form(
            step_id="user",
            data_schema=_credentials_schema(),
            errors=errors,
        )

    async def async_step_reauth(
        self,
        entry_data: Mapping[str, Any],
    ) -> ConfigFlowResult:
        """Perform reauthentication after an authentication failure."""
        self._user_input = dict(entry_data)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Confirm and handle AnyList reauthentication."""
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()
        email = reauth_entry.data[CONF_EMAIL]

        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            try:
                user_id, _, _ = await _async_validate_credentials(
                    self.hass, email, password, account_id=reauth_entry.unique_id
                )
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except CannotConnect:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(user_id)
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data_updates={CONF_PASSWORD: password},
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            errors=errors,
        )

    async def async_step_reconfigure(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Reconfigure AnyList account credentials."""
        errors: dict[str, str] = {}
        reconfigure_entry = self._get_reconfigure_entry()

        if user_input is not None:
            email = user_input[CONF_EMAIL]
            password = user_input[CONF_PASSWORD]
            try:
                user_id, _, _ = await _async_validate_credentials(
                    self.hass, email, password, account_id=reconfigure_entry.unique_id
                )
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except CannotConnect:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(user_id)
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    data_updates={
                        CONF_EMAIL: email,
                        CONF_PASSWORD: password,
                    },
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_credentials_schema(email=reconfigure_entry.data[CONF_EMAIL]),
            errors=errors,
        )

    async def async_step_select_lists(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the list selection step."""
        if user_input is not None:
            # Store selected lists and continue to options
            self._user_input[CONF_SELECTED_LISTS] = user_input.get(CONF_SELECTED_LISTS, [])
            return await self.async_step_options()

        # Build list options
        list_options: list[SelectOptionDict] = [
            SelectOptionDict(value=list_id, label=list_name)
            for list_id, list_name in self._available_lists
        ]

        # Default to all lists selected
        default_selected = [list_id for list_id, _ in self._available_lists]

        return self.async_show_form(
            step_id="select_lists",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SELECTED_LISTS,
                        default=default_selected,
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=list_options,
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    async def async_step_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the options step."""
        if user_input is not None:
            return self.async_create_entry(
                title=self._user_input[CONF_EMAIL],
                data={
                    CONF_EMAIL: self._user_input[CONF_EMAIL],
                    CONF_PASSWORD: self._user_input[CONF_PASSWORD],
                },
                options={
                    CONF_SELECTED_LISTS: self._user_input.get(CONF_SELECTED_LISTS, []),
                    **user_input,
                },
            )

        return self.async_show_form(
            step_id="options",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_MEAL_PLAN_CALENDAR, default=False): bool,
                    vol.Optional(
                        CONF_POLL_INTERVAL,
                        default=ANYLIST_DEFAULT_POLL_INTERVAL,
                    ): _poll_interval_selector(),
                }
            ),
        )

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Get the options flow for this handler."""
        return AnyListOptionsFlowHandler()


class AnyListOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle AnyList options."""

    def __init__(self) -> None:
        """Initialize options flow."""
        self._grouping_lists: dict[str, ShoppingList] = {}
        self._grouping_list: ShoppingList
        self._pending_options: dict[str, Any] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            options = dict(user_input)
            if list_id := options.pop(_CATEGORY_GROUPING_LIST, None):
                self._grouping_list = self._grouping_lists[list_id]
                self._pending_options = options
                return await self.async_step_category_grouping()
            return self._save_options(options)

        lists: list[ShoppingList] = []
        runtime_data = getattr(self.config_entry, "runtime_data", None)
        if runtime_data is not None:
            try:
                lists = await async_call_with_timeout(
                    self.hass,
                    runtime_data.client.get_lists,
                    timeout=ANYLIST_REQUEST_TIMEOUT,
                )
            except Exception as err:
                _LOGGER.warning("Failed to fetch AnyList lists for options: %s", err)

        list_options: list[SelectOptionDict] = [
            SelectOptionDict(value=shopping_list.id, label=shopping_list.name)
            for shopping_list in lists
        ]

        # Get current selections
        current_selected = _entry_option(self.config_entry, CONF_SELECTED_LISTS, [])
        # If no lists were previously selected, default to all
        if not current_selected and lists:
            current_selected = [shopping_list.id for shopping_list in lists]

        schema_dict: dict[Any, Any] = {}

        # Only show list selector if we have lists
        if list_options:
            schema_dict[vol.Required(CONF_SELECTED_LISTS, default=current_selected)] = (
                SelectSelector(
                    SelectSelectorConfig(
                        options=list_options,
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                )
            )

        schema_dict[vol.Optional(
            CONF_MEAL_PLAN_CALENDAR,
            default=_entry_option(self.config_entry, CONF_MEAL_PLAN_CALENDAR, False),
        )] = bool

        schema_dict[vol.Optional(
            CONF_POLL_INTERVAL,
            default=get_poll_interval(self.config_entry),
        )] = _poll_interval_selector()

        configured_grouping = self.config_entry.options.get(
            CONF_DASHBOARD_CATEGORY_SETS, {}
        )
        self._grouping_lists = {
            shopping_list.id: shopping_list
            for shopping_list in lists
            if shopping_list.id in configured_grouping
            or len(category_sets(shopping_list)) > 1
        }
        if self._grouping_lists:
            schema_dict[vol.Optional(_CATEGORY_GROUPING_LIST)] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        option
                        for option in list_options
                        if option["value"] in self._grouping_lists
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema_dict),
        )

    async def async_step_category_grouping(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the category set to display for one shopping list."""
        shopping_list = self._grouping_list
        grouping = dict(self.config_entry.options.get(CONF_DASHBOARD_CATEGORY_SETS, {}))
        if user_input is not None:
            category_set_id = user_input["category_set"]
            if category_set_id == _CURRENT_GROUPING:
                grouping.pop(shopping_list.id, None)
            else:
                grouping[shopping_list.id] = category_set_id
            return self._save_options({
                **self._pending_options,
                CONF_DASHBOARD_CATEGORY_SETS: grouping,
            })

        sets = category_sets(shopping_list)
        current_grouping_label = "Current grouping"
        names = Counter(category_set["name"] for category_set in sets)
        names[current_grouping_label] += 1
        choices = [
            SelectOptionDict(value=_CURRENT_GROUPING, label=current_grouping_label)
        ]
        for category_set in sets:
            category_set_id = category_set["id"]
            name = category_set["name"]
            label = name or category_set_id
            if name and names[name] > 1:
                label = f"{name} ({category_set_id})"
            choices.append(SelectOptionDict(value=category_set_id, label=label))

        current = grouping.get(shopping_list.id)
        if current not in {choice["value"] for choice in choices}:
            current = _CURRENT_GROUPING
        return self.async_show_form(
            step_id="category_grouping",
            description_placeholders={"list_name": shopping_list.name},
            data_schema=vol.Schema({
                vol.Required("category_set", default=current): SelectSelector(
                    SelectSelectorConfig(
                        options=choices, mode=SelectSelectorMode.DROPDOWN
                    )
                ),
            }),
        )

    def _save_options(self, options: dict[str, Any]) -> ConfigFlowResult:
        """Save the form values alongside options that the form did not edit."""
        updated = {**self.config_entry.options, **options}
        if CONF_SELECTED_LISTS not in updated:
            selected_lists = _entry_option(self.config_entry, CONF_SELECTED_LISTS)
            if selected_lists is not None:
                updated[CONF_SELECTED_LISTS] = selected_lists
        return self.async_create_entry(title="", data=updated)
