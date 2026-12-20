"""Per-camera sensors — last recognised face / plate (Frigate sensor_recognized_*, cleared after 60 s) and object counts (Frigate `<cam>_<obj>_count`).

Also Frigate's zone counts, the "all" count, and its stats sensors (diagnostic, off by default, polled every 5 s).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfInformation, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed

from . import LitmusConfigEntry
from .api import LitmusError
from .binary_sensor import all_presence, allowed_classes, enabled_classes
from .const import (
    ALL,
    DOMAIN,
    SIGNAL_IDENTITY,
    SIGNAL_LINE_COUNT,
    SIGNAL_PRESENCE,
    SIGNAL_STATE_VALUE,
    SIGNAL_ZONE_PRESENCE,
    STATS_INTERVAL_SECONDS,
    ZONE_CLASSES,
)
from .entity import async_prune_stale, LitmusCameraEntity, LitmusEntity, LitmusZoneEntity, unique_id
from .hub import LitmusHub
from .stats import LitmusStatsCoordinator, async_stats_coordinator

_LOGGER = logging.getLogger(__name__)

# Frigate's count unit ("objects") and fps unit.
UNIT_OBJECTS = "objects"
UNIT_FPS = "fps"
# Litmus has one detector (the object model); Frigate names the sensor after the detector.
DETECTOR = "object"


async def async_setup_entry(hass: HomeAssistant, entry: LitmusConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    hub = entry.runtime_data
    # Recognised face / plate only when this place recognises faces / vehicles (plates are read by vehicle recognition) — same rule as
    # the presence sensors: no entity for a feature that is off. An empty class list (older Litmus) means everything.
    # Litmus 2.8+ decides this per camera (the camera's `classes`), older NVRs per place.
    entities: list[SensorEntity] = []
    for cam in hub.cameras:
        allowed = allowed_classes(hub, cam)
        kinds = [k for k, cls in (("face", "face"), ("plate", "vehicle")) if allowed is None or cls in allowed]
        entities.extend(LitmusIdentitySensor(hub, cam["id"], kind) for kind in kinds)
    # Counts only for classes that have a count (sound has none) and that this camera detects — same rule as the presence sensors.
    for cam in hub.cameras:
        counted = enabled_classes(hub, ZONE_CLASSES, cam)
        entities.extend(LitmusCountSensor(hub, cam["id"], cls) for cls in counted)
        if counted:
            entities.append(LitmusAllCountSensor(hub, cam["id"], counted))
        for z in cam.get("zones") or []:
            if not isinstance(z, dict) or not z.get("name") or not counted:
                continue
            entities.extend(LitmusZoneCountSensor(hub, cam["id"], str(z["name"]), cls) for cls in counted)
            entities.append(LitmusZoneAllCountSensor(hub, cam["id"], str(z["name"]), counted))
    entities.extend(
        LitmusStateSensor(hub, cam["id"], str(s["id"]), str(s.get("name") or s["id"]))
        for cam in hub.cameras
        for s in cam.get("states") or []
        if isinstance(s, dict) and s.get("id")
    )
    # Litmus 2.13.0 — a count line's numbers for today, per target and direction (HA utility-meter shape: total since midnight).
    entities.extend(
        LitmusLineCountSensor(hub, cam["id"], str(ln["id"]), str(ln.get("name") or ln["id"]), cls, direction)
        for cam in hub.cameras
        for ln in cam.get("lines") or []
        if isinstance(ln, dict) and ln.get("id") and ln.get("count")
        for cls in ("person", "vehicle", "animal")
        if cls in (ln.get("targets") or [])
        for direction in ("in", "out")
    )
    entities.append(LitmusStatusSensor(hub))
    entities.extend(await _stats_entities(hass, entry, hub))
    async_add_entities(entities)
    async_prune_stale(hass, entry, "sensor", entities)   # QA D-400 — sensors of detection turned off on a camera


# ── counts ──


class LitmusIdentitySensor(LitmusCameraEntity, SensorEntity):
    """Recognised name (face) or plate (vehicle)."""

    def __init__(self, hub: LitmusHub, camera_id: str, kind: str) -> None:
        super().__init__(hub, camera_id)
        self.kind = kind
        self._attr_unique_id = unique_id(hub, f"recognized_{kind}", camera_id)
        self._attr_translation_key = f"recognized_{kind}"

    @property
    def native_value(self) -> str | None:
        return ((self.cam.get("identity") or {}).get(self.kind) or {}).get("value")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_IDENTITY.format(self.hub.entry.entry_id), self._identity)
        )

    @callback
    def _identity(self, camera_id: str, kind: str) -> None:
        if camera_id == self.camera_id and kind == self.kind:
            self.async_write_ha_state()


class LitmusStateSensor(LitmusCameraEntity, SensorEntity):
    """What a state detection sees now, in the user's own words (Frigate's classification sensor).

    An enum, so automations pick the state from a list. The NVR keeps the last state through a restart and sends None only
    while it does not know yet.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_icon = "mdi:tag-text"

    def __init__(self, hub: LitmusHub, camera_id: str, def_id: str, name: str) -> None:
        super().__init__(hub, camera_id)
        self.def_id = def_id
        self._attr_unique_id = unique_id(hub, "state", def_id)
        self._attr_name = name

    @property
    def _def(self) -> dict[str, Any]:
        return self.hub.state_def(self.camera_id, self.def_id) or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self._def)

    @property
    def options(self) -> list[str]:
        return [str(o) for o in self._def.get("options") or []]

    @property
    def native_value(self) -> str | None:
        value = self._def.get("value")
        return value if value in self.options else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_STATE_VALUE.format(self.hub.entry.entry_id), self._value)
        )

    @callback
    def _value(self, camera_id: str, def_id: str) -> None:
        if camera_id == self.camera_id and def_id == self.def_id:
            self.async_write_ha_state()


