"""Together sessions tests (milestone 1.2.0).

Covers the shared clock math, the URL jail, the prompt block, the WS action
flows (start/pause/resume/seek/end), the hard gates (needs shutdown,
companion_unavailable, owner soft block), the companion done/prompt
integration, and flag-off inertness. The URL resolver and the oEmbed fetch
are stubbed everywhere except the literal-IP jail tests — no network in
tests.
"""

from __future__ import annotations

import asyncio
import json
import time
import unittest

from fastapi.testclient import TestClient

from core.app import create_app
from core.bridge import Bridge
from core.cache import RedisCache
from core.config import Config
from core.constants import TOGETHER_ENDED_TTL_SECONDS, together_key
from core.together import (
    TogetherInvalid,
    parse_together_url,
    position_now_ms,
    render_prompt_block,
    snapshot_of,
)

from fakes import (
    FakeLLM,
    FakeNeeds,
    FakeOwnerProfile,
    FakeRedis,
    FakeSchedule,
    make_config,
)

YOUTUBE_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
VIDEO_ID = "dQw4w9WgXcQ"
CANONICAL = f"https://www.youtube.com/watch?v={VIDEO_ID}"


async def _resolve_ok(url: str):
    return object()


async def _resolve_never(url: str):
    raise AssertionError("the resolver should not be called for this URL")


async def _title_ok(url: str) -> str:
    return "Fake Video Title"


async def _title_fail(url: str) -> str:
    raise RuntimeError("oEmbed is down")


def build_app(config: Config | None = None, llm: FakeLLM | None = None):
    fake_redis = FakeRedis()
    config = config or make_config(TOGETHER_ENABLED=True)
    llm = llm or FakeLLM()
    app = create_app(config, cache=RedisCache(fake_redis), llm=llm,
                     tailscale_addresses=set())
    bridge = app.state.bridge
    bridge.together.resolver = _resolve_ok
    bridge.together.title_fetch = _title_ok
    return app, fake_redis, llm


class RecordingWS:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_json(self, frame: dict) -> None:
        self.frames.append(frame)


class PositionMathTest(unittest.TestCase):
    def test_playing_adds_elapsed_wall_time(self):
        now = time.time()
        doc = {"state": "playing", "position_ms": 1000, "updated_ts": now - 10,
               "duration_ms": None}
        self.assertEqual(position_now_ms(doc, now), 11000)

    def test_paused_position_is_authoritative(self):
        now = time.time()
        doc = {"state": "paused", "position_ms": 1000, "updated_ts": now - 10,
               "duration_ms": None}
        self.assertEqual(position_now_ms(doc, now), 1000)

    def test_ended_position_is_authoritative(self):
        now = time.time()
        doc = {"state": "ended", "position_ms": 1000, "updated_ts": now - 10,
               "duration_ms": None}
        self.assertEqual(position_now_ms(doc, now), 1000)

    def test_clamped_to_known_duration(self):
        now = time.time()
        doc = {"state": "playing", "position_ms": 1000, "updated_ts": now - 10,
               "duration_ms": 5000}
        self.assertEqual(position_now_ms(doc, now), 5000)

    def test_never_negative(self):
        now = time.time()
        doc = {"state": "playing", "position_ms": 0, "updated_ts": now + 5,
               "duration_ms": None}
        self.assertEqual(position_now_ms(doc, now), 0)

    def test_snapshot_derives_position_and_marks_ended(self):
        now = time.time()
        doc = {"id": "tog_1", "kind": "watch", "provider": "youtube",
               "url": CANONICAL, "video_id": VIDEO_ID, "title": "T",
               "state": "playing", "position_ms": 0, "updated_ts": now - 60,
               "started_ts": now - 60, "duration_ms": None}
        snapshot = snapshot_of(doc, now)
        self.assertEqual(snapshot["position_ms"], 60000)
        self.assertNotIn("ended_reason", snapshot)
        ended = dict(doc, state="ended", ended_reason="ended")
        ended_snapshot = snapshot_of(ended, now)
        self.assertEqual(ended_snapshot["position_ms"], 0)
        self.assertEqual(ended_snapshot["ended_reason"], "ended")


