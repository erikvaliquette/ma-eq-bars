"""
WebSocket relay serving spectrum band levels to browser viewers.

Fans the band levels produced by the audio tap out to the MA web frontend over
a route on the MA webserver. The frontend renders them as bouncing equalizer
bars.

Wire format to the browser, all text JSON:
- {"type":"stream/start","payload":{"bands":N,"min_freq":Hz,"max_freq":Hz}} - once on connect
- {"type":"bands","payload":{"ts_us":int,"levels":[0..1 x N]}} - one per FFT window,
  ts_us is the server-clock time (monotonic µs) at which the window is audible
- {"type":"stream/clear"} - the track changed or was seeked; drop old levels
- {"type":"stream/end"} - playback stopped
- replies to {"type":"client/time","payload":{"client_transmitted":int}} with
  {"type":"server/time","payload":{"client_transmitted":int,"server_received":int,"server_transmitted":int}}
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections import deque
from contextlib import suppress
from typing import TYPE_CHECKING, Any, cast

import numpy as np
from aiohttp import WSMsgType, web
from music_assistant_models.enums import PlaybackState
from orjson import dumps, loads

from music_assistant.controllers.streams.audio_buffer import AudioBufferDiscarded, AudioBufferEOF
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_authenticated_user,
    is_request_from_ingress,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.controllers.streams.audio_buffer import AudioBuffer
    from music_assistant.models.player import Player

    from .provider import EqBarsProvider

RELAY_ROUTE = "/ma_eq_bars"

# FFT window and hop: at 44.1 kHz this yields about 21 frames per second.
FFT_SIZE = 2048
# Poll interval while there is nothing to read: idle player, or the tap having
# read as far ahead as the buffer retains.
IDLE_POLL_SECONDS = 0.5
# How long a passive read may sit waiting for the next chunk to land. A rolling
# buffer hands each chunk to the player as it arrives, so the read must be
# pending to catch one; a few seconds keeps pause/stop detection responsive.
READ_WAIT_SECONDS = 3.0
# Gap between the anchored playhead and the queue's reported position that
# means the audio moved (a seek) rather than coarse position reporting.
RESYNC_THRESHOLD_SECONDS = 3.0
# Ceiling on one viewer's outbound queue.
VIEWER_QUEUE_FRAMES = 512


def server_now_us() -> int:
    """Return the relay's clock in microseconds, the domain frame timestamps live in."""
    # Monotonic: a viewer only ever needs the server's clock to be consistent
    # with itself, and a wall clock stepping under NTP would strand scheduled frames.
    return int(time.monotonic() * 1_000_000)


def pcm_to_mono(data: bytes, pcm_format: AudioFormat) -> np.ndarray:
    """
    Return a PCM chunk as mono float32 in -1.0..1.0.

    :param data: Raw interleaved PCM as the playback buffer holds it.
    :param pcm_format: The buffer's PCM format, giving bit depth and channel count.
    """
    bit_depth = pcm_format.bit_depth
    if bit_depth == 24:
        # No numpy dtype covers packed 24-bit, so assemble the samples by byte.
        packed: np.ndarray = np.frombuffer(data, dtype=np.uint8)
        packed = packed[: packed.size - packed.size % 3].reshape(-1, 3).astype(np.int32)
        raw = packed[:, 0] | packed[:, 1] << 8 | packed[:, 2] << 16
        raw[raw >= 1 << 23] -= 1 << 24
        scale = float(1 << 23)
    else:
        dtype = "<i2" if bit_depth == 16 else "<i4"
        width = np.dtype(dtype).itemsize
        raw = np.frombuffer(data[: len(data) - len(data) % width], dtype=dtype)
        scale = float(1 << (width * 8 - 1))
    channels = max(1, pcm_format.channels)
    mono: np.ndarray
    if channels > 1:
        raw = raw[: raw.size - raw.size % channels]
        mono = raw.reshape(-1, channels).mean(axis=1, dtype=np.float32)
    else:
        mono = raw.astype(np.float32)
    mono /= scale
    return mono


def band_edges(min_freq: float, max_freq: float, bars: int, sample_rate: int) -> np.ndarray:
    """Return bars+1 log-spaced band edges in Hz, capped at the Nyquist frequency."""
    nyquist = sample_rate / 2
    top = min(max_freq, nyquist * 0.95)
    return np.geomspace(max(min_freq, 1.0), max(top, min_freq * 2), bars + 1)


