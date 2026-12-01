"""Recordings in Home Assistant's Media panel — the place Frigate's integration puts its clips (media_source.py).

Tree: Litmus NVR (one per config entry) › {People, Faces, Vehicles, Animals, <cameras>}.
  · kind folders show Litmus cards (the same person / vehicle / animal grouped, with the card photo) › that card's appearances
    (photo + the recording that holds it, opened at the appearance) — the card list the Litmus app shows (user request 2026-11-13).
  · camera › day › recording. Days come from one query over the last 30 days; a day
lists that day's recordings. Playing a recording goes through LitmusRecordingView (an authenticated HA proxy with Range
support), so the browser never needs the NVR's address or token.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.media_player import MediaClass, MediaType
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .api import LitmusError
from .const import DOMAIN, NAME

DAYS = 30          # how far back the camera folder looks for days with recordings
KINDS = ("person", "face", "vehicle", "animal")
FOLDER_TITLES = {
    "ko": {"frequent": "자주 보인", "plate": "번호 확인", "today": "오늘", "yesterday": "어제"},
    "en": {"frequent": "Seen often", "plate": "Plate read", "today": "Today", "yesterday": "Yesterday"},
}
DAY_FOLDERS = 7     # day folders under a kind (older days: the Litmus app)
KIND_TITLES = {
    "ko": {"person": "사람", "face": "얼굴", "vehicle": "차량", "animal": "동물"},
    "en": {"person": "People", "face": "Faces", "vehicle": "Vehicles", "animal": "Animals"},
}
DAY_LIMIT = 500    # recordings per day (the NVR caps one answer at 500)
# Litmus 2.8.2 events (fire / fall / loitering) — the Media panel's 「Events」 folder, next to the kinds (Frigate's 「Clips」).
EVENT_KINDS = ("fire", "fall", "loiter")
EVENT_TITLES = {
    "ko": {"events": "이벤트", "fire": "화재", "fall": "쓰러짐", "loiter": "배회", "recording": "녹화 중"},
    "en": {"events": "Events", "fire": "Fire", "fall": "Fall", "loiter": "Loitering", "recording": "recording"},
}


async def async_get_media_source(hass: HomeAssistant) -> LitmusMediaSource:
    return LitmusMediaSource(hass)


def _entries(hass: HomeAssistant) -> list[Any]:
    return [e for e in hass.config_entries.async_entries(DOMAIN) if getattr(e, "runtime_data", None) is not None]


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


class LitmusMediaSource(MediaSource):
    """Litmus NVR recordings."""

    name = NAME

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    def _hub(self, entry_id: str) -> Any:
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or getattr(entry, "runtime_data", None) is None:
            raise Unresolvable("Litmus NVR is not set up")
        return entry.runtime_data

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        parts = (item.identifier or "").split("/")
        if len(parts) not in (3, 4) or parts[1] != "rec":
            raise Unresolvable("Unknown recording")
        self._hub(parts[0])
        from .views import LitmusRecordingView
        url = LitmusRecordingView.path_for(parts[0], parts[2])
        if len(parts) == 4 and parts[3].isdigit() and int(parts[3]) > 0:
            # Open at the appearance / event (W3C media fragment — the player seeks there). Home Assistant signs a bare path itself, and
            # rebuilding the URL to add `authSig` drops the fragment (media_player `async_process_play_media_url` → `parsed.join`), so a
            # row used to play from the start of a file that can be 30 minutes long. A path that already carries a query is passed through
            # untouched — so sign it here, the same way and for as long as Home Assistant does, and keep the fragment.
            from datetime import timedelta

            from homeassistant.components.http.auth import async_sign_path
            from homeassistant.components.media_player.const import CONTENT_AUTH_EXPIRY_TIME

            url = async_sign_path(self.hass, url, timedelta(seconds=CONTENT_AUTH_EXPIRY_TIME)) + f"#t={int(parts[3]) / 1000:.1f}"
        return PlayMedia(url, "video/mp4")

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        ident = item.identifier or ""
        if not ident:
            entries = _entries(self.hass)
            if len(entries) == 1:
                return await self._entry_node_shown(entries[0].entry_id)
            return self._folder("", NAME, [self._entry_node(e.entry_id, children=False) for e in entries])
        parts = ident.split("/")
        if len(parts) == 1:
            return await self._entry_node_shown(parts[0])
        if len(parts) == 3 and parts[1] == "cam":
            return await self._camera_node(parts[0], parts[2])
        if len(parts) == 4 and parts[1] == "day":
            return await self._day_node(parts[0], parts[2], parts[3])
        if len(parts) == 3 and parts[1] == "kind" and parts[2] in KINDS:
            return self._kind_folders(parts[0], parts[2])
        if len(parts) == 4 and parts[1] == "kind" and parts[2] in KINDS:
            return await self._kind_node(parts[0], parts[2], parts[3])
        if len(parts) in (4, 5) and parts[1] == "card" and parts[2] in KINDS and parts[3].isdigit():
            # 5th part = the folder the card was listed in — the card opens over that same window (its count was taken there)
            return await self._card_node(parts[0], parts[2], int(parts[3]), parts[4] if len(parts) == 5 else "")
        if len(parts) == 2 and parts[1] == "events":
            return await self._events_node(parts[0])
        if len(parts) == 3 and parts[1] == "events" and parts[2] in EVENT_KINDS:
            return await self._event_kind_folders(parts[0], parts[2])
        if len(parts) == 4 and parts[1] == "events" and parts[2] in EVENT_KINDS:
            return await self._event_day_node(parts[0], parts[2], parts[3])
        raise Unresolvable("Unknown media item")

    # ── nodes ──
    def _folder(self, ident: str, title: str, children: list[BrowseMediaSource] | None, thumb: str | None = None) -> BrowseMediaSource:
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=ident,
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.VIDEO,
            children_media_class=MediaClass.DIRECTORY if children is None or any(c.can_expand for c in children) else MediaClass.VIDEO,
            title=title,
            can_play=False,
            can_expand=True,
            children=children,
            thumbnail=thumb,
        )

    async def _entry_node_shown(self, entry_id: str) -> BrowseMediaSource:
        """The place with only the kinds worth opening: turned on in Litmus, or with cards kept from before it was turned off.
        An empty 「Faces」 folder on a place that never recognised faces is noise (Frigate's media browser lists only labels that have events)."""
        hub = self._hub(entry_id)
        enabled = set(hub.classes)
        if not hub.available:
            # NVR not connected — don't probe each kind and the events (each call waits out its timeout; the panel took ~40 s to open)
            return self._entry_node(entry_id, kinds=[k for k in KINDS if k in enabled] or list(KINDS))
        shown: list[str] = []
        for kind in KINDS:
            if kind in enabled:
                shown.append(kind)
                continue
            try:
                if await hub.client.cards(kind, days=30, limit=1):
                    shown.append(kind)
            except LitmusError:
                shown.append(kind)   # cannot tell — show it rather than hide what may be there
        # 「Events」 only on a 2.8.2+ NVR that has kept one (an empty folder is noise — the same rule as the kinds above)
        events = False
        try:
            now = _ms(dt_util.now())
            found = await hub.client.incidents(None, now - DAYS * 86_400_000, now, 1)
            events = bool(found)
        except LitmusError:
            events = False
        return self._entry_node(entry_id, kinds=shown, events=events)

    def _entry_node(self, entry_id: str, children: bool = True, kinds: list[str] | None = None, events: bool = False) -> BrowseMediaSource:
        hub = self._hub(entry_id)
        title = hub.device.get("name") or NAME
        if not children:
            return self._folder(entry_id, title, None)
        titles = KIND_TITLES["ko" if (self.hass.config.language or "").startswith("ko") else "en"]
        kinds = [self._folder(f"{entry_id}/kind/{k}", titles[k], None) for k in (KINDS if kinds is None else kinds)]
        cams = [
            self._folder(f"{entry_id}/cam/{cam['id']}", cam.get("name") or cam["id"], None)
            for cam in hub.cameras
        ]
        ev = [self._folder(f"{entry_id}/events", EVENT_TITLES[self._lang()]["events"], None)] if events else []
        return self._folder(entry_id, title, kinds + ev + cams)

    # ── paged listings — the NVR answers at most 500 recordings / 200 events per call, newest first ──
    @staticmethod
    async def _days_with(fetch, from_ms: int, to_ms: int, page: int) -> list[str]:
        """Local days (newest first) that have at least one item in [from_ms, to_ms]. After each page it jumps to the day before the
        oldest item it saw — a day is known once one item is seen — so 30 busy days cost about 30 small calls, not every item.
        Before (QA 2026-12-01) one 500-item call over 30 days showed only the newest ~10 days of a camera."""
        days: list[str] = []
        to = to_ms
        for _ in range(40):
            items = await fetch(from_ms, to, page)
            if not items:
                break
            for it in items:
                d = dt_util.as_local(dt_util.utc_from_timestamp(int(it["start"]) / 1000)).date().isoformat()
                if d not in days:
                    days.append(d)
            if len(items) < page:
                break
            oldest = dt_util.as_local(dt_util.utc_from_timestamp(min(int(i["start"]) for i in items) / 1000))
            to = _ms(dt_util.start_of_local_day(oldest.date())) - 1
            if to < from_ms:
                break
        return sorted(days, reverse=True)

    @staticmethod
    async def _all_in(fetch, from_ms: int, to_ms: int, page: int, cap: int) -> list[dict[str, Any]]:
        """Every item in [from_ms, to_ms] (newest first, up to cap) — pages back from the oldest item of each page."""
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        to = to_ms
        while len(out) < cap:
            items = await fetch(from_ms, to, page)
            new = [i for i in items if str(i.get("id")) not in seen]
            for i in new:
                seen.add(str(i.get("id")))
            out.extend(new)
            if len(items) < page or not new:
                break
            to = min(int(i["start"]) for i in items) - 1
            if to < from_ms:
                break
        return out[:cap]

    # ── events (Litmus 2.8.2) ──
    async def _events_node(self, entry_id: str) -> BrowseMediaSource:
        """Fire · Fall · Loitering — the kinds this place has kept an event of in the last DAYS days."""
        hub = self._hub(entry_id)
        et = EVENT_TITLES[self._lang()]
        now = _ms(dt_util.now())
        children = []
        for kind in EVENT_KINDS:
            try:
                if await hub.client.incidents(kind, now - DAYS * 86_400_000, now, 1):
                    children.append(self._folder(f"{entry_id}/events/{kind}", et[kind], None))
            except LitmusError as err:
                raise Unresolvable(f"Litmus NVR is not reachable: {err}") from err
        return self._folder(f"{entry_id}/events", et["events"], children)

    async def _event_kind_folders(self, entry_id: str, kind: str) -> BrowseMediaSource:
        """The days with an event of this kind in the last DAYS days, newest first — the same reach as whether the folder shows at all
        (QA 2026-12-01: seven fixed day folders hid events 8–30 days old that made the folder appear)."""
        hub = self._hub(entry_id)
        ft = FOLDER_TITLES[self._lang()]
        now = dt_util.now()

        async def fetch(f: int, t: int, n: int) -> list[dict[str, Any]]:
            return await hub.client.incidents(kind, f, t, n) or []

        try:
            days = await self._days_with(fetch, _ms(now - timedelta(days=DAYS)), _ms(now), 200)
        except LitmusError as err:
            raise Unresolvable(f"Litmus NVR is not reachable: {err}") from err
        today = now.date()
        children = []
        for day in days:
            d = datetime.fromisoformat(day).date()
            title = ft["today"] if d == today else ft["yesterday"] if d == today - timedelta(days=1) else d.strftime("%m/%d")
            children.append(self._folder(f"{entry_id}/events/{kind}/{day}", title, None))
        return self._folder(f"{entry_id}/events/{kind}", EVENT_TITLES[self._lang()][kind], children)

    async def _event_day_node(self, entry_id: str, kind: str, day: str) -> BrowseMediaSource:
        """A day's events of one kind, newest first. Each opens the recording at the moment it started (like a card's stay row).
        An event still being recorded has no closed file yet — it is listed, not playable, and plays once the file closes."""
        hub = self._hub(entry_id)
        try:
            window = self._window(day)
            if window is None:
                raise ValueError(day)
            async def fetch(f: int, t: int, n: int) -> list[dict[str, Any]]:
                return await hub.client.incidents(kind, f, t, n) or []

            items = await self._all_in(fetch, window[0], window[1], 200, 1000)
        except ValueError as err:
            raise Unresolvable("Bad folder") from err
        except LitmusError as err:
            raise Unresolvable(f"Litmus NVR is not reachable: {err}") from err
        et = EVENT_TITLES[self._lang()]
        here = f"{entry_id}/events/{kind}/{day}"
        children = []
        for it in items or []:
            t = dt_util.as_local(dt_util.utc_from_timestamp(int(it.get("start") or 0) / 1000))
            end = it.get("end")
            dur = f"{max(1, round((int(end) - int(it['start'])) / 1000))}s" if isinstance(end, (int, float)) and end else ""
            title = " · ".join(x for x in (t.strftime("%H:%M:%S"), it.get("camera_name") or "", it.get("zone") or "", dur,
                                           et["recording"] if it.get("writing") else "") if x)
            rec = it.get("recording")
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry_id}/rec/{rec}/{int(it.get('offset_ms') or 0)}" if rec else here,
                    media_class=MediaClass.VIDEO,
                    media_content_type="video/mp4",
                    title=title,
                    can_play=bool(rec),
                    can_expand=False,
                    thumbnail=f"/api/litmus_nvr/{entry_id}/incident/{it['id']}.jpg" if it.get("snapshot") else None,
                )
            )
        node = self._folder(here, et[kind], children)
        node.children_media_class = MediaClass.VIDEO
        return node

    def _thumb(self, entry_id: str, query: str | None) -> str | None:
        return f"/api/litmus_nvr/{entry_id}/thumb.jpg?{query}" if query else None

    def _lang(self) -> str:
        return "ko" if (self.hass.config.language or "").startswith("ko") else "en"

    def _kind_folders(self, entry_id: str, kind: str) -> BrowseMediaSource:
        """A kind holds folders, not cards — a busy camera makes hundreds of cards a day (2026-11-13: 500+ vehicles in one day).
        People/faces: 「Seen often」(2+ times, most first). Vehicles: 「Plate read」. Then one folder per day, newest first."""
        self._hub(entry_id)
        ft = FOLDER_TITLES[self._lang()]
        children = []
        if kind in ("person", "face"):
            children.append(self._folder(f"{entry_id}/kind/{kind}/frequent", ft["frequent"], None))
        if kind == "vehicle":
            children.append(self._folder(f"{entry_id}/kind/{kind}/plate", ft["plate"], None))
        today = dt_util.now().date()
        for i in range(DAY_FOLDERS):
            day = today - timedelta(days=i)
            title = ft["today"] if i == 0 else ft["yesterday"] if i == 1 else day.strftime("%m/%d")
            children.append(self._folder(f"{entry_id}/kind/{kind}/{day.isoformat()}", title, None))
        return self._folder(f"{entry_id}/kind/{kind}", KIND_TITLES[self._lang()][kind], children)

    async def _kind_node(self, entry_id: str, kind: str, sub: str) -> BrowseMediaSource:
        hub = self._hub(entry_id)
        try:
            window = self._window(sub)
            if window is None:
                cards = await hub.client.cards(kind, DAYS, 500)
                if sub == "frequent":
                    cards = sorted((c for c in cards if int(c.get("count") or 0) >= 2), key=lambda c: -int(c.get("count") or 0))[:200]
                else:
                    cards = [c for c in cards if c.get("plate")][:200]
            else:
                cards = await hub.client.cards(kind, DAYS, 200, *window)
        except ValueError as err:
            raise Unresolvable("Bad folder") from err
        except LitmusError as err:
            raise Unresolvable(f"Litmus NVR is not reachable: {err}") from err
        ko = self._lang() == "ko"
        children = []
        for c in cards:
            last = dt_util.as_local(dt_util.utc_from_timestamp(int(c.get("last") or 0) / 1000))
            label = c.get("name") or c.get("plate") or c.get("species") or ""
            when = last.strftime("%m/%d %H:%M")
            count = int(c.get("count") or 0)
            title = " · ".join(x for x in (label, when, (f"{count}회" if ko else f"{count}×") if count else "") if x)
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry_id}/card/{kind}/{int(c['id'])}/{sub}",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type=MediaType.VIDEO,
                    title=title,
                    can_play=False,
                    can_expand=True,
                    thumbnail=self._thumb(entry_id, c.get("thumb")),
                )
            )
        node = self._folder(f"{entry_id}/kind/{kind}/{sub}", KIND_TITLES[self._lang()][kind], children)
        node.children_media_class = MediaClass.DIRECTORY
        return node

    @staticmethod
    def _window(sub: str) -> tuple[int, int] | None:
        """The window of a kind sub-folder: a day folder (YYYY-MM-DD, local day) → (from_ms, to_ms); 「Seen often」·「Plate read」·
        none → None (the last DAYS days). Listing and opening a card both use it — a card's count and its rows come from one window.
        Raises ValueError for a malformed day."""
        if sub in ("", "frequent", "plate"):
            return None
        start = dt_util.start_of_local_day(datetime.fromisoformat(sub).date())
        return _ms(start), _ms(start + timedelta(days=1))

    async def _card_node(self, entry_id: str, kind: str, card_id: int, sub: str = "") -> BrowseMediaSource:
        """One row per stay (Litmus folds a card's appearances by camera the way it counts them — 2.4.0 NVR), over the window the card
        was listed in. Before, a 「Today」 card counted today's stays but opened 30 days of raw appearances (5× → 9 rows, 2026-11-16)."""
        hub = self._hub(entry_id)
        try:
            window = self._window(sub)
            apps = await hub.client.appearances(kind, card_id, DAYS, 200, *(window or ()))
        except ValueError as err:
            raise Unresolvable("Bad folder") from err
        except LitmusError as err:
            raise Unresolvable(f"Litmus NVR is not reachable: {err}") from err
        here = f"{entry_id}/card/{kind}/{card_id}" + (f"/{sub}" if sub else "")
        children = []
        for a in apps:
            t = dt_util.as_local(dt_util.utc_from_timestamp(int(a.get("first") or 0) / 1000))
            title = " · ".join(x for x in (t.strftime("%m/%d %H:%M:%S"), a.get("camera_name") or "", a.get("plate") or "") if x)
            rec = a.get("recording")
            ident = f"{entry_id}/rec/{rec}/{int(a.get('offset_ms') or 0)}" if rec else here
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=ident,
                    media_class=MediaClass.VIDEO,
                    media_content_type="video/mp4",
                    title=title,
                    can_play=bool(rec),
                    can_expand=False,
                    thumbnail=self._thumb(entry_id, a.get("thumb")),
                )
            )
        titles = KIND_TITLES["ko" if (self.hass.config.language or "").startswith("ko") else "en"]
        node = self._folder(here, titles[kind], children)
        node.children_media_class = MediaClass.VIDEO
        return node

    async def _camera_node(self, entry_id: str, camera_id: str) -> BrowseMediaSource:
        hub = self._hub(entry_id)
        cam = hub.camera(camera_id) or {}
        now = dt_util.now()
        async def fetch(f: int, t: int, n: int) -> list[dict[str, Any]]:
            return await hub.client.recordings(camera_id, f, t, n)

        try:
            days = await self._days_with(fetch, _ms(now - timedelta(days=DAYS)), _ms(now), 500)
        except LitmusError as err:
            raise Unresolvable(f"Litmus NVR is not reachable: {err}") from err
        children = [self._folder(f"{entry_id}/day/{camera_id}/{day}", day, None) for day in days]
        return self._folder(f"{entry_id}/cam/{camera_id}", cam.get("name") or camera_id, children)

    async def _day_node(self, entry_id: str, camera_id: str, day: str) -> BrowseMediaSource:
        hub = self._hub(entry_id)
        try:
            start = dt_util.start_of_local_day(datetime.fromisoformat(day).date())
        except ValueError as err:
            raise Unresolvable("Bad day") from err
        end = start + timedelta(days=1)
        try:
            async def fetch(f: int, t: int, n: int) -> list[dict[str, Any]]:
                return await hub.client.recordings(camera_id, f, t, n)

            # a busy camera splits a day into more than one answer (500) — before, the morning of such a day was missing
            recs = await self._all_in(fetch, _ms(start), _ms(end), DAY_LIMIT, 5000)
        except LitmusError as err:
            raise Unresolvable(f"Litmus NVR is not reachable: {err}") from err
        children = []
        for r in recs:
            t = dt_util.as_local(dt_util.utc_from_timestamp(int(r["start"]) / 1000))
            dur = int(r.get("duration_ms") or -1)
            title = t.strftime("%H:%M:%S") + (f" · {max(1, round(dur / 1000))}s" if dur > 0 else "")
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry_id}/rec/{r['id']}",
                    media_class=MediaClass.VIDEO,
                    media_content_type="video/mp4",
                    title=title,
                    can_play=True,
                    can_expand=False,
                )
            )
        cam = hub.camera(camera_id) or {}
        return self._folder(f"{entry_id}/day/{camera_id}/{day}", f"{cam.get('name') or camera_id} · {day}", children)