class UrlJailTest(unittest.IsolatedAsyncioTestCase):
    async def test_watch_shape_canonicalizes(self):
        canonical, provider, video_id = await parse_together_url(
            YOUTUBE_URL, ("youtube",), resolve=_resolve_ok
        )
        self.assertEqual(canonical, CANONICAL)
        self.assertEqual(provider, "youtube")
        self.assertEqual(video_id, VIDEO_ID)

    async def test_youtu_be_shape_canonicalizes(self):
        canonical, _, video_id = await parse_together_url(
            "https://youtu.be/dQw4w9WgXcQ?t=42", ("youtube",), resolve=_resolve_ok
        )
        self.assertEqual(canonical, CANONICAL)
        self.assertEqual(video_id, VIDEO_ID)

    async def test_shorts_shape_canonicalizes(self):
        canonical, _, _ = await parse_together_url(
            "https://www.youtube.com/shorts/dQw4w9WgXcQ", ("youtube",),
            resolve=_resolve_ok,
        )
        self.assertEqual(canonical, CANONICAL)

    async def test_embed_shape_canonicalizes(self):
        canonical, _, _ = await parse_together_url(
            "https://youtube.com/embed/dQw4w9WgXcQ", ("youtube",),
            resolve=_resolve_ok,
        )
        self.assertEqual(canonical, CANONICAL)

    async def test_http_refused(self):
        with self.assertRaises(TogetherInvalid):
            await parse_together_url(
                "http://www.youtube.com/watch?v=dQw4w9WgXcQ", ("youtube",),
                resolve=_resolve_never,
            )

    async def test_private_and_loopback_refused(self):
        # Literal IPs need no DNS: the real resolver runs hermetically.
        for url in (
            "https://127.0.0.1/video.mp4",
            "https://10.0.0.1/video.mp4",
            "https://192.168.1.1/video.mp4",
            "https://[::1]/video.mp4",
        ):
            with self.assertRaises(TogetherInvalid, msg=url):
                await parse_together_url(url, ("direct",))

    async def test_credentials_refused(self):
        # The credentials check runs before DNS, so this is hermetic.
        with self.assertRaises(TogetherInvalid):
            await parse_together_url("https://user@media.example.com/v.mp4",
                                     ("direct",))

    async def test_non_youtube_host_requires_direct(self):
        with self.assertRaises(TogetherInvalid):
            await parse_together_url(
                "https://media.example.com/v.mp4", ("youtube",),
                resolve=_resolve_never,
            )

    async def test_non_youtube_host_passes_through_with_direct(self):
        raw = "https://media.example.com/v.mp4?x=1"
        canonical, provider, video_id = await parse_together_url(
            raw, ("youtube", "direct"), resolve=_resolve_ok
        )
        self.assertEqual(canonical, raw)
        self.assertEqual(provider, "direct")
        self.assertEqual(video_id, "")

    async def test_bad_video_ids_refused(self):
        for url in (
            "https://www.youtube.com/watch?v=short",
            "https://youtu.be/dQw4w9WgXcQ1",
            "https://www.youtube.com/watch?v=dQw4w9WgXc!",
            "https://www.youtube.com/watch",
            "https://youtu.be/",
        ):
            with self.assertRaises(TogetherInvalid, msg=url):
                await parse_together_url(url, ("youtube",), resolve=_resolve_never)


