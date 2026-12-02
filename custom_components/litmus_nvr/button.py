"""PTZ of ONVIF cameras (Litmus NVR 2.9.0) — Reolink's PTZ buttons and preset select, Frigate's `frigate.ptz`, UniFi `ptz_goto_preset`.

Made only for a camera whose NVR answers the PTZ route (2.9.0+) and says the camera can pan/tilt or zoom — an older NVR answers 404,
so nothing changes for it.
"""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LitmusConfigEntry
from .api import LitmusError
from .entity import LitmusCameraEntity, unique_id
from .hub import LitmusHub
from .ptz import async_ptz_caps

# key → (pan, tilt, zoom) one step; ONVIF velocity space -1..1 (the NVR's on-screen buttons use 0.5)
MOVES: dict[str, tuple[float, float, float]] = {
    "ptz_left": (-0.5, 0.0, 0.0),
    "ptz_right": (0.5, 0.0, 0.0),
    "ptz_up": (0.0, 0.5, 0.0),
    "ptz_down": (0.0, -0.5, 0.0),
    "ptz_zoom_in": (0.0, 0.0, 0.5),
    "ptz_zoom_out": (0.0, 0.0, -0.5),
}


async def async_setup_entry(hass: HomeAssistant, entry: LitmusConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    hub = entry.runtime_data
    entities: list[ButtonEntity] = []
    for cam_id, caps in (await async_ptz_caps(hub)).items():
        for key, vec in MOVES.items():
            if (vec[2] and caps.get("zoom")) or (not vec[2] and caps.get("pan")):
                entities.append(LitmusPtzButton(hub, cam_id, key, vec))
        if caps.get("home"):
            entities.append(LitmusPtzButton(hub, cam_id, "ptz_home", None))
        entities.append(LitmusPtzButton(hub, cam_id, "ptz_stop", None))
    async_add_entities(entities)


class LitmusPtzButton(LitmusCameraEntity, ButtonEntity):
    """One PTZ step (moves 0.5 s, then the NVR stops it), stop, or go home."""

    def __init__(self, hub: LitmusHub, camera_id: str, key: str, vec: tuple[float, float, float] | None) -> None:
        super().__init__(hub, camera_id)
        self.key = key
        self.vec = vec
        self._attr_translation_key = key
        self._attr_unique_id = unique_id(hub, "ptz", f"{camera_id}_{key}")

    async def async_press(self) -> None:
        try:
            if self.vec:
                await self.hub.client.ptz(self.camera_id, "move", pan=self.vec[0], tilt=self.vec[1], zoom=self.vec[2])
            elif self.key == "ptz_home":
                await self.hub.client.ptz(self.camera_id, "home")
            else:
                await self.hub.client.ptz(self.camera_id, "stop")
        except LitmusError as err:
            raise HomeAssistantError(f"PTZ failed: {err}") from err
