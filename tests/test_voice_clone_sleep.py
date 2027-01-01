"""ボイスクローンのエンジンの自動停止と、使うときの起動のテスト"""
import asyncio
import base64
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from src.tts import voice_clone_client as vcc
from src.tts.voice_clone_client import VoiceCloneClient, VoiceCloneEnginePool
from tests.test_engine_stack_and_voice_routing import agent_mod, make_agent

REF = base64.b64encode(b"reference").decode()


def sync(pool, nid, mode="gpu", url=None, **state):
    return pool.sync_lan_engine(nid, url or f"http://{nid}:50041", "s", **{"running": False, "sleeping": True, **state}, compute_mode=mode)


class TestWakeSelection(unittest.TestCase):
    def setUp(self):
        self.pool = VoiceCloneEnginePool()

    def _ids(self, **kw):
        return sorted(e.node_id for e in self.pool.engines_to_wake(**{"allow_cpu": True, **kw}))

    def test_gpu_first_and_cpu_only_without_gpu(self):
        sync(self.pool, "cpu1", "cpu")
        self.assertEqual(self._ids(), ["cpu1"])
        self.assertEqual(self._ids(allow_cpu=False), [])
        g1, g2 = sync(self.pool, "gpu1"), sync(self.pool, "gpu2")
        self.assertEqual(self._ids(), ["gpu1", "gpu2"])
        # 片方が動いていれば、CPU は起動しない
        sync(self.pool, "gpu1", running=True)
        self.assertEqual(self._ids(), ["gpu2"])
        # GPU を起動できなかったときは CPU を使う
        sync(self.pool, "gpu1")
        g1.wake_retry_at = g2.wake_retry_at = time.monotonic() + 60
        self.assertEqual(self._ids(), ["cpu1"])

    def test_stopped_or_lost_engines_are_not_woken(self):
        sync(self.pool, "gpu1", sleeping=False)  # 管理者が「停止」で外したもの
        e = sync(self.pool, "gpu2")
        e.last_heartbeat = time.time() - 600
        self.assertEqual(self._ids(), [])

    def test_loading_engine_is_not_used_until_ready(self):
        e = sync(self.pool, "gpu1", running=True, healthy=False)
        self.assertEqual(self.pool.pick_candidates(5), [])
        self.assertTrue(e.to_status_dict()["starting"])
        self.assertEqual(self._ids(), ["gpu1"])
        # Master が準備完了を確認した直後に、古い定期連絡が届いても戻さない
        e.healthy, e.ready_at = True, time.monotonic()
        sync(self.pool, "gpu1", running=True, healthy=False)
        self.assertEqual(len(self.pool.pick_candidates(5)), 1)

    def test_agent_without_new_fields_behaves_as_before(self):
        self.pool.sync_lan_engine("old", "http://old:50041", "s", running=True)
        self.assertEqual(len(self.pool.pick_candidates(5)), 1)

    def test_single_engine_mode(self):
        self.pool.sync_lan_engine(vcc._MANUAL_NODE_ID, "http://gpu1:50041", "s", running=True)
        self.assertEqual(len(self.pool.pick_candidates(5, pool_enabled=False)), 1)
        sync(self.pool, "gpu1")
        sync(self.pool, "gpu2")
        self.assertEqual(self.pool.pick_candidates(5, pool_enabled=False), [])
        self.assertEqual(self._ids(manual_url="http://gpu1:50041"), ["gpu1"])
        sync(self.pool, "gpu1", running=True)
        self.assertEqual(len(self.pool.pick_candidates(5, pool_enabled=False)), 1)


