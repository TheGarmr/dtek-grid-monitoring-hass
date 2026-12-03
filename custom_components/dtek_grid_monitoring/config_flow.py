"""Config flow for DTEK Grid Monitoring."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.config_entries import ConfigFlow
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.config_entries import OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import EntitySelector
from homeassistant.helpers.selector import EntitySelectorConfig
from homeassistant.helpers.selector import NumberSelector
from homeassistant.helpers.selector import NumberSelectorConfig
from homeassistant.helpers.selector import NumberSelectorMode
from homeassistant.helpers.selector import TextSelector

from .const import CONF_BASE_URL
from .const import CONF_CITY
from .const import CONF_HOUSES
from .const import CONF_INITIAL_INTERVAL
from .const import CONF_INTERVAL
from .const import CONF_NAME
from .const import CONF_POWER_OFF_STATE
from .const import CONF_RELAY_ENTITY
from .const import CONF_RELAY_OFF_STATE
from .const import CONF_SCHEDULE_MONITORING
from .const import CONF_SOURCE_ENTITY
from .const import CONF_STREET
from .const import DEFAULT_BASE_URL
from .const import DEFAULT_INITIAL_INTERVAL
from .const import DEFAULT_INTERVAL
from .const import DEFAULT_POWER_OFF_STATE
from .const import DEFAULT_RELAY_OFF_STATE
from .const import DEFAULT_SCHEDULE_MONITORING
from .const import DEFAULT_SOURCE_ENTITY
from .const import DOMAIN
from .dtek import DtekClient
from .dtek import DtekCookieJar
from .dtek import DtekError

_LOGGER = logging.getLogger(__name__)


def _parse_houses(raw: str) -> list[str]:
    """Split a comma-separated house string into a clean list."""
    return [h.strip() for h in raw.split(",") if h.strip()]


def _relay_fields(defaults: dict[str, Any]) -> dict[Any, Any]:
    """Build the optional voltage-relay fields pre-filled with defaults."""
    return {
        vol.Optional(
            CONF_RELAY_ENTITY,
            description={"suggested_value": defaults.get(CONF_RELAY_ENTITY)},
        ): EntitySelector(
            EntitySelectorConfig(domain=["switch", "binary_sensor", "input_boolean"])
        ),
        vol.Required(
            CONF_RELAY_OFF_STATE,
            default=defaults.get(CONF_RELAY_OFF_STATE, DEFAULT_RELAY_OFF_STATE),
        ): str,
    }


def _relay_options(user_input: dict[str, Any]) -> dict[str, Any]:
    """Extract the voltage-relay options from submitted form data."""
    relay_entity = user_input.get(CONF_RELAY_ENTITY)
    if not relay_entity:
        return {}
    return {
        CONF_RELAY_ENTITY: relay_entity,
        CONF_RELAY_OFF_STATE: user_input[CONF_RELAY_OFF_STATE].strip(),
    }


def _schedule_fields(defaults: dict[str, Any]) -> dict[Any, Any]:
    """Build the schedule-monitoring toggle pre-filled with defaults."""
    return {
        vol.Required(
            CONF_SCHEDULE_MONITORING,
            default=defaults.get(CONF_SCHEDULE_MONITORING, DEFAULT_SCHEDULE_MONITORING),
        ): bool,
    }


def _schedule_options(user_input: dict[str, Any]) -> dict[str, Any]:
    """Extract the schedule-monitoring option from submitted form data."""
    return {CONF_SCHEDULE_MONITORING: bool(user_input[CONF_SCHEDULE_MONITORING])}


def _user_schema(defaults: dict[str, Any]) -> vol.Schema:
    """Build the user-step schema pre-filled with defaults."""
    return vol.Schema(
        {
            vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "")): str,
            vol.Required(
                CONF_BASE_URL, default=defaults.get(CONF_BASE_URL, DEFAULT_BASE_URL)
            ): str,
            vol.Required(CONF_CITY, default=defaults.get(CONF_CITY, "")): str,
            vol.Required(CONF_STREET, default=defaults.get(CONF_STREET, "")): str,
            vol.Required(
                CONF_HOUSES, default=defaults.get(CONF_HOUSES, "")
            ): TextSelector(),
            vol.Required(
                CONF_SOURCE_ENTITY,
                default=defaults.get(CONF_SOURCE_ENTITY, DEFAULT_SOURCE_ENTITY),
            ): EntitySelector(
                EntitySelectorConfig(
                    domain=["binary_sensor", "sensor", "input_boolean"]
                )
            ),
            vol.Required(
                CONF_POWER_OFF_STATE,
                default=defaults.get(CONF_POWER_OFF_STATE, DEFAULT_POWER_OFF_STATE),
            ): str,
            **_relay_fields(defaults),
            **_schedule_fields(defaults),
        }
    )


class DtekConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for DTEK Grid Monitoring."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial configuration step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            houses = _parse_houses(user_input[CONF_HOUSES])
            if not houses:
                errors[CONF_HOUSES] = "no_houses"
            else:
                validation_error = await self._async_validate_address(
                    user_input[CONF_BASE_URL],
                    user_input[CONF_CITY],
                    user_input[CONF_STREET],
                )
                if validation_error:
                    errors["base"] = validation_error

            if not errors:
                await self.async_set_unique_id(
                    f"{user_input[CONF_CITY]}|{user_input[CONF_STREET]}|"
                    f"{','.join(houses)}|{user_input[CONF_SOURCE_ENTITY]}"
                )
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data={
                        CONF_NAME: user_input[CONF_NAME],
                        CONF_BASE_URL: user_input[CONF_BASE_URL].strip(),
                        CONF_CITY: user_input[CONF_CITY].strip(),
                        CONF_STREET: user_input[CONF_STREET].strip(),
                        CONF_HOUSES: houses,
                        CONF_SOURCE_ENTITY: user_input[CONF_SOURCE_ENTITY],
                        CONF_POWER_OFF_STATE: user_input[CONF_POWER_OFF_STATE].strip(),
                    },
                    options={
                        **_relay_options(user_input),
                        **_schedule_options(user_input),
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=_user_schema(user_input or {}),
            errors=errors,
        )

    async def _async_validate_address(
        self, base_url: str, city: str, street: str
    ) -> str | None:
        """Return an error key if DTEK cannot be reached for the address."""
        session = async_create_clientsession(
            self.hass, auto_cleanup=False, cookie_jar=DtekCookieJar()
        )
        client = DtekClient(session, base_url.strip())
        try:
            await client.async_get_info(city.strip(), street.strip())
        except DtekError as err:
            _LOGGER.debug("Address validation failed: %s", err)
            return "cannot_connect"
        finally:
            await session.close()
        return None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow handler."""
        return DtekOptionsFlow()


class DtekOptionsFlow(OptionsFlow):
    """Handle DTEK options (polling intervals, voltage relay)."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the polling interval and voltage relay options."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_INITIAL_INTERVAL: int(user_input[CONF_INITIAL_INTERVAL]),
                    CONF_INTERVAL: int(user_input[CONF_INTERVAL]),
                    **_relay_options(user_input),
                    **_schedule_options(user_input),
                }
            )

        options = self.config_entry.options
        interval_selector = NumberSelector(
            NumberSelectorConfig(min=1, max=120, step=1, mode=NumberSelectorMode.BOX)
        )
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_INITIAL_INTERVAL,
                    default=options.get(
                        CONF_INITIAL_INTERVAL, DEFAULT_INITIAL_INTERVAL
                    ),
                ): interval_selector,
                vol.Required(
                    CONF_INTERVAL,
                    default=options.get(CONF_INTERVAL, DEFAULT_INTERVAL),
                ): interval_selector,
                **_relay_fields(options),
                **_schedule_fields(options),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