class PromptBlockTest(unittest.TestCase):
    def _snapshot(self, **overrides):
        snapshot = {
            "id": "tog_1",
            "kind": "watch",
            "provider": "youtube",
            "url": CANONICAL,
            "video_id": VIDEO_ID,
            "title": "Some Video",
            "state": "playing",
            "position_ms": 12 * 60000 + 30000,
            "updated_ts": 0.0,
            "started_ts": 0.0,
            "duration_ms": None,
        }
        snapshot.update(overrides)
        return snapshot

    def test_playing_block_with_title(self):
        block = render_prompt_block(self._snapshot())
        self.assertIn("[TOGETHER — NOW]", block)
        self.assertIn("You are on the couch with the owner (watch).", block)
        self.assertIn("Some Video is playing, about 12 minutes in.", block)
        self.assertIn("the owner", block)
        self.assertIn(
            "Never say player, iframe, sync, API, or YouTube API.", block
        )

    def test_position_is_coarse_never_raw_ms(self):
        block = render_prompt_block(self._snapshot())
        self.assertNotIn("750000", block)
        self.assertNotIn("position_ms", block)
        self.assertIn("about 12 minutes in", block)

    def test_paused_block(self):
        block = render_prompt_block(self._snapshot(state="paused"))
        self.assertIn("Some Video is paused, about 12 minutes in.", block)

    def test_no_title_block(self):
        block = render_prompt_block(self._snapshot(title=""))
        self.assertIn("A video is playing, about 12 minutes in.", block)

    def test_ended_or_absent_renders_nothing(self):
        self.assertEqual(render_prompt_block(self._snapshot(state="ended")), "")
        self.assertEqual(render_prompt_block(None), "")


