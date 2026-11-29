"""Recordings as H.264 HLS, converted from the DVR's file download.

The DVR hands a recording over HTTP many times faster than it plays, so the
player can run ahead of the clock, and H.264 plays in every browser.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shutil
import signal
import tempfile
import time
import urllib.parse
from datetime import datetime, timedelta

import httpx
import voluptuous as vol
from aiohttp import web

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .camera import rtsp_url
from .const import DOMAIN, MAIN_SUBTYPE
from .dvr import IntelbrasClient

_LOGGER = logging.getLogger(__name__)

SESSIONS = f"{DOMAIN}_playback"
URL_BASE = f"/api/{DOMAIN}/playback"
PLAYLIST = "index.m3u8"
SEGMENT_SECONDS = 2
# Segments kept ready ahead of the player; beyond that the conversion waits.
LEAD_SEGMENTS = 30
IDLE_SECONDS = 300
# A grid of four cameras on two screens at once.
MAX_SESSIONS = 8
START_TIMEOUT = 25
MAX_WINDOW = 3600
_LOAD_FMT = "%Y-%m-%d %H:%M:%S"
_FILE_RE = re.compile(r"^(index\.m3u8|s(\d{5})\.ts)$")
# 1080N recordings are half as wide as they should be, so those go out as 960x540.
WIDTHS = (640, 960, 1920)
# HD recordings have four times the pixels: superfast at CRF 28 halves what ultrafast at 26 sends and
# still converts 4.7x faster than it plays on the N100 (2.6x at 8x).
HD_WIDTH = 1920
SPEEDS = (1, 2, 4, 8)
# A faster speed is made here, at a steady frame rate, so the browser always plays at 1x.
FAST_FPS = 15
# Live HD is the main stream at 1080 lines and 15 fps: about 3/4 of one N100 core and under 3 Mbps while
# someone watches (superfast at CRF 28; ultrafast at 26 was 5 Mbps for the same processor). It comes out
# 3:2 like the substream and the live cells, so switching SD/HD changes sharpness, not size.
LIVE_SIZE = "1620:1080"
LIVE_FPS = 15
LIVE_IDLE_SECONDS = 30


def _scale(width: int) -> str:
    return f"scale={width}:'if(gt(ih,iw),{width * 9 // 16},trunc(ih*{width}/iw/2)*2)'"


def _filters(width: int, speed: int) -> str:
    fast = [f"setpts=PTS/{speed}", f"fps={FAST_FPS}"] if speed > 1 else []
    return ",".join([*fast, _scale(width)])


class PlaybackError(Exception):
    """The recording could not be started."""


def _ffmpeg(hass: HomeAssistant) -> str:
    try:
        from homeassistant.components.ffmpeg import get_ffmpeg_manager

        return get_ffmpeg_manager(hass).binary
    except Exception:  # noqa: BLE001
        return "ffmpeg"


class Playback:
    """One recording being converted for one player."""

    live = False
    idle = IDLE_SECONDS

    def __init__(
        self,
        hass: HomeAssistant,
        client: IntelbrasClient,
        channel: int,
        start: datetime,
        end: datetime,
        width: int = 960,
        speed: int = 1,
    ) -> None:
        self.width = width
        self.speed = speed
        self.hass = hass
        self.client = client
        self.channel = channel
        self.start = start
        self.end = end
        self.token = secrets.token_urlsafe(24)
        self.folder: str | None = None
        self.wanted = -1
        self.seen = time.monotonic()
        self.error: str | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task | None = None
        self._checked = 0.0
        self._made = 0
        self._closed = False

    @property
    def url(self) -> str:
        return f"{URL_BASE}/{self.token}/{PLAYLIST}"

    async def async_start(self) -> None:
        self.folder = await self.hass.async_add_executor_job(
            tempfile.mkdtemp, None, f"{DOMAIN}_"
        )
        self._proc = await asyncio.create_subprocess_exec(
            _ffmpeg(self.hass),
            "-hide_banner", "-loglevel", "error", "-nostdin",
            # Fast playback decodes several times the frames; skipping the deblocking halves that cost.
            *(("-skip_loop_filter", "all") if self.speed > 1 else ()),
            "-f", "dhav", "-i", "pipe:0",
            "-an", "-vf", _filters(self.width, self.speed),
            # A grid is several conversions at once: one core each, so they do not pile up.
            *(("-threads", "1") if self.width < 960 else ()),
            "-c:v", "libx264",
            *(("-preset", "superfast", "-crf", "28") if self.width >= HD_WIDTH else ("-preset", "ultrafast", "-crf", "26")),
            "-pix_fmt", "yuv420p", "-sc_threshold", "0",
            "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})",
            "-f", "hls", "-hls_time", str(SEGMENT_SECONDS), "-hls_list_size", "0",
            "-hls_playlist_type", "event",
            "-hls_segment_filename", os.path.join(self.folder, "s%05d.ts"),
            os.path.join(self.folder, PLAYLIST),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        self._task = self.hass.async_create_background_task(
            self._feed(), f"{DOMAIN} playback {self.token[:6]}"
        )
        await self._ready()

    async def _ready(self) -> None:
        playlist = os.path.join(self.folder, PLAYLIST)
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if await self.hass.async_add_executor_job(os.path.exists, playlist):
                return
            if self._task.done():
                break
            await asyncio.sleep(0.2)
        # A short stretch only gets its playlist when the conversion ends.
        if await self.hass.async_add_executor_job(os.path.exists, playlist):
            return
        error = self.error or "the DVR sent no video"
        await self.async_close()
        raise PlaybackError(error)

    def _source(self) -> str:
        def quote(moment: datetime) -> str:
            return urllib.parse.quote(moment.strftime(_LOAD_FMT), safe=":")

        return (
            f"{self.client.base}/cgi-bin/loadfile.cgi?action=startLoad"
            f"&channel={self.channel}"
            f"&startTime={quote(self.start)}&endTime={quote(self.end)}"
        )

    async def _ahead(self) -> int:
        now = time.monotonic()
        if now - self._checked > 0.3:
            self._checked = now
            names = await self.hass.async_add_executor_job(os.listdir, self.folder)
            self._made = sum(1 for name in names if name.endswith(".ts"))
        return self._made - 1 - self.wanted

    async def _feed(self) -> None:
        proc = self._proc
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, read=120.0),
                auth=httpx.DigestAuth(self.client.username, self.client.password),
                verify=False,
            ) as cli:
                async with cli.stream("GET", self._source()) as resp:
                    if resp.status_code != 200:
                        self.error = f"DVR answered HTTP {resp.status_code}"
                        return
                    async for chunk in resp.aiter_bytes(65536):
                        proc.stdin.write(chunk)
                        await proc.stdin.drain()
                        while await self._ahead() > LEAD_SEGMENTS:
                            await asyncio.sleep(0.4)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except httpx.HTTPError as err:
            self.error = f"DVR download failed: {err}"
        finally:
            try:
                proc.stdin.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                tail = await asyncio.wait_for(proc.stderr.read(), 30)
                await asyncio.wait_for(proc.wait(), 30)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                tail = b""
            if proc.returncode not in (0, None) and not self.error and not self._closed:
                self.error = tail.decode(errors="replace").strip()[-300:] or (
                    f"ffmpeg exited with {proc.returncode}"
                )
            if self.error:
                _LOGGER.warning("Recording playback failed: %s", self.error)

    async def async_close(self) -> None:
        self._closed = True
        if self._task and not self._task.done():
            self._task.cancel()
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass
        if self.folder:
            await self.hass.async_add_executor_job(shutil.rmtree, self.folder, True)


class LiveHd(Playback):
    """The main stream of one channel, live, as H.264 in the live cells' 3:2, for every browser."""

    live = True
    idle = LIVE_IDLE_SECONDS

    def __init__(self, hass: HomeAssistant, entry_id: str, source: str, channel: int) -> None:
        super().__init__(hass, None, channel, None, None)
        self.entry_id = entry_id
        self.source = source
        # One per websocket subscription; the last one to go stops the conversion.
        self.viewers: set[object] = set()

    @property
    def running(self) -> bool:
        return not self._closed and self._proc is not None and self._proc.returncode is None

    async def async_start(self) -> None:
        self.folder = await self.hass.async_add_executor_job(
            tempfile.mkdtemp, None, f"{DOMAIN}_"
        )
        self._proc = await asyncio.create_subprocess_exec(
            _ffmpeg(self.hass),
            "-hide_banner", "-loglevel", "error", "-nostdin",
            "-rtsp_transport", "tcp", "-timeout", "10000000", "-i", self.source,
            "-an", "-vf", f"fps={LIVE_FPS},scale={LIVE_SIZE}",
            "-c:v", "libx264", "-preset", "superfast", "-tune", "zerolatency", "-crf", "28",
            "-pix_fmt", "yuv420p", "-g", str(LIVE_FPS), "-sc_threshold", "0",
            "-f", "hls", "-hls_time", "1", "-hls_list_size", "6",
            "-hls_flags", "delete_segments+independent_segments",
            "-hls_segment_filename", os.path.join(self.folder, "s%05d.ts"),
            os.path.join(self.folder, PLAYLIST),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        self._task = self.hass.async_create_background_task(
            self._watch(), f"{DOMAIN} live {self.channel}"
        )
        await self._ready()

    async def _watch(self) -> None:
        tail: list[str] = []
        # Read all along: a full pipe would stall ffmpeg.
        async for line in self._proc.stderr:
            tail = [*tail[-3:], line.decode(errors="replace").strip()]
        await self._proc.wait()
        if self._closed:
            return
        # ffmpeg names the input in its errors, password included.
        text = re.sub(r"//[^/@\s]*@", "//", " | ".join(tail))
        self.error = text[-300:] or f"ffmpeg exited with {self._proc.returncode}"
        _LOGGER.warning("Live HD of channel %s stopped: %s", self.channel, self.error)


def _sessions(hass: HomeAssistant) -> dict[str, Playback]:
    return hass.data.setdefault(SESSIONS, {})


async def async_close_session(hass: HomeAssistant, token: str | None) -> None:
    session = _sessions(hass).pop(token, None) if token else None
    if session:
        await session.async_close()


async def async_open_session(
    hass: HomeAssistant,
    client: IntelbrasClient,
    channel: int,
    start: datetime,
    end: datetime,
    width: int = 960,
    speed: int = 1,
) -> Playback:
    """Start converting one stretch; `start` and `end` are the DVR's local time."""
    now = dt_util.now().replace(tzinfo=None)
    end = min(end, start + timedelta(seconds=MAX_WINDOW), now)
    if end <= start:
        raise PlaybackError("nothing recorded there yet")
    session = Playback(hass, client, channel, start, end, width, speed)
    return await _open(hass, session)


async def _open(hass: HomeAssistant, session: Playback) -> Playback:
    sessions = _sessions(hass)
    while len(sessions) >= MAX_SESSIONS:
        oldest = min(sessions.values(), key=lambda item: item.seen)
        await async_close_session(hass, oldest.token)
    await session.async_start()
    sessions[session.token] = session
    return session


async def async_open_live(hass: HomeAssistant, entry, channel: int) -> LiveHd:
    """The live HD of a channel; everyone watching it shares one conversion."""
    for session in _sessions(hass).values():
        if isinstance(session, LiveHd) and session.running and (
            session.entry_id, session.channel
        ) == (entry.entry_id, channel):
            return session
    source = rtsp_url(entry, channel, MAIN_SUBTYPE)
    return await _open(hass, LiveHd(hass, entry.entry_id, source, channel))


class PlaybackView(HomeAssistantView):
    """Serves the playlist and the segments; the random token is the key."""

    url = URL_BASE + "/{token}/{name}"
    name = f"api:{DOMAIN}:playback"
    requires_auth = False

    async def get(self, request: web.Request, token: str, name: str) -> web.StreamResponse:
        hass = request.app["hass"]
        session = _sessions(hass).get(token)
        match = _FILE_RE.match(name)
        if session is None or match is None or not session.folder:
            raise web.HTTPNotFound
        session.seen = time.monotonic()
        path = os.path.join(session.folder, name)
        if name == PLAYLIST:
            try:
                text = await hass.async_add_executor_job(_read_text, path)
            except OSError as err:
                raise web.HTTPNotFound from err
            # Without this, players open an unfinished recording at its newest end.
            if not session.live:
                text = text.replace(
                    "#EXTM3U", "#EXTM3U\n#EXT-X-START:TIME-OFFSET=0,PRECISE=YES", 1
                )
            return web.Response(
                text=text,
                content_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-cache"},
            )
        session.wanted = max(session.wanted, int(match.group(2)))
        if not await hass.async_add_executor_job(os.path.exists, path):
            raise web.HTTPNotFound
        return web.FileResponse(path, headers={"Content-Type": "video/mp2t"})


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _loaded_entry(hass: HomeAssistant, entry_id: str | None):
    loaded = hass.data.get(DOMAIN, {})
    for entry in hass.config_entries.async_entries(DOMAIN):
        data = loaded.get(entry.entry_id)
        if data and "client" in data and entry_id in (None, entry.entry_id):
            return entry, data["client"]
    return None, None


def _entry_client(hass: HomeAssistant, entry_id: str | None):
    return _loaded_entry(hass, entry_id)[1]


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/playback/start",
        vol.Required("channel"): vol.All(int, vol.Range(min=1)),
        vol.Required("day"): str,
        vol.Required("second"): vol.All(int, vol.Range(min=0, max=86399)),
        vol.Optional("length", default=1800): vol.All(int, vol.Range(min=10, max=MAX_WINDOW)),
        vol.Optional("width", default=960): vol.In(WIDTHS),
        vol.Optional("speed", default=1): vol.In(SPEEDS),
        vol.Optional("entry_id"): str,
        vol.Optional("replaces"): str,
    }
)
@websocket_api.async_response
async def websocket_start(hass, connection, msg):
    """Start a recording at one second of one day and say where to play it."""
    await async_close_session(hass, msg.get("replaces"))
    client = _entry_client(hass, msg.get("entry_id"))
    if client is None:
        connection.send_error(msg["id"], "not_loaded", "DVR not loaded")
        return
    try:
        day = datetime.strptime(msg["day"], "%Y-%m-%d")
    except ValueError:
        connection.send_error(msg["id"], "invalid_day", "day must be YYYY-MM-DD")
        return
    start = day + timedelta(seconds=msg["second"])
    try:
        session = await async_open_session(
            hass, client, msg["channel"], start, start + timedelta(seconds=msg["length"]),
            msg["width"], msg["speed"],
        )
    except PlaybackError as err:
        connection.send_error(msg["id"], "playback_failed", str(err))
        return
    connection.send_result(msg["id"], {"url": session.url, "token": session.token})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/playback/stop",
        vol.Required("token"): str,
    }
)
@websocket_api.async_response
async def websocket_stop(hass, connection, msg):
    await async_close_session(hass, msg["token"])
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/live/start",
        vol.Required("channel"): vol.All(int, vol.Range(min=1)),
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.async_response
async def websocket_live(hass, connection, msg):
    """Watch the live HD of a channel as a subscription.

    Unsubscribing, or the app closing its connection, stops the conversion at once when nobody
    else watches; the idle sweep only catches a phone that went silent with the socket open.
    """
    entry, _client = _loaded_entry(hass, msg.get("entry_id"))
    if entry is None:
        connection.send_error(msg["id"], "not_loaded", "DVR not loaded")
        return
    try:
        session = await async_open_live(hass, entry, msg["channel"])
    except PlaybackError as err:
        connection.send_error(msg["id"], "live_failed", str(err))
        return
    viewer = object()
    session.viewers.add(viewer)

    @callback
    def release() -> None:
        session.viewers.discard(viewer)
        if not session.viewers:
            hass.async_create_task(async_close_session(hass, session.token))

    connection.subscriptions[msg["id"]] = release
    connection.send_result(msg["id"])
    connection.send_message(
        websocket_api.event_message(msg["id"], {"url": session.url, "token": session.token})
    )