class LitmusLineCountSensor(LitmusCameraEntity, SensorEntity):
    """How many of one class crossed a count line in one direction today (Litmus 2.13.0; device time zone, back to 0 at midnight).

    state_class total with last_reset = that midnight: the count can also go down by one when the NVR takes back a crossing,
    which total_increasing would read as a meter reset.
    """

    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = UNIT_OBJECTS

    def __init__(self, hub: LitmusHub, camera_id: str, line_id: str, name: str, cls: str, direction: str) -> None:
        super().__init__(hub, camera_id)
        self.line_id = line_id
        self.cls = cls
        self.direction = direction
        self._attr_unique_id = unique_id(hub, "line_count", f"{camera_id}_{line_id}_{cls}_{direction}")
        self._attr_translation_key = f"line_{cls}_{direction}"
        self._attr_translation_placeholders = {"line": name}
        self._attr_icon = "mdi:arrow-right-bold-box" if direction == "in" else "mdi:arrow-left-bold-box"

    @property
    def _line(self) -> dict[str, Any]:
        return self.hub.line(self.camera_id, self.line_id) or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self._line)

    @property
    def native_value(self) -> int | None:
        v = (self._line.get(self.direction) or {}).get(self.cls)
        return int(v) if isinstance(v, (int, float)) else None

    @property
    def last_reset(self) -> datetime | None:
        day = self._line.get("day")
        return datetime.fromtimestamp(day / 1000, tz=timezone.utc) if isinstance(day, (int, float)) and day >= 0 else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_LINE_COUNT.format(self.hub.entry.entry_id), self._counted)
        )

    @callback
    def _counted(self, camera_id: str, line_id: str) -> None:
        if camera_id == self.camera_id and line_id == self.line_id:
            self.async_write_ha_state()


def _count(p: dict[str, Any]) -> int:
    return int(p.get("count") or 0) if p.get("on") else 0