def compute_bands(mono: np.ndarray, sample_rate: int, edges: np.ndarray) -> list[float]:
    """
    Return one normalized level per band for one FFT window.

    :param mono: The window's samples, float32 in -1.0..1.0.
    :param sample_rate: The PCM sample rate in Hz.
    :param edges: The band edges in Hz, from band_edges().
    """
    windowed = mono * np.hanning(mono.size)
    spectrum = np.abs(np.fft.rfft(windowed))
    freqs = np.fft.rfftfreq(mono.size, 1 / sample_rate)
    # scale so a full-scale sine reads close to 1.0
    spectrum /= max(1.0, mono.size / 4)
    levels = []
    for index in range(len(edges) - 1):
        mask = (freqs >= edges[index]) & (freqs < edges[index + 1])
        levels.append(float(spectrum[mask].max()) if mask.any() else 0.0)
    return [min(1.0, level) for level in levels]


class ViewerQueue:
    """Outbound queue for one viewer, bounded so a stalled browser cannot stall the tap."""

    def __init__(self, capacity: int = VIEWER_QUEUE_FRAMES) -> None:
        """Initialize the queue."""
        self._items: deque[str] = deque()
        self._capacity = capacity
        self._wakeup = asyncio.Event()

    def push(self, item: str) -> None:
        """Enqueue an item, evicting the oldest when full."""
        if len(self._items) >= self._capacity:
            self._items.popleft()
        self._items.append(item)
        self._wakeup.set()

    async def get(self) -> str:
        """Wait for and return the next item."""
        while not self._items:
            self._wakeup.clear()
            await self._wakeup.wait()
        return self._items.popleft()


class EqBarsTap:
    """One reader of a player's audio, shared by every viewer watching that player."""

    def __init__(self, player_id: str) -> None:
        """Initialize the tap for a player."""
        self.player_id = player_id
        self.queues: set[ViewerQueue] = set()
        self.task: asyncio.Task[None] | None = None
        self.state: str | None = None
        self.emitted = 0

    def fan_out(self, message: str) -> None:
        """Deliver a JSON message to every attached viewer queue."""
        for queue in self.queues:
            queue.push(message)