class TogetherEngineTest(unittest.IsolatedAsyncioTestCase):
    def _bridge(self, **overrides):
        config = make_config(TOGETHER_ENABLED=True, **overrides)
        fake = FakeRedis()
        bridge = Bridge(config, RedisCache(fake), llm=FakeLLM())
        bridge.together.resolver = _resolve_ok
        bridge.together.title_fetch = _title_ok
        return bridge, fake

    def _connect(self, bridge) -> object:
        return bridge.connections.connect(RecordingWS(), "owner", client_type="test")

    async def test_start_writes_record_and_replies(self):
        bridge, fake = self._bridge()
        conn = self._connect(bridge)
        await bridge.together.handle(
            conn, {"type": "together", "action": "start", "url": YOUTUBE_URL}
        )
        frame = conn.websocket.frames[-1]
        self.assertEqual(frame["type"], "together_sync")
        snapshot = frame["together"]
        self.assertTrue(snapshot["id"].startswith("tog_"))
        self.assertEqual(snapshot["state"], "playing")
        self.assertEqual(snapshot["url"], CANONICAL)
        self.assertEqual(snapshot["video_id"], VIDEO_ID)
        self.assertEqual(snapshot["title"], "Fake Video Title")
        self.assertEqual(snapshot["position_ms"], 0)
        stored = json.loads(fake.strings[together_key("owner")])
        self.assertEqual(stored["id"], snapshot["id"])
        self.assertEqual(stored["state"], "playing")

    async def test_oembed_failure_still_starts(self):
        bridge, fake = self._bridge()
        bridge.together.title_fetch = _title_fail
        conn = self._connect(bridge)
        await bridge.together.handle(
            conn, {"type": "together", "action": "start", "url": YOUTUBE_URL}
        )
        snapshot = conn.websocket.frames[-1]["together"]
        self.assertEqual(snapshot["state"], "playing")
        self.assertEqual(snapshot["title"], "")

    async def test_start_replaces_previous_session(self):
        bridge, fake = self._bridge()
        conn = self._connect(bridge)
        await bridge.together.handle(
            conn, {"type": "together", "action": "start", "url": YOUTUBE_URL}
        )
        first_id = conn.websocket.frames[-1]["together"]["id"]
        await bridge.together.handle(
            conn,
            {"type": "together", "action": "start", "url": YOUTUBE_URL,
             "position_ms": 5000},
        )
        snapshot = conn.websocket.frames[-1]["together"]
        self.assertNotEqual(snapshot["id"], first_id)
        self.assertEqual(snapshot["state"], "playing")
        self.assertEqual(snapshot["position_ms"], 5000)

    async def test_enforce_hard_gates_ends_session_on_unavailable(self):
        bridge, fake = self._bridge(SCHEDULE_ENABLED=True)
        bridge.schedule = FakeSchedule(bridge.config, availability="free")
        conn = self._connect(bridge)
        await bridge.together.handle(
            conn, {"type": "together", "action": "start", "url": YOUTUBE_URL}
        )
        bridge.schedule.availability = "unavailable"
        await bridge.together.enforce_hard_gates("owner")
        stored = json.loads(fake.strings[together_key("owner")])
        self.assertEqual(stored["state"], "ended")
        self.assertEqual(stored["ended_reason"], "companion_unavailable")
        self.assertGreater(
            stored["expires_ts"], time.time() + TOGETHER_ENDED_TTL_SECONDS - 60
        )
        # The poll broadcast reaches every connection (no origin exclusion).
        self.assertEqual(conn.websocket.frames[-1]["type"], "together_sync")
        self.assertEqual(conn.websocket.frames[-1]["together"]["state"], "ended")

    async def test_enforce_hard_gates_needs_shutdown(self):
        bridge, fake = self._bridge()
        bridge.needs = FakeNeeds(bridge.config, bridge.cache, available=True)
        conn = self._connect(bridge)
        await bridge.together.handle(
            conn, {"type": "together", "action": "start", "url": YOUTUBE_URL}
        )
        bridge.needs.shutdown = True
        await bridge.together.enforce_hard_gates("owner")
        stored = json.loads(fake.strings[together_key("owner")])
        self.assertEqual(stored["state"], "ended")
        self.assertEqual(stored["ended_reason"], "akane_shutdown")

    async def test_enforce_hard_gates_soft_block(self):
        bridge, fake = self._bridge(OWNER_SOFT_BLOCK_ENABLED=True)
        bridge.owner_profile = FakeOwnerProfile(
            bridge.config, bridge.cache, available=True, blocked=False
        )
        conn = self._connect(bridge)
        await bridge.together.handle(
            conn, {"type": "together", "action": "start", "url": YOUTUBE_URL}
        )
        bridge.owner_profile.blocked = True
        await bridge.together.enforce_hard_gates("owner")
        stored = json.loads(fake.strings[together_key("owner")])
        self.assertEqual(stored["state"], "ended")
        self.assertEqual(stored["ended_reason"], "owner_soft_block")

    async def test_gate_precedence_shutdown_first(self):
        bridge, fake = self._bridge(OWNER_SOFT_BLOCK_ENABLED=True)
        bridge.needs = FakeNeeds(bridge.config, bridge.cache, available=True)
        bridge.owner_profile = FakeOwnerProfile(
            bridge.config, bridge.cache, available=True, blocked=True
        )
        bridge.needs.shutdown = True
        self.assertEqual(await bridge._together_gate_reason("owner"), "akane_shutdown")

    async def test_clear_gates_leave_session_alone(self):
        bridge, fake = self._bridge()
        conn = self._connect(bridge)
        await bridge.together.handle(
            conn, {"type": "together", "action": "start", "url": YOUTUBE_URL}
        )
        frames_before = len(conn.websocket.frames)
        await bridge.together.enforce_hard_gates("owner")
        stored = json.loads(fake.strings[together_key("owner")])
        self.assertEqual(stored["state"], "playing")
        self.assertEqual(len(conn.websocket.frames), frames_before)

    async def test_expired_ended_record_swept_on_read(self):
        bridge, fake = self._bridge()
        key = together_key("owner")
        fake.strings[key] = json.dumps({
            "id": "tog_old", "kind": "watch", "provider": "youtube",
            "url": CANONICAL, "video_id": VIDEO_ID, "title": "",
            "state": "ended", "position_ms": 0, "updated_ts": 1.0,
            "started_ts": 1.0, "duration_ms": None,
            "ended_reason": "ended", "expires_ts": time.time() - 1,
        })
        self.assertIsNone(await bridge.together.snapshot("owner"))
        self.assertNotIn(key, fake.strings)

    async def test_poll_loop_enforces_and_stops(self):
        bridge, fake = self._bridge(SCHEDULE_ENABLED=True)
        bridge.schedule = FakeSchedule(bridge.config, availability="free")
        conn = self._connect(bridge)
        await bridge.together.handle(
            conn, {"type": "together", "action": "start", "url": YOUTUBE_URL}
        )
        bridge.schedule.availability = "unavailable"
        stop = asyncio.Event()
        task = asyncio.create_task(bridge.together.poll_loop("owner", stop))
        await asyncio.sleep(0.1)
        stop.set()
        await asyncio.wait_for(task, timeout=2)
        stored = json.loads(fake.strings[together_key("owner")])
        self.assertEqual(stored["state"], "ended")
        self.assertEqual(stored["ended_reason"], "companion_unavailable")


