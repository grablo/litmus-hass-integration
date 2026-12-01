"""PTZ capability of each camera, asked once per setup and shared by the button and select platforms (Litmus NVR 2.8.2)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .api import LitmusError
from .hub import LitmusHub

_LOGGER = logging.getLogger(__name__)


async def async_ptz_caps(hub: LitmusHub) -> dict[str, dict[str, Any]]:
    """{camera_id: {pan, zoom, home, presets}} for cameras that move — asked in parallel, once (both platforms wait for the same answer)."""
    task = getattr(hub, "_ptz_caps", None)
    if task is None:
        async def ask() -> dict[str, dict[str, Any]]:
            async def one(cam_id: str) -> tuple[str, dict[str, Any] | None]:
                try:
                    return cam_id, await hub.client.ptz_info(cam_id)
                except LitmusError as err:
                    _LOGGER.debug("PTZ of %s not known: %s", cam_id, err)
                    return cam_id, None
            found = await asyncio.gather(*(one(c["id"]) for c in hub.cameras if c.get("id")))
            return {
                cid: info for cid, info in found
                if isinstance(info, dict) and info.get("status") == "OK" and (info.get("pan") or info.get("zoom"))
            }
        task = hub._ptz_caps = asyncio.ensure_future(ask())
    return await asyncio.shield(task)