class TestWakeAndPrewarm(unittest.IsolatedAsyncioTestCase):
    """本物の HTTP で、Agent への起動依頼から声の読み込みまでを通す"""

    async def asyncSetUp(self):
        self.starts, self.synths = 0, []
        self.start_reply = {"success": True}
        self.health = {"engine_model": "irodori", "warmed_up": False}
        agent, engine = web.Application(), web.Application()

        async def start(_r):
            self.starts += 1
            return web.json_response(self.start_reply)

        async def health(_r):
            return web.json_response(self.health)

        async def synth(r):
            self.synths.append((await r.json())["raw_text"])
            return web.Response(body=b"wav")

        agent.router.add_post("/voice_clone/start", start)
        engine.router.add_get("/health", health)
        engine.router.add_post("/v1/synthesize", synth)
        self.agent, self.engine = TestServer(agent), TestServer(engine)
        await self.agent.start_server()
        await self.engine.start_server()
        self.patches = [patch.object(vcc, "_AGENT_PORT", self.agent.port), patch.object(vcc, "_WAKE_POLL_SEC", 0.02)]
        for p in self.patches:
            p.start()
        self.client = VoiceCloneClient(SimpleNamespace(voice_clone_timeout_seconds=10.0))
        self.url = f"http://127.0.0.1:{self.engine.port}"
        self.eng = sync(self.client.pool, "gpu1", url=self.url)

    async def asyncTearDown(self):
        await self.client.close()
        for p in self.patches:
            p.stop()
        await self.agent.close()
        await self.engine.close()

    async def _settle(self):
        for _ in range(200):
            if not self.client._prewarming and not self.client._waking:
                return
            await asyncio.sleep(0.02)
        self.fail("起動処理が終わらない")

    async def test_sleeping_engine_is_started_once_and_voices_are_loaded_when_ready(self):
        other = base64.b64encode(b"other").decode()
        for ref in (REF, REF, other):
            self.client._schedule_prewarm(ref, pool_enabled=True, allow_cpu=True)
        await asyncio.sleep(0.1)
        self.assertEqual((self.starts, self.synths), (1, []))
        self.assertTrue(self.client.is_starting())
        self.assertEqual(self.client.engine_summary(), (True, "起動中 1 台"))
        self.health["warmed_up"] = True
        await self._settle()
        self.assertEqual(len(self.synths), 4)  # 2 人分 × 2 文
        self.assertEqual(self.client.engine_summary(), (True, "稼働中 1 台"))
        self.assertTrue(self.eng.has_warm_ref(vcc._ref_key(REF)))

    async def test_failed_start_is_not_repeated_at_once(self):
        for reply, load_error in (({"success": False, "error": "x"}, None), ({"success": True}, "OutOfMemoryError")):
            self.start_reply, self.health["load_error"], self.starts = reply, load_error, 0
            self.eng.wake_retry_at = 0.0
            self.client._schedule_prewarm(REF, pool_enabled=True, allow_cpu=True)
            await self._settle()
            self.client._schedule_prewarm(REF, pool_enabled=True, allow_cpu=True)
            self.assertEqual((self.starts, self.client.is_starting(), self.synths), (1, False, []))

    async def test_engine_stopped_before_heartbeat_is_noticed(self):
        sync(self.client.pool, "gpu1", url="http://127.0.0.1:9", running=True)  # 止まっているのに、稼働中と記録されている
        self.client._engine_models["http://127.0.0.1:9"] = (time.monotonic(), "irodori")

        async def wake(eng):
            eng.url, eng.running, eng.sleeping = self.url, True, False
            self.client._waking.pop(eng.node_id, None)
            return True

        with patch.object(self.client, "_wake_engine", side_effect=wake) as woke:
            self.client._schedule_prewarm(REF, pool_enabled=True, allow_cpu=True)
            await self._settle()
        woke.assert_called_once()
        self.assertEqual(len(self.synths), 2)

    async def test_speech_uses_default_voice_while_starting(self):
        profile = {"epoch": 1, "status": "active", "wrapped_dek": "x", "reference_rel_path": "r"}
        db = SimpleNamespace(get_voice_clone_profile=AsyncMock(return_value=profile),
                             is_voice_clone_active_for_epoch=AsyncMock(return_value=(True, 1)))
        with patch.object(vcc, "VoiceCloneCrypto"), patch.object(vcc, "load_encrypted_audio_blob", return_value=b"reference"), \
                patch.object(vcc, "validate_wav_bytes", return_value=(True, "")):
            with self.assertRaises(vcc.VoiceCloneStartingError):
                await self.client.synthesize_for_user(db, "/d", 1, "てすと")
            self.health["warmed_up"] = True
            await self._settle()
            wav, _ = await self.client.synthesize_for_user(db, "/d", 1, "てすと")
        self.assertEqual(wav, b"wav")
        self.assertEqual(self.starts, 1)

    async def test_tension_setting_stays_visible_while_sleeping(self):
        self.assertFalse(await self.client.has_irodori_engine())
        self.eng.image_tag = "madpiero/ttsbot-voice-clone:irodori-cu128-v1.1.0"
        self.assertTrue(await self.client.has_irodori_engine())