class LitmusCountSensor(LitmusCameraEntity, SensorEntity):
    """How many people / vehicles / animals the camera sees right now (0 when none, held for the NVR's off delay)."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UNIT_OBJECTS

    def __init__(self, hub: LitmusHub, camera_id: str, cls: str) -> None:
        super().__init__(hub, camera_id)
        self.cls = cls
        self._attr_unique_id = unique_id(hub, "count", f"{camera_id}_{cls}")
        self._attr_translation_key = f"{cls}_count"

    @property
    def native_value(self) -> int:
        return _count((self.cam.get("presence") or {}).get(self.cls) or {})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_PRESENCE.format(self.hub.entry.entry_id), self._presence)
        )

    @callback
    def _presence(self, camera_id: str, cls: str) -> None:
        if camera_id == self.camera_id and cls == self.cls:
            self.async_write_ha_state()


class LitmusAllCountSensor(LitmusCameraEntity, SensorEntity):
    """People + vehicles + animals on a camera — Frigate's "All count"."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UNIT_OBJECTS
    _attr_translation_key = f"{ALL}_count"

    def __init__(self, hub: LitmusHub, camera_id: str, classes: list[str]) -> None:
        super().__init__(hub, camera_id)
        self.classes = classes
        self._attr_unique_id = unique_id(hub, "count", f"{camera_id}_{ALL}")

    @property
    def native_value(self) -> int:
        return all_presence(self.cam.get("presence") or {}, self.classes)[1]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_PRESENCE.format(self.hub.entry.entry_id), self._presence)
        )

    @callback
    def _presence(self, camera_id: str, cls: str) -> None:
        if camera_id == self.camera_id and cls in self.classes:
            self.async_write_ha_state()


class LitmusZoneCountSensor(LitmusZoneEntity, SensorEntity):
    """How many of one class are inside a detection zone (Frigate zone count)."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UNIT_OBJECTS

    def __init__(self, hub: LitmusHub, camera_id: str, zone: str, cls: str) -> None:
        super().__init__(hub, camera_id, zone)
        self.cls = cls
        self._attr_unique_id = unique_id(hub, "zone_count", f"{camera_id}_{zone}_{cls}")
        self._attr_translation_key = f"{cls}_count"

    @property
    def native_value(self) -> int:
        return _count((self.z.get("presence") or {}).get(self.cls) or {})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_ZONE_PRESENCE.format(self.hub.entry.entry_id), self._presence)
        )

    @callback
    def _presence(self, camera_id: str, zone: str, cls: str) -> None:
        if camera_id == self.camera_id and zone == self.zone and cls == self.cls:
            self.async_write_ha_state()


class LitmusZoneAllCountSensor(LitmusZoneEntity, SensorEntity):
    """Everything inside a detection zone."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UNIT_OBJECTS
    _attr_translation_key = f"{ALL}_count"

    def __init__(self, hub: LitmusHub, camera_id: str, zone: str, classes: list[str]) -> None:
        super().__init__(hub, camera_id, zone)
        self.classes = classes
        self._attr_unique_id = unique_id(hub, "zone_count", f"{camera_id}_{zone}_{ALL}")

    @property
    def native_value(self) -> int:
        return all_presence(self.z.get("presence") or {}, self.classes)[1]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_ZONE_PRESENCE.format(self.hub.entry.entry_id), self._presence)
        )

    @callback
    def _presence(self, camera_id: str, zone: str, cls: str) -> None:
        if camera_id == self.camera_id and zone == self.zone and cls in self.classes:
            self.async_write_ha_state()


# What the NVR is doing — so a restart to apply settings reads as "Applying settings", not as a broken device (cameras go unavailable while
# the detection pipeline restarts; the connection to the NVR stays up). NVR `device.status` (2.4.0, ExtApi deviceStatus).
STATUS_OPTIONS = ["running", "applying", "starting", "stopping", "stopped", "error"]


