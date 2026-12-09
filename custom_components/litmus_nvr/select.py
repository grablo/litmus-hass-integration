"""Place mode (Litmus NVR 2.11.0) and PTZ of ONVIF cameras (Litmus NVR 2.9.0) — Reolink's PTZ buttons and preset select, Frigate's `frigate.ptz`, UniFi `ptz_goto_preset`.

Made only for a camera whose NVR answers the PTZ route (2.9.0+) and says the camera can pan/tilt or zoom — an older NVR answers 404,
so nothing changes for it.
"""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LitmusConfigEntry
from .api import LitmusError
from .entity import async_prune_stale, LitmusCameraEntity, LitmusEntity, unique_id
from .hub import LitmusHub
from .ptz import async_ptz_caps


async def async_setup_entry(hass: HomeAssistant, entry: LitmusConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    hub = entry.runtime_data
    entities: list[SelectEntity] = [
        LitmusPtzPresetSelect(hub, cam_id, caps["presets"])
        for cam_id, caps in (await async_ptz_caps(hub)).items()
        if isinstance(caps.get("presets"), list) and caps["presets"]
    ]
    if hub.has_modes:
        entities.append(LitmusModeSelect(hub))
    async_add_entities(entities)
    async_prune_stale(hass, entry, "select", entities)   # the mode select once every mode is deleted (QA D-400 rule)


class LitmusModeSelect(LitmusEntity, SelectEntity):
    """The place mode (Litmus NVR 2.11.0) — like Abode's and SimpliSafe's alarm modes, but the modes are the user's own.

    Options are the mode names the NVR sends (the default mode's name is in the NVR's language). Picking one switches at once —
    the switch delay is for leaving from the app. Made only when the place has modes; the hub reloads when the first is made or
    the last is removed.
    """

    _attr_translation_key = "mode"

    def __init__(self, hub: LitmusHub) -> None:
        super().__init__(hub)
        self._attr_unique_id = unique_id(hub, "select", "mode")
        self._pending: str | None = None
        self._pending_from: object = None

    def _modes(self) -> list[tuple[str, str]]:
        """(id, name) in the NVR's order; a repeated name keeps the first (names are unique in Litmus, this only guards)."""
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for m in self.hub.device.get("modes") or []:
            if not isinstance(m, dict):
                continue
            name = str(m.get("name") or "")
            if name and name not in seen:
                seen.add(name)
                out.append((str(m.get("id") or ""), name))
        return out

    @property
    def options(self) -> list[str]:
        return [name for _, name in self._modes()]

    @property
    def current_option(self) -> str | None:
        cur = self.hub.device.get("mode")
        # The NVR pushes its state within a few seconds; show the picked mode until it does (the switches do the same).
        # Held only while the NVR still reports the mode it had when picked — if it moves anywhere (this pick, or the app at the
        # same moment), the NVR's value wins, so the pick can never stick.
        if self._pending is not None and cur == self._pending_from:
            return next((name for mid, name in self._modes() if mid == self._pending), None)
        self._pending = None
        return next((name for mid, name in self._modes() if mid == cur), None)

    async def async_select_option(self, option: str) -> None:
        mode_id = next((mid for mid, name in self._modes() if name == option), None)
        if mode_id is None:
            raise HomeAssistantError(f"Unknown mode: {option}")
        try:
            await self.hub.client.set_mode(mode_id)
        except LitmusError as err:
            raise HomeAssistantError(f"Mode change failed: {err}") from err
        if mode_id != self.hub.device.get("mode"):
            self._pending, self._pending_from = mode_id, self.hub.device.get("mode")
        self.async_write_ha_state()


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