class TogetherWSTest(unittest.TestCase):
    def test_capability_and_status_when_enabled(self):
        app, _, _ = build_app()
        with TestClient(app) as client:
            with client.websocket_connect("/ws/owner?client_type=desktop") as ws:
                connected = ws.receive_json()
                self.assertIn("together", connected["capabilities"])
            status = client.get("/status").json()
            self.assertTrue(status["together"]["enabled"])
            self.assertEqual(status["together"]["providers"], ["youtube"])
            self.assertTrue(status["features"]["together"])
            response = client.get("/together")
            self.assertEqual(response.status_code, 200)
            self.assertIsNone(response.json()["together"])

    def test_start_snapshot_flow(self):
        app, fake_redis, _ = build_app()
        with TestClient(app) as client:
            with client.websocket_connect("/ws/owner?client_type=desktop") as ws:
                ws.receive_json()
                ws.send_json({"type": "together", "action": "start",
                              "url": YOUTUBE_URL})
                frame = ws.receive_json()
                self.assertEqual(frame["type"], "together_sync")
                snapshot = frame["together"]
                self.assertEqual(snapshot["state"], "playing")
                self.assertEqual(snapshot["url"], CANONICAL)
                self.assertEqual(snapshot["title"], "Fake Video Title")
                self.assertEqual(snapshot["position_ms"], 0)
            response = client.get("/together").json()
            self.assertEqual(response["together"]["id"], snapshot["id"])
            self.assertEqual(response["together"]["state"], "playing")
        self.assertIn(together_key("owner"), fake_redis.strings)

    def test_two_device_fanout_excludes_origin(self):
        app, _, _ = build_app()
        with TestClient(app) as client:
            with client.websocket_connect("/ws/owner?client_type=desktop") as a:
                a.receive_json()
                with client.websocket_connect("/ws/owner?client_type=mobile") as b:
                    b.receive_json()
                    a.send_json({"type": "together", "action": "start",
                                 "url": YOUTUBE_URL})
                    # The origin gets exactly one confirmation; the other
                    # device gets exactly one fanout copy.
                    origin_sync = a.receive_json()
                    other_sync = b.receive_json()
                    self.assertEqual(origin_sync["type"], "together_sync")
                    self.assertEqual(other_sync["type"], "together_sync")
                    self.assertEqual(origin_sync["together"]["id"],
                                     other_sync["together"]["id"])

                    b.send_json({"type": "together", "action": "pause",
                                 "position_ms": 5000})
                    b_echo = b.receive_json()
                    a_fanout = a.receive_json()
                    self.assertEqual(b_echo["together"]["state"], "paused")
                    self.assertEqual(b_echo["together"]["position_ms"], 5000)
                    self.assertEqual(a_fanout["together"]["state"], "paused")

                    # Ordering proves exclusion: the next frame each side
                    # sees is the seek snapshot, not a leaked duplicate.
                    a.send_json({"type": "together", "action": "seek",
                                 "position_ms": 9000})
                    self.assertEqual(a.receive_json()["together"]["position_ms"], 9000)
                    self.assertEqual(b.receive_json()["together"]["position_ms"], 9000)

    def test_pause_resume_seek_end_flow(self):
        app, fake_redis, _ = build_app()
        with TestClient(app) as client:
            with client.websocket_connect("/ws/owner") as ws:
                ws.receive_json()
                ws.send_json({"type": "together", "action": "start",
                              "url": YOUTUBE_URL})
                self.assertEqual(ws.receive_json()["together"]["state"], "playing")

                ws.send_json({"type": "together", "action": "pause",
                              "position_ms": 30000})
                snapshot = ws.receive_json()["together"]
                self.assertEqual(snapshot["state"], "paused")
                self.assertEqual(snapshot["position_ms"], 30000)
                time.sleep(0.05)

                ws.send_json({"type": "together", "action": "resume"})
                snapshot = ws.receive_json()["together"]
                self.assertEqual(snapshot["state"], "playing")
                self.assertEqual(snapshot["position_ms"], 30000)

                ws.send_json({"type": "together", "action": "seek"})
                frame = ws.receive_json()
                self.assertEqual(frame["type"], "error")
                self.assertEqual(frame["error"]["code"], "together_invalid")

                ws.send_json({"type": "together", "action": "seek",
                              "position_ms": 60000})
                snapshot = ws.receive_json()["together"]
                self.assertEqual(snapshot["state"], "playing")
                self.assertEqual(snapshot["position_ms"], 60000)

                ws.send_json({"type": "together", "action": "end"})
                snapshot = ws.receive_json()["together"]
                self.assertEqual(snapshot["state"], "ended")
                self.assertEqual(snapshot["ended_reason"], "ended")

                ws.send_json({"type": "together", "action": "pause"})
                frame = ws.receive_json()
                self.assertEqual(frame["error"]["code"], "together_invalid")

        stored = json.loads(fake_redis.strings[together_key("owner")])
        self.assertEqual(stored["state"], "ended")
        self.assertIn("expires_ts", stored)

    def test_invalid_actions(self):
        app, fake_redis, _ = build_app()
        with TestClient(app) as client:
            with client.websocket_connect("/ws/owner") as ws:
                ws.receive_json()
                for frame in (
                    {"type": "together", "action": "rewind"},
                    {"type": "together"},
                    {"type": "together", "action": "start"},
                    {"type": "together", "action": "start",
                     "url": "http://www.youtube.com/watch?v=dQw4w9WgXcQ"},
                    {"type": "together", "action": "start",
                     "url": "https://www.youtube.com/watch?v=short"},
                    {"type": "together", "action": "start", "url": YOUTUBE_URL,
                     "kind": "listen"},
                    {"type": "together", "action": "start", "url": YOUTUBE_URL,
                     "position_ms": -5},
                ):
                    ws.send_json(frame)
                    reply = ws.receive_json()
                    self.assertEqual(reply["type"], "error", frame)
                    self.assertEqual(reply["error"]["code"], "together_invalid", frame)
        self.assertNotIn(together_key("owner"), fake_redis.strings)

    def test_gate_refusal_on_start(self):
        config = make_config(TOGETHER_ENABLED=True, SCHEDULE_ENABLED=True)
        app, fake_redis, _ = build_app(config=config)
        with TestClient(app) as client:
            # Swap in the fake after startup() so it is not replaced by the
            # real Schedule load.
            app.state.bridge.schedule = FakeSchedule(config, availability="unavailable")
            with client.websocket_connect("/ws/owner") as ws:
                ws.receive_json()
                ws.send_json({"type": "together", "action": "start",
                              "url": YOUTUBE_URL})
                reply = ws.receive_json()
                self.assertEqual(reply["type"], "error")
                self.assertEqual(reply["error"]["code"], "together_unavailable")
                self.assertEqual(reply["error"]["details"]["reason"],
                                 "companion_unavailable")
                # No active session: non-start actions answer invalid.
                ws.send_json({"type": "together", "action": "pause"})
                reply = ws.receive_json()
                self.assertEqual(reply["error"]["code"], "together_invalid")
        self.assertNotIn(together_key("owner"), fake_redis.strings)

    def test_gate_ends_active_session_on_next_action(self):
        config = make_config(TOGETHER_ENABLED=True, SCHEDULE_ENABLED=True)
        app, _, _ = build_app(config=config)
        bridge = app.state.bridge
        with TestClient(app) as client:
            bridge.schedule = FakeSchedule(config, availability="free")
            with client.websocket_connect("/ws/owner?client_type=desktop") as a:
                a.receive_json()
                with client.websocket_connect("/ws/owner?client_type=mobile") as b:
                    b.receive_json()
                    a.send_json({"type": "together", "action": "start",
                                 "url": YOUTUBE_URL})
                    a.receive_json()
                    b.receive_json()
                    bridge.schedule.availability = "unavailable"
                    a.send_json({"type": "together", "action": "pause"})
                    # The origin learns the gate reason; the other device
                    # receives the ended snapshot.
                    ended_sync = b.receive_json()
                    self.assertEqual(ended_sync["type"], "together_sync")
                    self.assertEqual(ended_sync["together"]["state"], "ended")
                    self.assertEqual(ended_sync["together"]["ended_reason"],
                                     "companion_unavailable")
                    reply = a.receive_json()
                    self.assertEqual(reply["type"], "error")
                    self.assertEqual(reply["error"]["code"], "together_unavailable")
                    self.assertEqual(reply["error"]["details"]["reason"],
                                     "companion_unavailable")
            response = client.get("/together").json()
            self.assertEqual(response["together"]["state"], "ended")
            self.assertEqual(response["together"]["ended_reason"],
                             "companion_unavailable")

    def test_done_together_and_prompt_block_while_active(self):
        llm = FakeLLM(["[EMOTION: neutral]\nHello.",
                       "[EMOTION: happy]\nAgain."])
        app, _, _ = build_app(llm=llm)
        with TestClient(app) as client:
            with client.websocket_connect("/ws/owner?client_type=desktop") as ws:
                ws.receive_json()
                ws.send_json({"type": "together", "action": "start",
                              "url": YOUTUBE_URL})
                ws.receive_json()
                ws.send_json({"type": "text", "text": "this part is great"})
                self.assertEqual(ws.receive_json()["type"], "status")
                done = ws.receive_json()
                self.assertEqual(done["type"], "done")
                self.assertEqual(done["together"]["state"], "playing")
                self.assertEqual(done["together"]["url"], CANONICAL)

                system_prompt = llm.calls[0][1][0]["content"]
                self.assertIn("[TOGETHER — NOW]", system_prompt)
                self.assertIn("the owner", system_prompt)
                self.assertIn("Fake Video Title is playing, about 0 minutes in.",
                              system_prompt)

                ws.send_json({"type": "together", "action": "end"})
                ws.receive_json()
                ws.send_json({"type": "text", "text": "that was fun"})
                self.assertEqual(ws.receive_json()["type"], "status")
                done = ws.receive_json()
                self.assertEqual(done["type"], "done")
                self.assertNotIn("together", done)
                self.assertNotIn("[TOGETHER", llm.calls[1][1][0]["content"])

    def test_wipe_removes_together_key(self):
        app, fake_redis, _ = build_app()
        with TestClient(app) as client:
            with client.websocket_connect("/ws/owner") as ws:
                ws.receive_json()
                ws.send_json({"type": "together", "action": "start",
                              "url": YOUTUBE_URL})
                ws.receive_json()
            self.assertIn(together_key("owner"), fake_redis.strings)
            response = client.post("/admin/wipe/owner",
                                   json={"confirm": "WIPE_USER"})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["wiped"])
        self.assertNotIn(together_key("owner"), fake_redis.strings)


class TogetherFlagOffTest(unittest.TestCase):
    def test_flag_off_is_fully_inert(self):
        fake_redis = FakeRedis()
        config = make_config()
        app = create_app(config, cache=RedisCache(fake_redis), llm=FakeLLM(),
                         tailscale_addresses=set())
        with TestClient(app) as client:
            bridge = app.state.bridge
            self.assertIsNone(bridge._together_task)
            self.assertIsNone(bridge._together_stop)
            with client.websocket_connect("/ws/owner?client_type=desktop") as ws:
                connected = ws.receive_json()
                self.assertNotIn("together", connected["capabilities"])
                ws.send_json({"type": "together", "action": "start",
                              "url": YOUTUBE_URL})
                reply = ws.receive_json()
                self.assertEqual(reply["type"], "error")
                self.assertEqual(reply["error"]["code"], "unknown_frame_type")
            response = client.get("/together")
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json()["error"]["code"], "feature_disabled")
            status = client.get("/status").json()
            self.assertFalse(status["together"]["enabled"])
            self.assertFalse(status["features"]["together"])
        # Flag-off parity: zero keys of any kind, together keys included.
        self.assertEqual(set(fake_redis.store) | set(fake_redis.strings), set())


if __name__ == "__main__":
    unittest.main()
