"""ボイスクローンの振り分け (混雑・遅延・停止への対応と、声の事前読み込み) のテスト。"""

import asyncio
import base64
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.tts import voice_clone_client as vcc
from src.tts.voice_clone_client import VoiceCloneClient, VoiceCloneEnginePool

REF = base64.b64encode(b"reference").decode()
KEY = vcc._ref_key(REF)


def _pool(*specs):
    pool = VoiceCloneEnginePool()
    out = []
    for nid, mode, ms in specs:
        e = pool.sync_lan_engine(nid, f"http://{nid}:50041", "s", running=True, compute_mode=mode)
        if ms:
            e.record_success(ms)
        e.mark_warm_ref(KEY)
        out.append(e)
    return pool, out


class _Session:
    """URL ごとに (待ち時間, 状態コード) を返すセッション。"""

    closed = False

    def __init__(self, plan):
        self.plan = plan
        self.posts = []

    def post(self, url, json=None, **kw):
        host = url.split("//")[1].split(":")[0]
        self.posts.append((host, json["raw_text"], kw["timeout"]))
        delay, status = self.plan[host]

        class _Ctx:
            async def __aenter__(self_ctx):
                if delay == "refuse":
                    raise OSError("connection refused")
                await asyncio.sleep(delay)
                return SimpleNamespace(
                    status=status, headers={"X-VoiceClone-Watermarked": "wm"},
                    read=AsyncMock(return_value=host.encode()), text=AsyncMock(return_value="err"),
                )

            async def __aexit__(self_ctx, *a):
                return False

        return _Ctx()

    def get(self, url, **kw):
        resp = SimpleNamespace(json=AsyncMock(return_value={"engine_model": "irodori"}))
        return MagicMock(__aenter__=AsyncMock(return_value=resp), __aexit__=AsyncMock(return_value=False))


def _client(pool, plan):
    session = _Session(plan)
    client = VoiceCloneClient(SimpleNamespace(voice_clone_timeout_seconds=60.0), session=session)
    client.pool = pool
    return client, session


