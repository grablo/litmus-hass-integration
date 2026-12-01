"""PTZ of ONVIF cameras (Litmus NVR 2.8.2) — Reolink's PTZ buttons and preset select, Frigate's `frigate.ptz`, UniFi `ptz_goto_preset`.

Made only for a camera whose NVR answers the PTZ route (2.8.2+) and says the camera can pan/tilt or zoom — an older NVR answers 404,
so nothing changes for it.
"""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LitmusConfigEntry
from .api import LitmusError
from .entity import LitmusCameraEntity, unique_id
from .hub import LitmusHub
from .ptz import async_ptz_caps


async def async_setup_entry(hass: HomeAssistant, entry: LitmusConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    hub = entry.runtime_data
    async_add_entities(
        LitmusPtzPresetSelect(hub, cam_id, caps["presets"])
        for cam_id, caps in (await async_ptz_caps(hub)).items()
        if isinstance(caps.get("presets"), list) and caps["presets"]
    )


class LitmusPtzPresetSelect(LitmusCameraEntity, SelectEntity):
    """Go to a camera preset (Reolink `select.<camera>_ptz_preset`). Shows no current preset — the camera may have moved since."""

    _attr_translation_key = "ptz_preset"
    _attr_current_option = None

    def __init__(self, hub: LitmusHub, camera_id: str, presets: list[dict]) -> None:
        super().__init__(hub, camera_id)
        self._attr_unique_id = unique_id(hub, "ptz", f"{camera_id}_preset")
        # names can repeat on some cameras (ONVIF lets the device choose) — the option shown is the name, the first token wins
        self._token: dict[str, str] = {}
        for p in presets:
            name = str(p.get("name") or p.get("token") or "")
            if name and name not in self._token and p.get("token"):
                self._token[name] = str(p["token"])
        self._attr_options = list(self._token)

    async def async_select_option(self, option: str) -> None:
        token = self._token.get(option)
        if token is None:
            raise HomeAssistantError(f"Unknown preset: {option}")
        try:
            await self.hub.client.ptz(self.camera_id, "preset", preset=token)
        except LitmusError as err:
            raise HomeAssistantError(f"PTZ preset failed: {err}") from err
