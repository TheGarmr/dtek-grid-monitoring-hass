"""Button for DTEK Grid Monitoring."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DtekConfigEntry
from . import DtekRuntimeData
from .coordinator import DtekOutageCoordinator
from .entity import DtekBaseEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DtekConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the retry button."""
    async_add_entities([DtekRetryButton(entry.runtime_data)])


class DtekRetryButton(DtekBaseEntity[DtekOutageCoordinator], ButtonEntity):
    """End the pause after HTTP 403 and ask DTEK again right away."""

    _attr_translation_key = "retry_now"
    _attr_icon = "mdi:refresh"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, runtime: DtekRuntimeData) -> None:
        """Initialize the retry button."""
        super().__init__(runtime.coordinator, "retry_now")
        self._runtime = runtime

    async def async_press(self) -> None:
        """End the pause and refresh the coordinators that are active."""
        runtime = self._runtime
        runtime.client.resume()
        await runtime.coordinator.async_refresh()
        if runtime.schedule_coordinator is not None:
            await runtime.schedule_coordinator.async_refresh()
