"""Alert snapshot and clip proxy for phone notifications (Frigate's NotificationsProxyView serves the same files).

Both views need a Home Assistant login. The event entity hands out their paths signed with `async_sign_path` (7 days),
so a phone notification still loads them without an authorization header. The NVR is called with the integration's token.
"""

from __future__ import annotations

import re

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .api import LitmusError
from .const import DOMAIN

_EVENT_ID = re.compile(r"[0-9]{1,16}-[0-9a-f]{8}")   # HomeHub: "<epochMs>-<8hex>"


class LitmusNotificationView(HomeAssistantView):
    """GET /api/litmus_nvr/notifications/{entry_id}/events/{event_id}/snapshot.jpg — HA login or a signed path."""

    url = "/api/litmus_nvr/notifications/{entry_id}/events/{event_id}/snapshot.jpg"
    name = "api:litmus_nvr:notification_snapshot"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str, event_id: str) -> web.Response:
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or not hasattr(entry, "runtime_data"):
            return web.Response(status=404)
        if not _EVENT_ID.fullmatch(event_id):
            return web.Response(status=404)
        try:
            status, body = await entry.runtime_data.client.event_snapshot(f"events/{event_id}/snapshot.jpg")
        except LitmusError:
            return web.Response(status=502)
        if status != 200:
            return web.Response(status=status if status in (403, 404) else 502)
        return web.Response(body=body, content_type="image/jpeg", headers={"Cache-Control": "private, max-age=600"})


async def _stream(request: web.Request, upstream, cache: str) -> web.StreamResponse:
    """Pass an mp4 through with its Range headers (the player seeks)."""
    headers = {
        k: upstream.headers[k]
        for k in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges")
        if k in upstream.headers
    }
    headers["Cache-Control"] = cache
    resp = web.StreamResponse(status=upstream.status, headers=headers)
    await resp.prepare(request)
    if request.method != "HEAD":
        async for chunk in upstream.content.iter_chunked(256 * 1024):
            await resp.write(chunk)
    await resp.write_eof()
    return resp


class LitmusNotificationClipView(HomeAssistantView):
    """GET /api/litmus_nvr/notifications/{entry_id}/events/{event_id}/clip.mp4 — the alert's recording (Frigate
    notifications/<id>/clip.mp4). HA login or a signed path, like the snapshot. 404 while the NVR has nothing recorded yet.
    """

    url = "/api/litmus_nvr/notifications/{entry_id}/events/{event_id}/clip.mp4"
    name = "api:litmus_nvr:notification_clip"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def head(self, request: web.Request, entry_id: str, event_id: str) -> web.StreamResponse:
        return await self.get(request, entry_id, event_id)

    async def get(self, request: web.Request, entry_id: str, event_id: str) -> web.StreamResponse:
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or getattr(entry, "runtime_data", None) is None:
            return web.Response(status=404)
        if not _EVENT_ID.fullmatch(event_id):
            return web.Response(status=404)
        try:
            upstream = await entry.runtime_data.client.open_event_clip(event_id, request.headers.get("Range"))
        except LitmusError:
            return web.Response(status=502)
        async with upstream:
            if upstream.status not in (200, 206):
                return web.Response(status=upstream.status if upstream.status in (403, 404, 416) else 502)
            return await _stream(request, upstream, "private, max-age=600")


_REC_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}~[A-Za-z0-9_-]{1,64}~[0-9]{1,16}(\.[0-9]{1,6})?")   # ExtApi recordingId


class LitmusRecordingView(HomeAssistantView):
    """GET /api/litmus_nvr/{entry_id}/recordings/{recording_id}/video.mp4 — HA login (or a signed path from media_source).

    Streams the NVR's mp4 with Range passed through, so the Media panel player can seek (Frigate proxies its clips the same way).
    """

    url = "/api/litmus_nvr/{entry_id}/recordings/{recording_id}/video.mp4"
    name = "api:litmus_nvr:recording"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @staticmethod
    def path_for(entry_id: str, recording_id: str) -> str:
        return f"/api/litmus_nvr/{entry_id}/recordings/{recording_id}/video.mp4"

    async def head(self, request: web.Request, entry_id: str, recording_id: str) -> web.StreamResponse:
        # some players ask HEAD first (HA registers only the methods a view defines — HEAD was 405); the clip view does the same
        return await self.get(request, entry_id, recording_id)

    async def get(self, request: web.Request, entry_id: str, recording_id: str) -> web.StreamResponse:
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or getattr(entry, "runtime_data", None) is None:
            return web.Response(status=404)
        if not _REC_ID.fullmatch(recording_id):
            return web.Response(status=404)
        try:
            upstream = await entry.runtime_data.client.open_recording(recording_id, request.headers.get("Range"))
        except LitmusError:
            return web.Response(status=502)
        async with upstream:
            if upstream.status not in (200, 206):
                return web.Response(status=upstream.status if upstream.status in (404, 416) else 502)
            return await _stream(request, upstream, "private, max-age=3600")


