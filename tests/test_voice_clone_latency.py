"""ボイスクローンのレイテンシ記録と、推論エンジンの状態表示のテスト"""
import asyncio
import json
import os
import tempfile
import time
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.cogs.vc_handler import GuildVCState, QueueItem, VCHandlerCog, _clone_latency_fields, _expected_provider
from src.tts.manager import TTSManager, get_audio_with_meta
from src.tts.node_pool import format_machine_name
from src.tts.voice_clone_client import VoiceCloneClient
from src.utils.latency_tracker import LatencyTracker, parse_smart_worker_label
from src.utils.voice_clone_policy import CloneGrant


def _item(**kw) -> QueueItem:
    base = dict(text="こんにちは", user_id=1, user_name="u", speaker_id="clone:1", pitch="0%", speed=1.0)
    return QueueItem(**{**base, **kw})


def _grant(owner_id: int, **kw) -> CloneGrant:
    base = dict(requester_id=1, guild_id=9, epoch=1, share_epoch=1, is_owner=False, cloud_inference_allowed=False)
    return CloneGrant(owner_id=owner_id, **{**base, **kw})


class SynthesisMetaIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_calls_keep_their_own_result(self):
        """後から始まった合成が先に結果を書き込んでも、互いの結果を取り違えない"""
        manager = object.__new__(TTSManager)

        async def fake(name, delay, fallback):
            await asyncio.sleep(delay)
            manager.last_synthesis_meta = {"worker": name, "is_fallback": fallback}
            await asyncio.sleep(0.03)  # 結果を記録したあとの保存処理
            return name

        manager.get_audio_path = fake
        results = await asyncio.gather(
            asyncio.wait_for(get_audio_with_meta(manager, name="A", delay=0.01, fallback=False), 5),
            asyncio.wait_for(get_audio_with_meta(manager, name="B", delay=0.02, fallback=True), 5),
        )
        self.assertEqual([(p, m["worker"], m["is_fallback"]) for p, m in results], [("A", "A", False), ("B", "B", True)])
        self.assertEqual(manager.last_synthesis_meta["worker"], "B")

    async def test_plain_manager_uses_attribute(self):
        mgr = SimpleNamespace(get_audio_path=AsyncMock(return_value="x.wav"), last_synthesis_meta={"provider": "azure"})
        self.assertEqual(await get_audio_with_meta(mgr), ("x.wav", {"provider": "azure"}))