async def _payload(_eng):
    return {"text": "x", "raw_text": "本文", "reference_wav_b64": REF}


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    def _order(self, pool, **kw):
        return [e.node_id for e in pool.pick_candidates(norm_text_len=10, **kw)]

    def test_picks_the_engine_that_finishes_first(self):
        pool, (fast, slow) = _pool(("fast", "gpu", 40), ("slow", "gpu", 400))
        self.assertEqual(self._order(pool), ["fast", "slow"])
        fast.pending = 5  # 6 番目でも 240ms で終わるので、速い台に並ぶほうが早い
        self.assertEqual(self._order(pool), ["fast", "slow"])
        fast.pending = 12
        self.assertEqual(self._order(pool), ["slow", "fast"])
        # 定期連絡が来ても、この Master が数えている件数は消えない
        pool.sync_lan_engine("fast", fast.url, "s", running=True)
        self.assertEqual(self._order(pool), ["slow", "fast"])

    def test_slow_engine_is_tried_again_later(self):
        pool, (a, b) = _pool(("a", "gpu", 40), ("b", "gpu", 400))
        for _ in range(8):
            a.record_latency(3000)
        self.assertEqual(self._order(pool), ["b", "a"])
        a.last_sample_at -= vcc._REMEASURE_AFTER_SEC + 1
        self.assertEqual(self._order(pool), ["a", "b"])

    def test_stale_worker_is_excluded(self):
        pool, (a, b) = _pool(("a", "gpu", 40), ("b", "gpu", 400))
        a.last_heartbeat = time.time() - vcc._HEARTBEAT_STALE_SEC - 1
        self.assertEqual(self._order(pool), ["b"])
        manual = pool.sync_lan_engine("manual_default", "http://m:50041", "s", running=True)
        manual.last_heartbeat = 1.0
        self.assertIn("manual_default", self._order(pool))

    async def test_hedges_when_slow_and_uses_first_result(self):
        pool, (a, b) = _pool(("a", "gpu", 40), ("b", "gpu", 400))
        client, session = _client(pool, {"a": (30, 200), "b": (0.01, 200)})
        with patch.object(vcc, "_HEDGE_MIN_SEC", 0.05):
            wav, eng, wm = await client._synthesize_on_best(pool.pick_candidates(norm_text_len=5), _payload)
        self.assertEqual((wav, eng.node_id, wm), (b"b", "b", "wm"))
        self.assertEqual([p[0] for p in session.posts], ["a", "b"])
        self.assertEqual((a.pending, b.pending, a.fail_count), (0, 0, 0))
        self.assertGreater(a.ewma_ms, 40)
        self.assertEqual(a.best_ms, 40)

    async def test_no_hedge_when_fast_and_never_to_modal(self):
        pool, (a,) = _pool(("a", "gpu", 40))
        modal = vcc.VoiceCloneEngine("m", "http://m:1", "s", kind="modal")
        client, session = _client(pool, {"a": (0.1, 200), "m": (0, 200)})
        with patch.object(vcc, "_HEDGE_MIN_SEC", 0.01):
            _, eng, _ = await client._synthesize_on_best([a, modal], _payload)
        self.assertEqual((eng.node_id, len(session.posts)), ("a", 1))

    async def test_failure_moves_on_immediately(self):
        pool, (a, b, c) = _pool(("a", "gpu", 40), ("b", "gpu", 100), ("c", "gpu", 400))
        client, session = _client(pool, {"a": ("refuse", 0), "b": (0, 429), "c": (0, 200)})
        t0 = time.monotonic()
        _, eng, _ = await client._synthesize_on_best(pool.pick_candidates(norm_text_len=5), _payload)
        self.assertLess(time.monotonic() - t0, 0.8)
        self.assertEqual(eng.node_id, "c")
        self.assertEqual((a.fail_count, b.fail_count), (1, 0))  # 429 は故障扱いにしない
        self.assertFalse(a.has_warm_ref(KEY))
        self.assertEqual(session.posts[0][2].connect, vcc._LAN_CONNECT_TIMEOUT_SEC)
        client2, _ = _client(pool, {"b": (0, 500), "c": (0, 500)})
        with self.assertRaisesRegex(RuntimeError, "All voice clone engines failed"):
            await client2._synthesize_on_best([b, c], _payload)

    async def test_cancel_releases_pending(self):
        pool, (a, b) = _pool(("a", "gpu", 40), ("b", "gpu", 400))
        client, _ = _client(pool, {"a": (30, 200), "b": (30, 200)})
        with patch.object(vcc, "_HEDGE_MIN_SEC", 0.02):
            task = asyncio.create_task(client._synthesize_on_best([a, b], _payload))
            await asyncio.sleep(0.3)
            self.assertEqual((a.pending, b.pending), (1, 1))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual((a.pending, b.pending), (0, 0))
        self.assertEqual((a.best_ms, b.best_ms), (40, 400))

    async def test_concurrent_requests_spread(self):
        pool, _ = _pool(("a", "gpu", 100), ("b", "gpu", 110))
        client, session = _client(pool, {"a": (0.05, 200), "b": (0.05, 200)})

        async def _one():
            await client._synthesize_on_best(pool.pick_candidates(norm_text_len=5), _payload)

        tasks = []
        for _ in range(4):
            tasks.append(asyncio.create_task(_one()))
            await asyncio.sleep(0.005)
        await asyncio.gather(*tasks)
        hosts = [p[0] for p in session.posts]
        self.assertEqual((hosts.count("a"), hosts.count("b")), (2, 2))

    async def test_preload_once_per_engine_and_ignores_cold_time(self):
        pool, (a, b) = _pool(("a", "gpu", 40), ("cpu", "cpu", 0))
        b._warm_refs.clear()
        client, session = _client(pool, {"a": (0, 200), "cpu": (0.02, 200)})
        for _ in range(2):
            client._schedule_prewarm(REF, pool_enabled=True, allow_cpu=True)
        while client._prewarming:
            await asyncio.sleep(0.01)
        client._schedule_prewarm(REF, pool_enabled=True, allow_cpu=True)
        await asyncio.sleep(0.02)
        self.assertEqual([p[0] for p in session.posts], ["cpu"] * len(vcc._PREWARM_TEXTS))
        self.assertTrue(b.has_warm_ref(KEY))
        self.assertLess(b.ewma_ms, 1000)  # 仮の初期値 4000 ではなく実測になる
        # 停止を検知したら、読み込み済みの記録を消す
        pool.sync_lan_engine("cpu", b.url, "s", running=False, compute_mode="cpu")
        self.assertFalse(b.has_warm_ref(KEY))


class PreloadOnJoinTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_authorised_clone_speakers_are_preloaded(self):
        from src.cogs.vc_handler import VCHandlerCog

        speakers = {1: "clone:1", 2: "nanami", 3: "clone:1", 4: "clone:9"}
        cog = VCHandlerCog.__new__(VCHandlerCog)
        client = SimpleNamespace(is_available=lambda: True, prewarm_reference=AsyncMock())
        cog.tts_manager = SimpleNamespace(voice_clone_client=client)
        cog.config = SimpleNamespace(voices={}, default_pitch=0, default_speed=1, data_dir="d")
        cog.db = SimpleNamespace(
            get_or_create_guild_user_settings=AsyncMock(side_effect=lambda **k: {"speaker_id": speakers[k["user_id"]]})
        )

        async def _auth(_db, spk, uid, guild_id=None):
            return None if spk == "clone:9" else SimpleNamespace(owner_id=1)

        with patch("src.cogs.vc_handler.authorize_clone_use", _auth):
            await cog._prewarm_voice_clones(5, [1, 2, 3, 4])
        client.prewarm_reference.assert_awaited_once_with(cog.db, "d", 1)


if __name__ == "__main__":
    unittest.main()
