"""The DTEK Grid Monitoring integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import callback
from homeassistant.core import CALLBACK_TYPE
from homeassistant.core import Event
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.event import async_track_state_change_event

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
from .const import DEFAULT_INITIAL_INTERVAL
from .const import DEFAULT_INTERVAL
from .const import DEFAULT_POWER_OFF_STATE
from .const import DEFAULT_RELAY_OFF_STATE
from .const import DEFAULT_SCHEDULE_MONITORING
from .const import RELAY_GRACE_PERIOD
from .client_registry import async_acquire_client
from .client_registry import async_release_client
from .coordinator import DtekOutageCoordinator
from .coordinator import DtekScheduleCoordinator
from .dtek import DtekClient
from .dtek import normalize_houses

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SENSOR]

_IGNORED_STATES = {STATE_UNAVAILABLE, STATE_UNKNOWN, None}


@dataclass
class DtekRuntimeData:
    """Runtime objects stored on the config entry."""

    client: DtekClient
    coordinator: DtekOutageCoordinator
    schedule_coordinator: DtekScheduleCoordinator | None
    source_entity: str
    power_off_state: str


type DtekConfigEntry = ConfigEntry[DtekRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: DtekConfigEntry) -> bool:
    """Set up DTEK Grid Monitoring from a config entry."""
    data = entry.data
    options = entry.options

    houses = normalize_houses(None, data.get(CONF_HOUSES) or [])
    base_url = data[CONF_BASE_URL]
    client = await async_acquire_client(hass, entry.entry_id, base_url)
    entry.async_on_unload(lambda: async_release_client(hass, entry.entry_id, base_url))

    coordinator = DtekOutageCoordinator(
        hass,
        entry.entry_id,
        client,
        name=data[CONF_NAME],
        city=data[CONF_CITY],
        street=data[CONF_STREET],
        houses=houses,
        initial_interval=options.get(CONF_INITIAL_INTERVAL, DEFAULT_INITIAL_INTERVAL),
        interval=options.get(CONF_INTERVAL, DEFAULT_INTERVAL),
    )

    schedule_coordinator: DtekScheduleCoordinator | None = None
    if options.get(CONF_SCHEDULE_MONITORING, DEFAULT_SCHEDULE_MONITORING):
        schedule_coordinator = DtekScheduleCoordinator(
            hass,
            entry.entry_id,
            client,
            name=data[CONF_NAME],
            city=data[CONF_CITY],
            street=data[CONF_STREET],
            houses=houses,
        )

    source_entity = data[CONF_SOURCE_ENTITY]
    power_off_state = data.get(CONF_POWER_OFF_STATE, DEFAULT_POWER_OFF_STATE)
    relay_entity: str | None = options.get(CONF_RELAY_ENTITY) or None
    relay_off_state = options.get(CONF_RELAY_OFF_STATE, DEFAULT_RELAY_OFF_STATE)

    entry.runtime_data = DtekRuntimeData(
        client=client,
        coordinator=coordinator,
        schedule_coordinator=schedule_coordinator,
        source_entity=source_entity,
        power_off_state=power_off_state,
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if schedule_coordinator is not None:
        entry.async_create_background_task(
            hass,
            schedule_coordinator.async_refresh(),
            f"{entry.entry_id}_schedule_first_refresh",
        )

    cancel_pending: CALLBACK_TYPE | None = None

    def _source_off() -> bool | None:
        state = hass.states.get(source_entity)
        if state is None or state.state in _IGNORED_STATES:
            return None
        return state.state == power_off_state

    def _relay_tripped() -> bool:
        if relay_entity is None:
            return False
        state = hass.states.get(relay_entity)
        return state is not None and state.state == relay_off_state

    @callback
    def _cancel_pending() -> None:
        nonlocal cancel_pending
        if cancel_pending is not None:
            cancel_pending()
            cancel_pending = None

    @callback
    def _evaluate(*_: object) -> None:
        _cancel_pending()
        source_off = _source_off()
        if source_off is None:
            return
        if source_off and not _relay_tripped():
            coordinator.start_monitoring()
        else:
            coordinator.stop_monitoring()

    @callback
    def _schedule_evaluation() -> None:
        nonlocal cancel_pending
        _cancel_pending()
        cancel_pending = async_call_later(hass, RELAY_GRACE_PERIOD, _evaluate)

    @callback
    def _handle_source_change(event: Event) -> None:
        new_state = event.data.get("new_state")
        if new_state is None or new_state.state in _IGNORED_STATES:
            return
        if relay_entity is not None and new_state.state == power_off_state:
            _schedule_evaluation()
        else:
            _evaluate()

    @callback
    def _handle_relay_change(event: Event) -> None:
        if _source_off():
            _schedule_evaluation()

    entry.async_on_unload(_cancel_pending)
    entry.async_on_unload(
        async_track_state_change_event(hass, source_entity, _handle_source_change)
    )
    if relay_entity is not None:
        entry.async_on_unload(
            async_track_state_change_event(hass, relay_entity, _handle_relay_change)
        )

    _evaluate()

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: DtekConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(hass: HomeAssistant, entry: DtekConfigEntry) -> None:
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