class EqBarsTapManager:
    """Creates, shares and tears down the audio taps."""

    def __init__(self, provider: EqBarsProvider) -> None:
        """Initialize the tap manager."""
        self.mass = provider.mass
        self.provider = provider
        self.logger = provider.logger.getChild("tap")
        self._taps: dict[str, EqBarsTap] = {}
        self._lock = asyncio.Lock()

    async def acquire(self, player: Player) -> EqBarsTap:
        """Return the shared tap for a player, creating it on first use."""
        async with self._lock:
            if (existing := self._taps.get(player.player_id)) is not None:
                return existing
            tap = EqBarsTap(player.player_id)
            self._taps[player.player_id] = tap
            tap.task = self.mass.create_task(self._run(tap))
            self.logger.info("EQ bars tap following %s", player.name)
            return tap

    def schedule_release(self, player_id: str) -> None:
        """Tear down a tap whose last viewer just left."""
        self.mass.create_task(
            self._release(player_id),
            task_id=f"ma_eq_bars_release_{player_id}",
            abort_existing=True,
        )

    async def close(self) -> None:
        """Tear down every live tap."""
        async with self._lock:
            for tap in self._taps.values():
                if tap.task is not None:
                    tap.task.cancel()
            self._taps.clear()

    async def _release(self, player_id: str) -> None:
        """Stop and forget a tap as soon as its last viewer goes."""
        async with self._lock:
            tap = self._taps.get(player_id)
            if tap is None or tap.queues:
                return
            self._taps.pop(player_id, None)
            if tap.task is not None:
                tap.task.cancel()
            self.logger.info("EQ bars tap for %s removed (viewers gone)", player_id)

    async def _run(self, tap: EqBarsTap) -> None:
        """Read the player's audio for as long as the tap lives."""
        cursor: _TrackCursor | None = None
        while True:
            try:
                cursor = await self._read_once(tap, cursor)
            except Exception as err:  # noqa: BLE001 - a source failing mid-track is a playback problem
                self.logger.debug("Tap for %s could not read: %r", tap.player_id, err)
                cursor = None
                await asyncio.sleep(IDLE_POLL_SECONDS)

    async def _read_once(self, tap: EqBarsTap, cursor: _TrackCursor | None) -> _TrackCursor | None:
        """Advance a tap by at most one buffer chunk."""
        source = self._playing_source(tap.player_id)
        if source is None:
            if cursor is not None:
                tap.fan_out('{"type": "stream/end"}')
            await asyncio.sleep(IDLE_POLL_SECONDS)
            return None
        queue, item, buffer = source
        cursor = self._align(tap, cursor, item, queue, buffer)
        try:
            # a bounded wait beats polling seconds_available: chunks that are
            # about to land get caught without an idle spin. On a rolling buffer
            # (live radio) the player still wins the chunk before a passive
            # read can observe it, so live streams emit nothing — an upstream
            # AudioBuffer limitation shared with the MilkDrop tap.
            pcm = await asyncio.wait_for(
                buffer.read_chunk_for_analysis(cursor.next_chunk), READ_WAIT_SECONDS
            )
        except TimeoutError:
            # nothing landed this pass; the next one rechecks the queue state
            await asyncio.sleep(IDLE_POLL_SECONDS)
            return cursor
        except AudioBufferEOF:
            # past the end of a track that is still finishing
            await asyncio.sleep(IDLE_POLL_SECONDS)
            return cursor
        except AudioBufferDiscarded:
            # evicted from the retained window; the next pass catches up
            await asyncio.sleep(IDLE_POLL_SECONDS)
            return cursor
        self._emit_chunk(tap, cursor, pcm, buffer.pcm_format)
        # a resident chunk is read without suspending, so a catch-up burst
        # would otherwise hold the event loop for its whole length
        await asyncio.sleep(0)
        return cursor

    def _playing_source(self, player_id: str) -> tuple[PlayerQueue, QueueItem, AudioBuffer] | None:
        """Return the queue, item and PCM buffer of what a player is playing right now."""
        tap = self._taps.get(player_id)
        state = "playing"
        queue = self.mass.player_queues.get_active_queue(player_id)
        if queue is None:
            state = "no_queue"
        elif queue.state != PlaybackState.PLAYING:
            state = f"queue_{queue.state}"
        else:
            item = queue.current_item
            if item is None:
                state = "no_item"
            elif item.streamdetails is None:
                state = "no_streamdetails"
            elif (buffer := cast("AudioBuffer | None", item.streamdetails.buffer)) is None:
                state = "no_buffer"
            else:
                if tap is not None and tap.state != state:
                    tap.state = state
                    self.logger.debug("EQ bars tap for %s reading buffer", player_id)
                return queue, item, buffer
        if tap is not None and tap.state != state:
            tap.state = state
            self.logger.debug("EQ bars tap for %s sees %s", player_id, state)
        return None

    def _align(
        self,
        tap: EqBarsTap,
        cursor: _TrackCursor | None,
        item: QueueItem,
        queue: PlayerQueue,
        buffer: AudioBuffer,
    ) -> _TrackCursor:
        """
        Return a cursor whose timeline still matches what the player is playing.

        A new track, a seek, a resume or a speed change re-anchors the media
        timeline to the relay clock.
        """
        playhead = queue.corrected_elapsed_time
        speed = queue.playback_speed
        oldest = buffer.first_buffered_chunk
        if (
            cursor is not None
            and cursor.item_id == item.queue_item_id
            and cursor.speed == speed
            and abs(cursor.playhead() - playhead) <= RESYNC_THRESHOLD_SECONDS * speed
        ):
            cursor.next_chunk = max(cursor.next_chunk, oldest)
            return cursor
        start_chunk = max(int(max(0.0, playhead)), oldest)
        cursor = _TrackCursor(
            item_id=item.queue_item_id,
            anchor_us=server_now_us() - int(playhead / speed * 1_000_000),
            next_chunk=start_chunk,
            carry=np.zeros(0, dtype=np.float32),
            carry_media=float(start_chunk),
            speed=speed,
        )
        tap.fan_out('{"type": "stream/clear"}')
        return cursor

    def _emit_chunk(
        self, tap: EqBarsTap, cursor: _TrackCursor, pcm: bytes, pcm_format: AudioFormat
    ) -> None:
        """Turn one second of PCM into spectrum band frames and fan them out."""
        sample_rate = pcm_format.sample_rate
        mono = pcm_to_mono(pcm, pcm_format)
        chunk_media = float(cursor.next_chunk)
        if abs(cursor.carry_media + cursor.carry.size / sample_rate - chunk_media) > 0.001:
            # the leftover belongs to audio we are no longer continuing from
            cursor.carry = np.zeros(0, dtype=np.float32)
            cursor.carry_media = chunk_media
        mono = np.concatenate([cursor.carry, mono])
        edges = band_edges(
            self.provider.min_freq, self.provider.max_freq, self.provider.bars, sample_rate
        )
        offset = 0
        while mono.size - offset >= FFT_SIZE:
            window = mono[offset : offset + FFT_SIZE]
            offset += FFT_SIZE
            levels = compute_bands(window, sample_rate, edges)
            # stamped at the end of the window, the instant it finishes sounding
            end_media = cursor.carry_media + offset / sample_rate
            ts_us = cursor.media_to_clock_us(end_media)
            tap.fan_out(
                dumps({"type": "bands", "payload": {"ts_us": ts_us, "levels": levels}}).decode()
            )
        cursor.carry = mono[offset:].copy()
        cursor.carry_media += offset / sample_rate
        cursor.next_chunk += 1
        tap.emitted += 1
        if tap.emitted % 10 == 1:
            self.logger.debug("EQ bars tap for %s emitted chunk %d", tap.player_id, tap.emitted)