class LitmusStatusSensor(LitmusEntity, SensorEntity):
    """NVR status: running · applying settings · starting · stopping · stopped · error."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STATUS_OPTIONS
    _attr_translation_key = "status"

    def __init__(self, hub: LitmusHub) -> None:
        super().__init__(hub)
        self._attr_unique_id = unique_id(hub, "status", "controller")

    @property
    def native_value(self) -> str | None:
        status = self.hub.device.get("status")
        if status in STATUS_OPTIONS:
            return status
        # An NVR without the field (older 2.4 builds): running while its cameras are live, otherwise unknown.
        return "running" if self.hub.device.get("live") is True else None


# ── stats (Frigate FrigateStatsSensor family: diagnostic, disabled by default) ──


async def _stats_entities(hass: HomeAssistant, entry: LitmusConfigEntry, hub: LitmusHub) -> list[SensorEntity]:
    """No stats sensors for an NVR without /stats (Litmus before this 2.4.0 build answers 404) — nothing changes for it."""
    coordinator = await async_stats_coordinator(hass, entry, hub)
    if not coordinator.last_update_success or not isinstance(coordinator.data, dict):
        return []
    data = coordinator.data
    entities: list[SensorEntity] = [
        LitmusStatsSensor(coordinator, "uptime", ("service", "uptime"), UnitOfTime.SECONDS, SensorDeviceClass.DURATION),
        LitmusStatsSensor(coordinator, "cpu_usage", ("cpu_usages", "litmus", "cpu"), PERCENTAGE),
        LitmusStatsSensor(coordinator, "memory_usage", ("cpu_usages", "litmus", "mem"), PERCENTAGE),
        LitmusStatsSensor(
            coordinator,
            "inference_speed",
            ("detectors", DETECTOR, "inference_speed"),
            UnitOfTime.MILLISECONDS,
            SensorDeviceClass.DURATION,
        ),
    ]
    for gpu in (data.get("gpu_usages") or {}):
        entities.append(
            LitmusStatsSensor(
                coordinator, "gpu_load", ("gpu_usages", gpu, "gpu"), PERCENTAGE, key=gpu, placeholders={"gpu": gpu}
            )
        )
    for cam in hub.cameras:
        for field in ("camera_fps", "detection_fps"):
            entities.append(LitmusCameraStatsSensor(coordinator, cam["id"], field))
    # Litmus 2.9.0 — each storage folder's free space (on by default) and use (off by default), like UniFi Protect's storage sensors.
    # An older NVR sends no `service.storage` — no entity, nothing changes for it.
    storage = _dig(data, ("service", "storage"))
    if isinstance(storage, dict):
        paths = set(storage)
        for path in sorted(paths):
            entities.append(LitmusStorageSensor(coordinator, path, "storage_free"))
            entities.append(LitmusStorageSensor(coordinator, path, "storage_used"))
        # A folder removed in Litmus leaves its sensors behind — drop them (only now, with a successful /stats in hand).
        reg = er.async_get(hass)
        keep = {e.unique_id for e in entities if e.unique_id}
        for ent in er.async_entries_for_config_entry(reg, entry.entry_id):
            if ent.domain == "sensor" and ent.platform == DOMAIN and ":storage_folder:" in str(ent.unique_id) and ent.unique_id not in keep:
                reg.async_remove(ent.entity_id)

        # Folder added / removed / changed in Litmus while running — reload so the sensors follow (as hub.py does for cameras).
        @callback
        def _folders_changed() -> None:
            now = _dig(coordinator.data, ("service", "storage"))
            if coordinator.last_update_success and isinstance(now, dict) and set(now) != paths and not getattr(hub, "_storage_reload", False):
                hub._storage_reload = True
                hass.config_entries.async_schedule_reload(entry.entry_id)

        entry.async_on_unload(coordinator.async_add_listener(_folders_changed))
    return entities


def _number(raw: Any) -> float | None:
    """Frigate reads "12.3" and "35%" the same way (float(value.replace('%', '')))."""
    if raw is None:
        return None
    try:
        return round(float(str(raw).replace("%", "")), 2)
    except ValueError:
        return None


def _dig(data: Any, path: tuple[str, ...]) -> Any:
    for k in path:
        if not isinstance(data, dict):
            return None
        data = data.get(k)
    return data


class LitmusStatsSensor(CoordinatorEntity[LitmusStatsCoordinator], LitmusEntity, SensorEntity):
    """One number from /stats on the NVR device."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: LitmusStatsCoordinator,
        name: str,
        path: tuple[str, ...],
        unit: str,
        device_class: SensorDeviceClass | None = None,
        *,
        key: str = "",
        placeholders: dict[str, str] | None = None,
    ) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        LitmusEntity.__init__(self, coordinator.hub)
        self.path = path
        self._attr_unique_id = unique_id(coordinator.hub, "stats", f"{name}_{key}" if key else name)
        self._attr_translation_key = name
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        if placeholders:
            self._attr_translation_placeholders = placeholders

    @property
    def available(self) -> bool:
        return self.hub.available and self.coordinator.last_update_success

    @property
    def native_value(self) -> float | None:
        return _number(_dig(self.coordinator.data, self.path))


