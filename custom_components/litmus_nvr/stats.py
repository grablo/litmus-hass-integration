"""One /stats poller per NVR, shared by the stats sensors and the storage problem sensors (Litmus 2.9.0)."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import LitmusError
from .const import DOMAIN, STATS_INTERVAL_SECONDS
from .hub import LitmusHub

_LOGGER = logging.getLogger(__name__)


class LitmusStatsCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Reads /stats every 5 s — only while an entity that uses it is enabled (a coordinator polls only with listeners)."""

    def __init__(self, hass: HomeAssistant, entry: Any, hub: LitmusHub) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} stats",
            update_interval=timedelta(seconds=STATS_INTERVAL_SECONDS),
        )
        self.hub = hub

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            return await self.hub.client.stats()
        except LitmusError as err:
            raise UpdateFailed(str(err)) from err


async def async_stats_coordinator(hass: HomeAssistant, entry: Any, hub: LitmusHub) -> LitmusStatsCoordinator:
    """The entry's poller, refreshed once — the sensor and binary_sensor platforms set up concurrently and both ask for it; the
    second waits for the first refresh (otherwise it would see no data yet and leave its entities out)."""
    first = getattr(hub, "_stats_first", None)
    if first is None:
        coord = LitmusStatsCoordinator(hass, entry, hub)
        hub._stats_coordinator = coord
        first = hub._stats_first = hass.async_create_task(coord.async_refresh(), eager_start=False)
    await asyncio.shield(first)
    return hub._stats_coordinator
