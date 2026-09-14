"""Together sessions (milestone 1.2.0).

One active shared watch-session per owner. The client plays the media
locally; the server keeps one authoritative session record plus a wall-clock
position in Redis, fans out ``together_sync`` to the owner's other devices
(origin excluded), attaches the snapshot to companion ``done`` frames, and
renders a ``[TOGETHER — NOW]`` block into the companion system prompt.
Hard-gated by needs shutdown, effective availability, and the owner soft
block. Master flag ``TOGETHER_ENABLED``; OFF is fully inert (zero keys, no
capability, frames rejected as ``unknown_frame_type``, ``GET /together``
answers 403).

Ported from the Akane together-sessions design with the locked deviations
recorded in BRIDGE_CORE_ENGINE_SPEC.md: no intimacy gate and no loop-reset /
schedule-phase gate, server-level capability advertisement, the application-
level ``expires_ts`` sweep instead of Redis EXPIRE, and a dedicated 30s poll
task instead of an autonomy tick.

Together actions are never LLM turns: zero model calls, no history writes,
no turn lock. The server is the clock reference; clients re-sync on every
``together_sync`` and never trust local clocks as truth.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import uuid
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlencode, urlsplit

from .cache import RedisCache
from .config import Config, parse_chain
from .connections import Connection, ConnectionManager
from .constants import (
    TOGETHER_ENDED_TTL_SECONDS,
    TOGETHER_POLL_INTERVAL_SECONDS,
    TOGETHER_TITLE_MAX,
    together_key,
)
from .web_tools import (
    PrivateAddressError,
    WebToolError,
    _resolve_public_target_async,
    fetch_json_public,
)

log = logging.getLogger("bridge.together")

_ACTIONS: tuple[str, ...] = ("start", "pause", "resume", "seek", "end")
_ACTIVE_STATES: tuple[str, ...] = ("playing", "paused")

_YOUTUBE_HOSTS: frozenset[str] = frozenset(
    {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
)
_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
_URL_MAX_CHARS = 2048
_OEMBED_ENDPOINT = "https://www.youtube.com/oembed"


class TogetherInvalid(ValueError):
    """A display-safe together-frame validation refusal."""


def _error_frame(code: str, message: str, details: dict | None = None) -> dict:
    """Standard error frame shape (``core.bridge.error_frame``), non-terminal."""
    return {
        "type": "error",
        "error": {"code": code, "message": message, "details": details or {}},
    }


def position_now_ms(doc: dict, now: float) -> int:
    """Derived playback position (the shared clock, real wall time).

    Stored position plus elapsed wall time while ``playing``; the stored
    position is authoritative otherwise. Clamped to ``duration_ms`` when
    known, never scaled, never negative.
    """
    try:
        position = int(doc.get("position_ms", 0) or 0)
    except (TypeError, ValueError):
        position = 0
    if doc.get("state") == "playing":
        try:
            updated_ts = float(doc.get("updated_ts", now))
        except (TypeError, ValueError):
            updated_ts = now
        position += max(0, int((now - updated_ts) * 1000))
    duration = doc.get("duration_ms")
    if (
        isinstance(duration, (int, float))
        and not isinstance(duration, bool)
        and duration > 0
    ):
        position = min(position, int(duration))
    return max(0, position)


def snapshot_of(doc: dict, now: float) -> dict:
    """Wire snapshot of a session record with the derived position."""
    snapshot = {
        "id": doc.get("id", ""),
        "kind": doc.get("kind", "watch"),
        "provider": doc.get("provider", ""),
        "url": doc.get("url", ""),
        "video_id": doc.get("video_id", ""),
        "title": doc.get("title", ""),
        "state": doc.get("state", "ended"),
        "position_ms": position_now_ms(doc, now),
        "updated_ts": doc.get("updated_ts", now),
        "started_ts": doc.get("started_ts", now),
        "duration_ms": doc.get("duration_ms"),
    }
    if doc.get("state") == "ended":
        snapshot["ended_reason"] = doc.get("ended_reason", "ended")
    return snapshot


def _youtube_video_id(host: str, parts: Any) -> str:
    if host == "youtu.be":
        candidate = parts.path.lstrip("/").split("/")[0]
    elif parts.path == "/watch":
        candidate = parse_qs(parts.query).get("v", [""])[0]
    elif parts.path.startswith("/shorts/"):
        candidate = parts.path[len("/shorts/"):].split("/")[0]
    elif parts.path.startswith("/embed/"):
        candidate = parts.path[len("/embed/"):].split("/")[0]
    else:
        raise TogetherInvalid("Unsupported YouTube URL shape.")
    if not _VIDEO_ID_RE.fullmatch(candidate or ""):
        raise TogetherInvalid("The YouTube video id is not valid.")
    return candidate


async def parse_together_url(
    raw_url: str,
    providers: tuple[str, ...] | list[str],
    *,
    resolve: Callable[[str], Awaitable[Any]] = _resolve_public_target_async,
) -> tuple[str, str, str]:
    """Validate and canonicalize a together URL; deterministic, no LLM.

    HTTPS only, no credentials, port 443 only, and every resolved address
    must be a global unicast address (the ``core.web_tools`` jail). YouTube
    shapes (``watch?v=``, ``youtu.be``, ``/shorts/``, ``/embed/``)
    canonicalize to ``https://www.youtube.com/watch?v=<id>`` after validating
    the 11-char video id; other hosts require the ``direct`` provider and
    pass through otherwise unvalidated beyond the host jail.

    Returns ``(canonical_url, provider, video_id)``; raises
    ``TogetherInvalid`` with a display-safe message on any refusal.
    """
    text = (raw_url or "").strip()
    if not text or len(text) > _URL_MAX_CHARS:
        raise TogetherInvalid("The URL is not valid.")
    try:
        parts = urlsplit(text)
    except ValueError:
        raise TogetherInvalid("The URL is not valid.") from None
    if parts.scheme.lower() != "https":
        raise TogetherInvalid("Only HTTPS URLs are allowed.")
    host = (parts.hostname or "").lower().strip(".")
    if not host:
        raise TogetherInvalid("The URL is not valid.")
    provider = "youtube" if host in _YOUTUBE_HOSTS else "direct"
    if provider == "direct" and "direct" not in {p.lower() for p in providers}:
        raise TogetherInvalid("This media host is not allowed.")
    if provider == "youtube":
        video_id = _youtube_video_id(host, parts)
        canonical = f"https://www.youtube.com/watch?v={video_id}"
    else:
        video_id = ""
        canonical = text  # pass-through beyond the host jail
    try:
        await resolve(canonical)
    except PrivateAddressError:
        raise TogetherInvalid("Private or local addresses are not allowed.") from None
    except WebToolError:
        raise TogetherInvalid("The URL host could not be verified.") from None
    return canonical, provider, video_id


async def fetch_oembed_title(canonical_url: str) -> str:
    """Best-effort YouTube oEmbed title (no API key); empty on any failure."""
    query = urlencode({"url": canonical_url, "format": "json"})
    data = await fetch_json_public(f"{_OEMBED_ENDPOINT}?{query}")
    if not data:
        return ""
    return str(data.get("title") or "").strip()[:TOGETHER_TITLE_MAX]


def render_prompt_block(snapshot: dict | None) -> str:
    """The ``[TOGETHER — NOW]`` block for the companion system prompt.

    Position is coarse ("about N minutes in", never raw ms). The closing law
    is deliberate: she experiences the couch, not the client machinery.
    """
    if not snapshot or snapshot.get("state") not in _ACTIVE_STATES:
        return ""
    minutes = max(0, int(snapshot.get("position_ms", 0))) // 60000
    state = "playing" if snapshot.get("state") == "playing" else "paused"
    title = str(snapshot.get("title", "")).strip()
    what = f"{title} is {state}" if title else f"A video is {state}"
    kind = str(snapshot.get("kind", "watch"))
    return (
        "[TOGETHER — NOW]\n"
        f"You are on the couch with the owner ({kind}). "
        f"{what}, about {minutes} minutes in.\n"
        "This is current. History times and places stay PAST.\n"
        "Speak as yourself, next to the owner. "
        "Never say player, iframe, sync, API, or YouTube API."
    )


def _position_field(frame: dict, *, required: bool = False, default: int = 0) -> int:
    """Bounded nonnegative integer millisecond field."""
    raw = frame.get("position_ms")
    if raw is None:
        if required:
            raise TogetherInvalid("seek requires position_ms.")
        return default
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or (isinstance(raw, float) and not math.isfinite(raw))
        or raw < 0
    ):
        raise TogetherInvalid("position_ms must be a nonnegative number.")
    return int(raw)


class TogetherEngine:
    """Together-session engine: validation, gates, mutations, fan-out.

    Gate checks come from the bridge-owned ``gate_probe`` (needs shutdown,
    effective availability, owner soft block); ``resolver`` and
    ``title_fetch`` are injectable so tests need no network. All mutations
    run under the per-owner together lock; every successful action persists
    first, then sends the fresh snapshot to the origin connection and fans
    out ``together_sync`` to the owner's other devices.
    """

    def __init__(
        self,
        config: Config,
        cache: RedisCache,
        connections: ConnectionManager,
        *,
        gate_probe: Callable[[str], Awaitable[str]] | None = None,
        resolver: Callable[[str], Awaitable[Any]] = _resolve_public_target_async,
        title_fetch: Callable[[str], Awaitable[str]] | None = None,
    ) -> None:
        self.config = config
        self.cache = cache
        self.connections = connections
        self._gate_probe = gate_probe
        self.resolver = resolver
        self.title_fetch = title_fetch or fetch_oembed_title

    # -- store ------------------------------------------------------------

    async def _load(self, owner: str) -> dict | None:
        """Read the session record, sweeping an expired ended record."""
        raw = await self.cache.get_value(together_key(owner))
        if not raw:
            return None
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError:
            log.warning("Corrupt together session ignored for owner")
            return None
        if not isinstance(doc, dict):
            return None
        if doc.get("state") == "ended":
            try:
                expires_ts = float(doc.get("expires_ts", 0) or 0)
            except (TypeError, ValueError):
                expires_ts = 0.0
            if expires_ts and time.time() >= expires_ts:
                await self.cache.delete(together_key(owner))
                return None
        return doc

    async def _save(self, owner: str, doc: dict) -> None:
        await self.cache.set_value(together_key(owner), json.dumps(doc))

    async def snapshot(self, owner: str) -> dict | None:
        """Last session snapshot with the derived position (read-only)."""
        if not self.config.TOGETHER_ENABLED:
            return None
        doc = await self._load(owner)
        if doc is None:
            return None
        return snapshot_of(doc, time.time())

    # -- gates --------------------------------------------------------------

    async def _gate_reason(self, owner: str) -> str:
        """First active hard-gate reason, or "" when the gates are clear."""
        if self._gate_probe is None:
            return ""
        try:
            return str(await self._gate_probe(owner) or "")
        except Exception:  # noqa: BLE001 - advisory gate never breaks sessions
            log.debug("together gate probe failed", exc_info=True)
            return ""

    # -- actions --------------------------------------------------------------

    @staticmethod
    def _end_doc(doc: dict, reason: str) -> dict:
        """Freeze the clock and stamp the ended record (14d sweep field)."""
        now = time.time()
        return {
            **doc,
            "state": "ended",
            "position_ms": position_now_ms(doc, now),
            "updated_ts": now,
            "ended_reason": reason,
            "expires_ts": now + TOGETHER_ENDED_TTL_SECONDS,
        }

    async def _start_doc(self, frame: dict) -> dict:
        kind = frame.get("kind", "watch")
        if kind != "watch":
            raise TogetherInvalid("kind must be 'watch' ('listen' is reserved).")
        url = frame.get("url")
        if not isinstance(url, str) or not url.strip():
            raise TogetherInvalid("start requires a url.")
        canonical, provider, video_id = await parse_together_url(
            url, self._providers(), resolve=self.resolver
        )
        title = ""
        if provider == "youtube":
            try:
                title = await self.title_fetch(canonical)
            except Exception:  # noqa: BLE001 - best-effort metadata
                log.debug("together oEmbed title fetch failed", exc_info=True)
                title = ""
        now = time.time()
        return {
            "id": f"tog_{uuid.uuid4().hex[:16]}",
            "kind": "watch",
            "provider": provider,
            "url": canonical,
            "video_id": video_id,
            "title": title[:TOGETHER_TITLE_MAX],
            "state": "playing",
            "position_ms": _position_field(frame),
            "updated_ts": now,
            "started_ts": now,
            "duration_ms": None,
        }

    async def _mutate(self, action: str, doc: dict | None, frame: dict) -> dict:
        if action == "start":
            # A new start replaces any previous session.
            return await self._start_doc(frame)
        if doc is None or doc.get("state") not in _ACTIVE_STATES:
            raise TogetherInvalid("No active together session.")
        now = time.time()
        if action == "pause":
            return {
                **doc,
                "state": "paused",
                "position_ms": _position_field(
                    frame, default=position_now_ms(doc, now)
                ),
                "updated_ts": now,
            }
        if action == "resume":
            return {
                **doc,
                "state": "playing",
                "position_ms": _position_field(
                    frame, default=position_now_ms(doc, now)
                ),
                "updated_ts": now,
            }
        if action == "seek":
            # Seek keeps the current state; the stored position is
            # authoritative again from this point.
            return {
                **doc,
                "position_ms": _position_field(frame, required=True),
                "updated_ts": now,
            }
        return self._end_doc(doc, "ended")

    def _providers(self) -> tuple[str, ...]:
        return tuple(part.lower() for part in parse_chain(self.config.TOGETHER_PROVIDERS))

    async def _broadcast(
        self, owner: str, snapshot: dict, exclude: Connection | None = None
    ) -> None:
        frame = {"type": "together_sync", "together": snapshot}
        try:
            await self.connections.fan_out(
                owner,
                frame,
                exclude_connection_id=exclude.connection_id if exclude else None,
            )
        except Exception:  # noqa: BLE001 - fanout failure never rolls back
            log.warning("together_sync fanout failed; persistence stands")

    async def handle(self, conn: Connection, frame: dict) -> None:
        """One inbound ``together`` frame: validate, gate, mutate, fan out.

        Never an LLM turn: zero model calls, no history write, no turn lock.
        """
        owner = conn.user_id
        action = frame.get("action")
        if not isinstance(action, str) or action.strip().lower() not in _ACTIONS:
            await conn.send_json(
                _error_frame("together_invalid", "Unknown together action.")
            )
            return
        action = action.strip().lower()
        async with self.connections.together_lock(owner):
            doc = await self._load(owner)
            active = doc is not None and doc.get("state") in _ACTIVE_STATES
            reason = await self._gate_reason(owner)
            if reason and action == "start":
                await conn.send_json(
                    _error_frame(
                        "together_unavailable",
                        "Together sessions are unavailable right now.",
                        {"reason": reason},
                    )
                )
                return
            if reason and active:
                # A gate flipped while the session was active: end it on the
                # spot. The origin learns the reason via the error frame;
                # the owner's other devices receive the ended snapshot.
                ended = self._end_doc(doc, reason)
                await self._save(owner, ended)
                await self._broadcast(
                    owner, snapshot_of(ended, time.time()), exclude=conn
                )
                log.info("Together session ended by gate (%s)", reason)
                await conn.send_json(
                    _error_frame(
                        "together_unavailable",
                        "The together session ended.",
                        {"reason": reason},
                    )
                )
                return
            try:
                doc = await self._mutate(action, doc, frame)
            except TogetherInvalid as exc:
                await conn.send_json(_error_frame("together_invalid", str(exc)))
                return
            await self._save(owner, doc)
            snapshot = snapshot_of(doc, time.time())
            await conn.send_json({"type": "together_sync", "together": snapshot})
            await self._broadcast(owner, snapshot, exclude=conn)

    # -- poll enforcement ----------------------------------------------------

    async def enforce_hard_gates(self, owner: str) -> None:
        """Poll path: end an active session whose gate flipped while idle.

        A session cannot outlive a gate that flipped while nobody sent a
        frame; the ended snapshot is broadcast to every owner connection.
        """
        async with self.connections.together_lock(owner):
            doc = await self._load(owner)
            if doc is None or doc.get("state") not in _ACTIVE_STATES:
                return
            reason = await self._gate_reason(owner)
            if not reason:
                return
            ended = self._end_doc(doc, reason)
            await self._save(owner, ended)
            await self._broadcast(owner, snapshot_of(ended, time.time()))
            log.info("Together session ended by gate (%s)", reason)

    async def poll_loop(self, owner: str, stop: asyncio.Event) -> None:
        """Cancel-safe background poll (gate enforcement every 30s)."""
        while not stop.is_set():
            try:
                await self.enforce_hard_gates(owner)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - background task owns its errors
                log.warning("Together poll failed", exc_info=True)
            try:
                await asyncio.wait_for(
                    stop.wait(), timeout=TOGETHER_POLL_INTERVAL_SECONDS
                )
            except asyncio.TimeoutError:
                continue


__all__ = [
    "TogetherEngine",
    "TogetherInvalid",
    "fetch_oembed_title",
    "parse_together_url",
    "position_now_ms",
    "render_prompt_block",
    "snapshot_of",
]