def _kill_orphans() -> int:
    """Conversions left running by a Home Assistant that died without stopping them."""
    mark = os.path.join(tempfile.gettempdir(), f"{DOMAIN}_")
    killed = 0
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                args = handle.read().decode(errors="replace").split("\0")
            if "ffmpeg" in os.path.basename(args[0]) and any(arg.startswith(mark) for arg in args):
                os.kill(int(pid), signal.SIGKILL)
                killed += 1
        except OSError:
            continue
    return killed


@callback
def async_setup_playback(hass: HomeAssistant) -> None:
    """Register the view, the commands and the sweep of forgotten sessions."""
    hass.http.register_view(PlaybackView)
    websocket_api.async_register_command(hass, websocket_start)
    websocket_api.async_register_command(hass, websocket_stop)
    websocket_api.async_register_command(hass, websocket_live)

    async def sweep(_now=None) -> None:
        now = time.monotonic()
        for token, session in list(_sessions(hass).items()):
            if session.seen < now - session.idle:
                await async_close_session(hass, token)

    async def close_all(_event) -> None:
        for token in list(_sessions(hass)):
            await async_close_session(hass, token)

    async_track_time_interval(hass, sweep, timedelta(seconds=10))

    async def clean(_event=None) -> None:
        if killed := await hass.async_add_executor_job(_kill_orphans):
            _LOGGER.warning("Stopped %s conversions left running by a previous start", killed)

    hass.async_create_background_task(clean(), f"{DOMAIN} orphans")
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, close_all)