@dataclasses.dataclass
class _TrackCursor:
    """Where a tap has read to in the current track, and how its media time maps to the clock."""

    item_id: str
    # Clock time at which this track's media time zero was (or will be) audible.
    anchor_us: int
    # Next 1-second buffer chunk to read; chunk N is second N of the track.
    next_chunk: int
    # Samples left over from the previous chunk, and the media time they start at.
    carry: np.ndarray
    carry_media: float
    # Media seconds per wall-clock second (atempo, audiobooks/podcasts).
    speed: float = 1.0

    def playhead(self) -> float:
        """Return where the anchor says the audible playhead is now, in media seconds."""
        return (server_now_us() - self.anchor_us) / 1_000_000 * self.speed

    def media_to_clock_us(self, media_seconds: float) -> int:
        """Return the clock time at which a media position becomes audible."""
        return self.anchor_us + int(media_seconds / self.speed * 1_000_000)


class EqBarsRelay:
    """WebSocket relay serving spectrum band levels to browser viewers."""

    def __init__(self, provider: EqBarsProvider) -> None:
        """Initialize the relay."""
        self.provider = provider
        self.mass = provider.mass
        self.logger = provider.logger.getChild("relay")
        self.taps = EqBarsTapManager(provider)
        self._unregister: Callable[[], None] | None = None
        self._sessions: set[web.WebSocketResponse] = set()

    def setup(self) -> None:
        """Register the WebSocket route on the MA webserver."""
        self._unregister = self.mass.webserver.register_dynamic_route(
            RELAY_ROUTE, self._handle_ws, "GET"
        )
        self.logger.info("EQ bars visualizer relay active on %s", RELAY_ROUTE)

    async def close(self) -> None:
        """Unregister the route, close live viewers, and tear down the taps."""
        if self._unregister is not None:
            self._unregister()
            self._unregister = None
        for ws in list(self._sessions):
            with suppress(Exception):
                await ws.close()
        await self.taps.close()

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        """Serve one browser connection: tap the target player's audio and stream band levels."""
        ws = web.WebSocketResponse(heartbeat=25)
        await ws.prepare(request)

        if not await self._authenticate(request, ws):
            return ws
        return await self._serve_viewer(request, ws)

    async def handle_page_ws(self, request: web.Request) -> web.WebSocketResponse:
        """
        Serve a viewer connection from the provider's own page.

        The provider-page route re-checks the user and the page's scope on every
        request and runs this as that user, so the token handshake the public
        route needs does not apply here.
        """
        ws = web.WebSocketResponse(heartbeat=25)
        await ws.prepare(request)
        return await self._serve_viewer(request, ws)

    async def _serve_viewer(
        self, request: web.Request, ws: web.WebSocketResponse
    ) -> web.WebSocketResponse:
        """Stream band levels of the target player over a prepared connection."""
        query = request.query.get("player")
        target = self._resolve_target(query)
        if target is None:
            self.logger.warning("No player to visualize for %s", query or "any player")
            await ws.send_str(dumps({"type": "error", "message": "no such player"}).decode())
            await ws.close()
            return ws
        self.logger.debug("Viewer session: query=%r -> target %s", query, target.name)

        queue = ViewerQueue()
        tap = await self.taps.acquire(target)
        tap.queues.add(queue)
        self._sessions.add(ws)

        try:
            await ws.send_str(
                dumps(
                    {
                        "type": "stream/start",
                        "payload": {
                            "bands": self.provider.bars,
                            "min_freq": self.provider.min_freq,
                            "max_freq": self.provider.max_freq,
                        },
                    }
                ).decode()
            )
            await self._serve_session(ws, queue)
        finally:
            self._sessions.discard(ws)
            tap.queues.discard(queue)
            self.taps.schedule_release(target.player_id)
            if not ws.closed:
                await ws.close()
        return ws

    def _resolve_target(self, query: str | None) -> Player | None:
        """Return the player a viewer asked for, or the first playing player."""
        if query:
            return self.mass.players.get_player(query)
        for player in self.mass.players.all_players():
            if player.playback_state == PlaybackState.PLAYING:
                return player
        return None

    async def _authenticate(self, request: web.Request, ws: web.WebSocketResponse) -> bool:
        """
        Authenticate a viewer connection, mirroring the MilkDrop relay handshake.

        Ingress requests are authenticated by Home Assistant via headers;
        everything else must send {"type": "auth", "token": ...} first.
        """
        if is_request_from_ingress(request):
            if await get_authenticated_user(request) is not None:
                return True
            reason: bytes = b"Ingress authentication failed"
        else:
            auth_reason = await self._auth_reason(ws)
            if auth_reason is None:
                await ws.send_str('{"type": "auth_ok"}')
                return True
            reason = auth_reason
        self.logger.warning("Rejected viewer from %s: %s", request.remote, reason.decode())
        await ws.close(code=4001, message=reason)
        return False

    async def _auth_reason(self, ws: web.WebSocketResponse) -> bytes | None:
        """
        Run the token handshake for a non-ingress viewer.

        :param ws: The prepared WebSocket response.
        :return: Why the handshake failed, or None when it succeeded.
        """
        try:
            async with asyncio.timeout(10):
                msg = await ws.receive()
        except TimeoutError:
            return b"Authentication timed out"
        if msg.type != WSMsgType.TEXT:
            return b"Expected text message for auth"
        try:
            auth_data = loads(msg.data)
        except ValueError:
            return b"Invalid JSON in auth message"
        if auth_data.get("type") != "auth" or not (token := auth_data.get("token")):
            return b"First message must be auth with a token"
        if await self.mass.webserver.auth.authenticate_with_token(token) is None:
            return b"Invalid or expired token"
        return None

    async def _serve_session(self, ws: web.WebSocketResponse, queue: ViewerQueue) -> None:
        """Pump band frames to the browser and answer its time-sync pings."""

        async def pump() -> None:
            while True:
                await ws.send_str(await queue.get())

        pump_task = asyncio.create_task(pump())
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data: dict[str, Any] = loads(msg.data)
                except ValueError:
                    self.logger.debug("Ignoring malformed viewer message", exc_info=True)
                    continue
                if data.get("type") == "client/time":
                    received_us = server_now_us()
                    await ws.send_str(
                        dumps(
                            {
                                "type": "server/time",
                                "payload": {
                                    "client_transmitted": (data.get("payload") or {}).get(
                                        "client_transmitted"
                                    ),
                                    "server_received": received_us,
                                    "server_transmitted": server_now_us(),
                                },
                            }
                        ).decode()
                    )
                elif data.get("type") == "client/goodbye":
                    break
        finally:
            pump_task.cancel()
            with suppress(asyncio.CancelledError, ConnectionError, RuntimeError):
                await pump_task