class LitmusCameraStatsSensor(CoordinatorEntity[LitmusStatsCoordinator], LitmusCameraEntity, SensorEntity):
    """Camera fps / detection fps on the camera device (Frigate CameraFpsSensor)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UNIT_FPS

    def __init__(self, coordinator: LitmusStatsCoordinator, camera_id: str, field: str) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        LitmusCameraEntity.__init__(self, coordinator.hub, camera_id)
        self.field = field
        self._attr_unique_id = unique_id(coordinator.hub, "stats", f"{camera_id}_{field}")
        self._attr_translation_key = field

    @property
    def available(self) -> bool:
        return LitmusCameraEntity.available.fget(self) and self.coordinator.last_update_success

    @property
    def native_value(self) -> float | None:
        # While the NVR is stopped the camera list in /stats is empty — no number rather than a false 0.
        return _number(_dig(self.coordinator.data, ("cameras", self.camera_id, self.field)))


class LitmusStorageSensor(CoordinatorEntity[LitmusStatsCoordinator], LitmusEntity, SensorEntity):
    """One storage folder (Litmus 2.9.0 `service.storage`): free space in GB, or how full it is in %."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: LitmusStatsCoordinator, path: str, kind: str) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        LitmusEntity.__init__(self, coordinator.hub)
        self.path = path
        self.kind = kind
        self._attr_unique_id = unique_id(coordinator.hub, "storage_folder", f"{kind}_{path}")
        self._attr_translation_key = kind
        self._attr_translation_placeholders = {"folder": path}
        if kind == "storage_free":
            self._attr_native_unit_of_measurement = UnitOfInformation.GIGABYTES
            self._attr_device_class = SensorDeviceClass.DATA_SIZE
            self._attr_suggested_display_precision = 1
        else:
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_entity_registry_enabled_default = False
            self._attr_suggested_display_precision = 0

    @property
    def available(self) -> bool:
        return self.hub.available and self.coordinator.last_update_success and isinstance(self._folder(), dict)

    def _folder(self) -> Any:
        return _dig(self.coordinator.data, ("service", "storage", self.path))

    @property
    def native_value(self) -> float | None:
        f = self._folder()
        if not isinstance(f, dict):
            return None
        try:
            if self.kind == "storage_free":
                return round(float(f["free"]) / 1024.0, 2)
            total = float(f["total"])
            return round(float(f["used"]) / total * 100.0, 1) if total > 0 else None
        except (KeyError, TypeError, ValueError):
            return None