_THUMB_KEYS = {"kind", "var", "t", "off", "box"}
_THUMB_VAL = re.compile(r"[A-Za-z0-9_.,:-]{1,128}")


class LitmusThumbView(HomeAssistantView):
    """GET /api/litmus_nvr/{entry_id}/thumb.jpg?kind=&var=&t=&off=&box= — card photos in the Media panel (HA login or signed path,
    like Frigate's ThumbnailsProxyView). Only the five keys the NVR issues are forwarded."""

    url = "/api/litmus_nvr/{entry_id}/thumb.jpg"
    name = "api:litmus_nvr:thumb"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str) -> web.Response:
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or getattr(entry, "runtime_data", None) is None:
            return web.Response(status=404)
        q = {k: v for k, v in request.query.items() if k in _THUMB_KEYS}
        if set(q) != _THUMB_KEYS or not all(_THUMB_VAL.fullmatch(v) for v in q.values()):
            return web.Response(status=404)
        from urllib.parse import urlencode
        try:
            body = await entry.runtime_data.client.card_thumb(urlencode(q))
        except LitmusError:
            return web.Response(status=502)
        if not body:
            return web.Response(status=404)
        # QA D-436 — always square. The Media panel draws thumbnails into square tiles and, for VIDEO rows, crops them (`cover`), so a
        # person (1:2), a wide vehicle or a face crop lost its edges. A square picture is never cropped, whatever the row or the kind.
        padded = await self.hass.async_add_executor_job(_pad_square, body)
        if padded:
            return web.Response(body=padded, content_type="image/png", headers={"Cache-Control": "private, max-age=86400"})
        return web.Response(body=body, content_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


_INCIDENT_ID = re.compile(r"[0-9A-Fa-f_-]{1,64}")


class LitmusIncidentSnapView(HomeAssistantView):
    """GET /api/litmus_nvr/{entry_id}/incident/{incident_id}.jpg — an event's photo in the Media panel's Events folder (Litmus 2.9.0).
    Square like the card photos (QA D-436)."""

    url = "/api/litmus_nvr/{entry_id}/incident/{incident_id}.jpg"
    name = "api:litmus_nvr:incident"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str, incident_id: str) -> web.Response:
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or getattr(entry, "runtime_data", None) is None:
            return web.Response(status=404)
        if not _INCIDENT_ID.fullmatch(incident_id):
            return web.Response(status=404)
        try:
            body = await entry.runtime_data.client.incident_snapshot(incident_id)
        except LitmusError:
            return web.Response(status=502)
        if not body:
            return web.Response(status=404)
        padded = await self.hass.async_add_executor_job(_pad_square, body)
        if padded:
            return web.Response(body=padded, content_type="image/png", headers={"Cache-Control": "private, max-age=86400"})
        return web.Response(body=body, content_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


def _pad_square(jpeg: bytes) -> bytes | None:
    """QA D-436 — centre any non-square card photo (tall person, wide vehicle, face) on a transparent square: the panel's own background
    shows around it and a square tile keeps all of it. Already square → None (send the JPEG as is). Pillow ships with Home Assistant;
    without it, or on an image it can't read, the caller sends the original."""
    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(jpeg)) as im:
            im = im.convert("RGB")
            w, h = im.size
            if w == h or not w or not h:
                return None
            side = max(w, h)
            canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
            canvas.paste(im, ((side - w) // 2, (side - h) // 2))
            out = BytesIO()
            canvas.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except Exception:  # noqa: BLE001 — never fail the photo over the padding
        return None