class CloneLatencyRecordTests(unittest.TestCase):
    def setUp(self):
        fd, self.wav = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        with wave.open(self.wav, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(b"\0\0" * 48000)  # 2 秒
        self.meta = {"worker": "GPU-A (RTX 3090)", "is_cached": False, "is_fallback": False, "provider": "voice_clone"}

    def tearDown(self):
        os.remove(self.wav)

    def _record(self, tracker, *, synth_ms, waited_for_others, waited_for_synth, meta=None):
        meta = meta or self.meta
        now = time.time()
        turn = now - waited_for_synth
        item = _item(
            queued_at=turn - waited_for_others, received_at=turn - waited_for_others,
            pre_synthesized_audio_path=self.wav, clone_synth_ms=synth_ms,
        )
        with patch.object(tracker, "_record_incident") as inc:
            rec = tracker.record(
                user_name="u", text=item.text, speaker_name="マイボイス", provider=meta["provider"],
                worker_label=meta["worker"], t_discord_created=0.0, t_received=item.received_at,
                t_queued=item.queued_at, t_dequeued=turn, t_synth_start=now - synth_ms / 1000, t_synth_end=now,
                t_play_start=now + 0.01, is_cached=meta["is_cached"], is_fallback=False,
                turn_ttfs_ms=(now + 0.01 - turn) * 1000,
                incident_context={"expected_provider": "voice_clone"},
                **_clone_latency_fields(item, meta, turn, now),
            )
            return rec, tracker._analyze_incident(rec, inc.call_args.args[1])

    def test_slow_synthesis_counts_as_first_audio_lag(self):
        tracker = LatencyTracker()
        rec, (types, causes) = self._record(tracker, synth_ms=5000, waited_for_others=0.0, waited_for_synth=5.0)
        self.assertAlmostEqual(rec.synthesis_ms, 5000, delta=1)
        self.assertAlmostEqual(rec.turn_ttfs_ms, 5010, delta=5)
        self.assertLess(rec.queue_wait_ms, 5)
        self.assertLess(rec.play_prep_ms, 50)
        self.assertEqual(rec.rtf, 2.5)
        self.assertEqual(rec.status_level, "slow")
        self.assertIn("C_SLOW_FIRST_AUDIO", types)
        self.assertNotIn("QUEUE_CONGESTION", causes)
        self.assertIn("WORKER_SLOW_CHUNK_0", causes)
        self.assertTrue(all(len(v) == 0 for v in tracker._category_samples.values()))

    def test_waiting_for_previous_speaker_is_queue_wait(self):
        rec, (types, causes) = self._record(LatencyTracker(), synth_ms=600, waited_for_others=8.0, waited_for_synth=0.0)
        self.assertAlmostEqual(rec.queue_wait_ms, 8000, delta=5)
        self.assertLess(rec.turn_ttfs_ms, 50)
        self.assertEqual(rec.initial_synth_ms, 0.0)
        self.assertEqual(rec.masking_ratio, 100.0)
        self.assertEqual(rec.status_level, "ultra")
        self.assertEqual((types, causes), (["F_QUEUE_WAIT"], ["QUEUE_CONGESTION"]))

    def test_worker_and_cache_are_reported(self):
        rec, _ = self._record(LatencyTracker(), synth_ms=600, waited_for_others=0.0, waited_for_synth=0.6)
        self.assertEqual((rec.worker_machine, rec.worker_engine), ("GPU-A (RTX 3090)", "VOICE_CLONE"))
        cached = {**self.meta, "worker": "L1/L2 キャッシュ", "is_cached": True}
        rec, _ = self._record(LatencyTracker(), synth_ms=5, waited_for_others=0.0, waited_for_synth=0.0, meta=cached)
        self.assertTrue(rec.is_cached)
        self.assertEqual(rec.synthesis_ms, 0.0)

    def test_machine_names(self):
        self.assertEqual(parse_smart_worker_label("MasterPC (CPU)", "voice_clone"), ("MasterPC (CPU)", "VOICE_CLONE"))
        self.assertEqual(
            format_machine_name("worker_pc1", {"gpu": True, "gpu_name": "NVIDIA GeForce GTX 1080 Ti"}), "pc1 (GTX 1080 Ti)"
        )

    def test_failed_clone_is_reported_as_clone_failure(self):
        item = _item(speaker_id="nanami", clone_failed=True, clone_synth_ms=60000)
        self.assertEqual(_expected_provider(item, SimpleNamespace(provider="azure")), "voice_clone")
        rec = SimpleNamespace(
            chunks=[], underrun_ms=0, buffer_headroom_ms=0, preroll_wait_ms=0, is_cached=False, turn_ttfs_ms=200, rtf=0.1,
            is_fallback=True, queue_wait_ms=0, split_ms=0, char_count=5, discord_latency_ms=0,
            system_latency_ms=60300, synthesis_ms=100, play_prep_ms=5,
        )
        ctx = {"expected_provider": "voice_clone", "clone_failed_ms": 60000}
        self.assertEqual(LatencyTracker._analyze_incident(rec, ctx), (["E_FALLBACK"], ["VOICE_CLONE_FAILED"]))

    def test_measurements_are_not_persisted(self):
        item = _item(clone_meta={"worker": "x"}, clone_synth_ms=5.0, clone_speaker_name="声", clone_failed=True, laugh_level=2)
        data = item.to_dict()
        self.assertFalse({"clone_meta", "clone_synth_ms", "clone_speaker_name", "clone_failed", "synth_task"} & set(data))
        self.assertFalse(QueueItem.from_dict({**data, "clone_failed": True}).clone_failed)
        self.assertEqual(QueueItem.from_dict(data).laugh_level, 2)


class CloneDispatchTests(unittest.IsolatedAsyncioTestCase):
    def _handler(self, get_audio_path):
        h = object.__new__(VCHandlerCog)
        h.config = SimpleNamespace(default_speaker="nanami", db_path="data/bot.db", voice_clone_timeout_seconds=60, voices={})
        h.db = MagicMock()
        h.db.get_voice_clone_profile = AsyncMock(return_value={})
        h.db.get_custom_voice = AsyncMock(return_value={"name": "ナレーター"})
        h.tts_manager = SimpleNamespace(
            get_audio_path=get_audio_path, last_synthesis_meta={"is_fallback": True, "worker": "ほかの発言"}
        )
        h._playback_loop = AsyncMock()
        return h

    async def _dispatch(self, handler, item, grant):
        state = GuildVCState(9)
        guild = SimpleNamespace(id=9, get_member=lambda _uid: SimpleNamespace(display_name="はなこ"))
        with patch("src.cogs.vc_handler.authorize_clone_use", AsyncMock(return_value=grant)), patch(
            "src.cogs.vc_handler.VoiceCloneCrypto"
        ):
            await handler._dispatch_voice_clone_item(guild, state, item)
            await asyncio.gather(*list(state.pending_clone_tasks))
        return await asyncio.wait_for(state.queue.get(), 1)

    async def test_measures_synthesis_and_names_custom_voice(self):
        real = object.__new__(TTSManager)

        async def synth(**_kw):
            await asyncio.sleep(0.05)
            real.last_synthesis_meta = {"worker": "GPU-A", "is_cached": False, "is_fallback": False, "provider": "voice_clone"}
            return "x.wav"

        got = await self._dispatch(self._handler(synth), _item(queued_at=1.0), _grant(5, is_custom=True))
        self.assertEqual(got.speaker_id, "clone:1")
        self.assertEqual(got.clone_speaker_name, "ナレーター")
        self.assertEqual(got.clone_meta["worker"], "GPU-A")
        self.assertGreaterEqual(got.clone_synth_ms, 45)
        self.assertEqual(got.queued_at, 1.0)
        self.assertFalse(got.clone_failed)

    async def test_failure_marks_item_and_restarts_queue_clock(self):
        got = await self._dispatch(
            self._handler(AsyncMock(side_effect=RuntimeError("engine down"))), _item(queued_at=1.0), _grant(1, is_owner=True)
        )
        self.assertEqual(got.speaker_id, "nanami")
        self.assertTrue(got.clone_failed)
        self.assertGreater(got.queued_at, time.time() - 5)

    async def test_speaker_names(self):
        h = self._handler(AsyncMock())
        guild = SimpleNamespace(get_member=lambda _uid: SimpleNamespace(display_name="はなこ"))
        self.assertEqual(await h._clone_speaker_name(guild, _grant(1, is_owner=True)), "マイボイス")
        self.assertEqual(await h._clone_speaker_name(guild, _grant(2)), "はなこさんの声")


class PlaybackRecordTests(unittest.IsolatedAsyncioTestCase):
    async def _play(self, state, item):
        """本物の再生ループで 1 件を再生し、レイテンシ記録に渡された値を返す"""
        h = object.__new__(VCHandlerCog)
        h.config = SimpleNamespace(voices={})
        h.db = MagicMock()
        h.tts_manager = MagicMock()
        h.bot = SimpleNamespace(loop=asyncio.get_running_loop())
        h._notify_user_speech_done = lambda: None
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.play.side_effect = lambda _src, after: after(None)
        guild = SimpleNamespace(id=9, name="g", voice_client=vc)
        await state.enqueue_bounded(item)
        with patch("src.cogs.vc_handler.authorize_clone_use", AsyncMock(return_value=_grant(1))), patch(
            "src.cogs.vc_handler.discord.FFmpegPCMAudio"
        ), patch("src.cogs.vc_handler.discord.PCMVolumeTransformer"), patch(
            "src.cogs.vc_handler._ensure_dave_session_ready"
        ), patch("src.cogs.vc_handler.latency_tracker") as tracker:
            loop_task = asyncio.create_task(h._playback_loop(guild, state))
            for _ in range(200):
                if tracker.record.called and not state.is_playing:
                    break
                await asyncio.sleep(0.01)
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
        tracker.record.assert_called_once()
        return tracker.record.call_args.kwargs

    def _clone_item(self, sent_ago, synth_ms):
        t = time.time() - sent_ago
        return _item(
            queued_at=t, received_at=t, pre_synthesized_audio_path="missing.wav", clone_synth_ms=synth_ms,
            clone_speaker_name="マイボイス", clone_meta={"worker": "GPU-A", "provider": "voice_clone", "is_cached": False},
        )

    async def test_idle_channel_reports_synthesis_as_lag(self):
        rec = await self._play(GuildVCState(9), self._clone_item(3.0, 3000))
        self.assertAlmostEqual(rec["turn_ttfs_ms"], 3000, delta=300)
        self.assertLess((rec["t_dequeued"] - rec["t_queued"]) * 1000, 5)
        self.assertEqual((rec["speaker_name"], rec["worker_label"]), ("マイボイス", "GPU-A"))
        self.assertAlmostEqual(rec["initial_synth_ms"], 3000, delta=5)

    async def test_busy_channel_reports_only_the_wait_for_others(self):
        state = GuildVCState(9)
        state.last_finished_at = time.time()
        rec = await self._play(state, self._clone_item(3.0, 1000))
        self.assertLess(rec["turn_ttfs_ms"], 300)
        self.assertAlmostEqual((rec["t_dequeued"] - rec["t_queued"]) * 1000, 3000, delta=300)
        self.assertGreater(state.last_finished_at, rec["t_play_start"] - 0.001)


class EngineStatusTests(unittest.TestCase):
    def _client(self, **cfg):
        base = dict(voice_clone_engine_url="", voice_clone_engine_secret="s" * 32, db_path="data/bot.db")
        return VoiceCloneClient(SimpleNamespace(**{**base, **cfg}))

    def test_counts_registered_engines_without_url(self):
        c = self._client()
        self.assertEqual(c.running_engine_count(), 0)
        c.sync_lan_engine(node_id="a", url="http://10.0.0.1:50041", secret="x", running=True, label="A")
        c.sync_lan_engine(node_id="b", url="http://10.0.0.2:50041", secret="x", running=False, label="B")
        self.assertEqual(c.running_engine_count(), 1)
        self.assertEqual(len(c.get_pool_status()), 2)
        c.pool._engines["a"].last_heartbeat = time.time() - 3600
        self.assertEqual(c.running_engine_count(), 0)

    def test_manual_url_same_as_registered_worker_is_hidden(self):
        c = self._client(voice_clone_engine_url="http://10.0.0.1:50041")
        self.assertEqual([e["manual"] for e in c.get_pool_status()], [True])
        self.assertFalse(c.is_manual_url_unused())
        c.sync_lan_engine(node_id="a", url="http://10.0.0.1:50041", secret="x", running=True, label="A")
        self.assertEqual([e["node_id"] for e in c.get_pool_status()], ["a"])
        self.assertTrue(c.is_manual_url_unused())
        self.assertNotIn("secret", json.dumps(c.get_pool_status()))

    def test_manual_only_when_pool_disabled(self):
        c = self._client(voice_clone_engine_url="http://10.0.0.1:50041", voice_clone_pool_enabled=False)
        c.sync_lan_engine(node_id="a", url="http://10.0.0.1:50041", secret="x", running=True, label="A")
        self.assertEqual([e["manual"] for e in c.get_pool_status()], [True])
        self.assertFalse(c.is_manual_url_unused())


if __name__ == "__main__":
    unittest.main()
