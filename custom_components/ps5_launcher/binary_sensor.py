"""Readiness sensors for the active AI app and legacy PS5LM automations."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import PS5ConfigEntry
from .entity import PS5Entity


async def async_setup_entry(hass: HomeAssistant, entry: PS5ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator = entry.runtime_data.coordinator
    entities: list[BinarySensorEntity] = [PS5ActiveModelReady(coordinator)]
    if coordinator.client.ready_url:
        entities.append(PS5AppReady(coordinator))
    async_add_entities(entities)


class PS5ActiveModelReady(PS5Entity, BinarySensorEntity):
    """Report readiness of the currently running AI app."""

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "active_model_ready", "Active model ready")

    @property
    def is_on(self) -> bool:
        active = (self.coordinator.data or {}).get("active_app")
        return bool(active and active.model_ready)


class PS5AppReady(PS5Entity, BinarySensorEntity):
    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "app_ready", "Model ready")

    @property
    def is_on(self) -> bool:
        data = self.coordinator.data or {}
        # A fleet worker answers on its RPC port but has no model: this stays off for it, because automations read it
        # as "the model API can be used, and may be closed when the job is done" (the idle rest mode, a job stop).
        return bool(data.get("app_ready")) and not data.get("worker")