class TestAgentAutoSleep(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.a = make_agent()
        self.a._vc_deploy_lock = asyncio.Lock()
        self.a._vc_deploy_state = {}
        self.a._vc_last_used, self.a._vc_seen_start, self.a._vc_seen_at, self.a._vc_ready_start = time.time() - 2000, "t1", 0.0, ""
        self.info = {"exists": True, "running": True, "started_at": "t1", "image": "img:irodori"}
        self.cmds = []

        def docker(*args):
            self.cmds.append(args[0])
            self.info["running"] = args[0] == "start"
            return 0, ""

        self.health = {"active": 0, "waiting": 0, "warmed_up": True}
        self.a._voice_clone_health = AsyncMock(side_effect=lambda: self.health)
        self.patches = [patch.object(agent_mod, "inspect_voice_clone_container", side_effect=lambda: dict(self.info)),
                        patch.object(agent_mod, "run_docker_cmd", side_effect=docker)]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()

    async def test_sleeps_after_vacancy_and_reports_it(self):
        await self.a._auto_sleep_voice_clone(900)
        self.assertEqual(self.cmds, ["stop"])
        hb = await self.a._voice_clone_heartbeat()
        self.assertEqual((hb["running"], hb["sleeping"], hb["healthy"], hb["image_tag"]), (False, True, False, "img:irodori"))

    async def test_does_not_sleep_when_recent_busy_new_or_deploying(self):
        for change in ("recent", "busy", "new", "deploying"):
            with self.subTest(change):
                self.a._vc_last_used, self.a._vc_seen_start = time.time() - 2000, "t1"
                self.health["active"] = 1 if change == "busy" else 0
                if change == "recent":
                    self.a._vc_last_used = time.time() - 100
                if change == "new":
                    self.a._vc_seen_start = "t0"
                if change == "deploying":
                    async with self.a._vc_deploy_lock:
                        await self.a._auto_sleep_voice_clone(900)
                else:
                    await self.a._auto_sleep_voice_clone(900)
                self.assertEqual(self.cmds, [])

    async def test_wake(self):
        self.info["running"] = False
        self.assertEqual(await self.a.wake_voice_clone_engine(), {"success": True})
        self.assertTrue((await self.a.wake_voice_clone_engine())["already_running"])
        self.assertEqual(self.cmds, ["start"])
        await self.a._auto_sleep_voice_clone(900)
        self.assertEqual(self.cmds, ["start"])
        self.info.update(exists=False, running=False)
        self.assertFalse((await self.a.wake_voice_clone_engine())["success"])
        self.assertFalse((await self.a._voice_clone_heartbeat())["sleeping"])

    async def test_ready_only_after_warmup(self):
        self.info["started_at"] = "t2"
        self.health["warmed_up"] = False
        self.assertFalse((await self.a._voice_clone_heartbeat())["healthy"])
        self.health["warmed_up"] = True
        self.assertTrue((await self.a._voice_clone_heartbeat())["healthy"])
        # 確認済みなら、合成中で応答が遅れても使えるままにする
        self.health = None
        self.assertTrue((await self.a._voice_clone_heartbeat())["healthy"])
        # 準備状況を返さないエンジン (Chatterbox) と、確認できないまま時間がたったエンジン
        self.info["started_at"], self.health = "t3", {"status": "ok"}
        self.assertTrue((await self.a._voice_clone_heartbeat())["healthy"])
        self.info["started_at"], self.health = "t4", None
        self.assertFalse((await self.a._voice_clone_heartbeat())["healthy"])
        self.a._vc_seen_at -= 700
        self.assertTrue((await self.a._voice_clone_heartbeat())["healthy"])


if __name__ == "__main__":
    unittest.main()
