"""NodePool CPU誤ルーティング対策 (1-A/1-B/1-C) および 設定/辞書変更時の名前再プリキャッシュ回帰テスト"""
import asyncio
import collections
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.cogs.vc_handler import VCHandlerCog
from src.config import TTSNodeConfig
from src.tts.node_pool import TTSNode, TTSNodePool
from src.utils.latency_profiler import NodeLatencyProfile, latency_profiler


class TestLatencyProfilerOutlierGuard(unittest.TestCase):
    def test_gpu_cold_load_spike_does_not_poison_rate_or_base(self):
        # RTX 3090 / COEIROINK (gpu_top prior: base=100, rate=20)
        prof = NodeLatencyProfile(
            node_id="worker_rtx3090_coeiroink",
            engine_name="COEIROINK",
            has_gpu=True,
            gpu_name="NVIDIA GeForce RTX 3090",
            vram_mb=24576,
            machine_name="MASTERSOMEN2022",
        )
        initial_base = prof.base_latency_ms
        # 4文字 5088ms のモデル切替コールドロードを 1 回記録
        prof.record(text_len=4, synth_ms=5088.0)

        # 旧実装では ms_per_char が 1259ms/字付近まで爆発していた
        self.assertLess(prof.ms_per_char, 50.0)
        # 短文外れ値で base_latency_ms も汚染されないこと
        self.assertEqual(prof.base_latency_ms, initial_base)
        # 5文字の予測 ETA は CPU prior (320 + 5*130 = 970ms) を大幅に下回ること
        self.assertLess(prof.estimate(5), 500.0)

    def test_normal_latency_increase_still_adapts(self):
        prof = NodeLatencyProfile(
            node_id="worker_cpu_coeiroink",
            engine_name="COEIROINK",
            has_gpu=False,
            machine_name="MasterUbuntu",
        )
        # 通常の範囲でのやや遅い応答 (10文字 800ms) を連続記録 → 推定値が追従すること
        prof.record(text_len=10, synth_ms=300.0)
        low_rate = prof.ms_per_char
        for _ in range(5):
            prof.record(text_len=10, synth_ms=900.0)
        self.assertGreater(prof.ms_per_char, low_rate + 20.0)

    def test_general_spike_guarded_after_warmup(self):
        prof = NodeLatencyProfile(
            node_id="worker_cpu_vv",
            engine_name="VOICEVOX",
            has_gpu=False,
        )
        prof.record(10, 400.0)
        prof.record(10, 420.0)
        rate_before = prof.ms_per_char
        base_before = prof.base_latency_ms
        # 推定値 (~450ms) の 10 倍の単発スパイク (ガードなしだと +400ms/字 以上膨張するところ、+15ms/字 前後に抑制)
        prof.record(5, 5000.0)
        self.assertLess(prof.ms_per_char - rate_before, 20.0)
        self.assertEqual(prof.base_latency_ms, base_before)


class TestCancelledLeaseLowerBound(unittest.IsolatedAsyncioTestCase):
    async def test_slow_cancelled_lease_updates_lower_bound_without_quarantine(self):
        cfg = TTSNodeConfig(id="worker_cpu_test_coeiroink", url="http://10.0.0.50:50031", priority=2, max_concurrent=2)
        pool = TTSNodePool("coeiroink", [cfg])
        node = pool.nodes[0]
        prof = latency_profiler.get_or_create(node, engine_name="coeiroink")
        prof.has_gpu = False
        prof.base_latency_ms = 200.0
        prof.ms_per_char = 20.0
        prof.sample_count = 3
        old_est = prof.estimate(10)  # 400ms
        node.last_latency_ms = 0.0

        with patch.object(TTSNode, "is_available", new=property(lambda self: True)), \
             patch.object(TTSNode, "supports_model", lambda self, e, m: True):
            lease = await pool.acquire_node(timeout=1.0, text_len=10)
            await lease.__aenter__()
            # 1200ms かかった末に Speculative 負けで CancelledError
            lease.start_time = time.time() - 1.2
            await lease.__aexit__(asyncio.CancelledError, asyncio.CancelledError(), None)

        # 下限観測で推定値が上がり last_latency_ms も 0ms のまま放置されないこと
        self.assertGreater(prof.estimate(10), old_est)
        self.assertGreater(node.last_latency_ms, 1000.0)
        # キャンセルで隔離は絶対にされないこと
        self.assertTrue(node.is_healthy)
        self.assertEqual(node.failed_requests, 0)

    async def test_fast_cancelled_lease_does_not_lower_estimate(self):
        cfg = TTSNodeConfig(id="worker_cpu_fastcancel_coeiroink", url="http://10.0.0.51:50031", priority=2, max_concurrent=2)
        pool = TTSNodePool("coeiroink", [cfg])
        node = pool.nodes[0]
        prof = latency_profiler.get_or_create(node, engine_name="coeiroink")
        prof.has_gpu = False
        prof.base_latency_ms = 300.0
        prof.ms_per_char = 100.0
        prof.sample_count = 3
        old_est = prof.estimate(10)  # 1300ms

        with patch.object(TTSNode, "is_available", new=property(lambda self: True)), \
             patch.object(TTSNode, "supports_model", lambda self, e, m: True):
            lease = await pool.acquire_node(timeout=1.0, text_len=10)
            await lease.__aenter__()
            # 推定値よりはるかに早い 100ms でキャンセル
            lease.start_time = time.time() - 0.1
            await lease.__aexit__(asyncio.CancelledError, asyncio.CancelledError(), None)

        self.assertEqual(prof.estimate(10), old_est)


class TestEarliestFinishIdleGpuGuard(unittest.IsolatedAsyncioTestCase):
    def _build_pool(self):
        gpu_cfg = TTSNodeConfig(id="worker_gpu_guard_coeiroink", url="http://10.0.0.10:50031", priority=1, max_concurrent=1)
        cpu_cfg = TTSNodeConfig(id="worker_cpu_guard_coeiroink", url="http://10.0.0.11:50031", priority=2, max_concurrent=2)
        pool = TTSNodePool("coeiroink", [gpu_cfg, cpu_cfg])
        g, c = pool.nodes
        g.specs["gpu"] = True
        c.specs["gpu"] = False
        return pool, g, c

    async def test_idle_gpu_preferred_even_when_eta_looks_higher_than_cpu(self):
        pool, g, c = self._build_pool()
        # 仮に GPU の推定値が一時的に CPU より高く見えても、空き GPU を優先
        est = {g.id: 1800.0, c.id: 900.0}
        pool.estimate_node_ms = lambda n, L: est[n.id]

        with patch.object(TTSNode, "is_available", new=property(lambda self: True)), \
             patch.object(TTSNode, "supports_model", lambda self, e, m: True):
            peek_node, _ = pool.peek_earliest_finish(text_len=10)
            self.assertIs(peek_node, g)

            lease = await pool.acquire_node(timeout=1.0, text_len=10, prefer_earliest_finish=True)
            self.assertIs(lease.node, g)
            async with lease:
                pass

    async def test_cpu_allowed_when_all_gpus_are_busy_and_slower(self):
        pool, g, c = self._build_pool()
        est = {g.id: 1500.0, c.id: 600.0}
        pool.estimate_node_ms = lambda n, L: est[n.id]

        with patch.object(TTSNode, "is_available", new=property(lambda self: True)), \
             patch.object(TTSNode, "supports_model", lambda self, e, m: True):
            busy_gpu = await pool.acquire_node(timeout=1.0, text_len=10, prefer_earliest_finish=True)
            self.assertIs(busy_gpu.node, g)
            try:
                peek_node, _ = pool.peek_earliest_finish(text_len=10)
                self.assertIs(peek_node, c)

                next_lease = await pool.acquire_node(timeout=1.0, text_len=10, prefer_earliest_finish=True)
                self.assertIs(next_lease.node, c)
                async with next_lease:
                    pass
            finally:
                async with busy_gpu:
                    pass


class TestMemberNamePrecacheOnSettingsAndDictChange(unittest.IsolatedAsyncioTestCase):
    def _make_cog(self, members, guild_id=100):
        member_map = {m.id: m for m in members}
        ch = SimpleNamespace(members=members)
        vc = SimpleNamespace(channel=ch)
        guild = SimpleNamespace(id=guild_id, voice_client=vc, get_member=lambda uid: member_map.get(uid))
        bot = SimpleNamespace(guilds=[guild], get_guild=lambda gid: guild if gid == guild_id else None)

        cog = VCHandlerCog.__new__(VCHandlerCog)
        cog.bot = bot
        cog._author_name_clean_cache = collections.OrderedDict()
        cog._member_name_precache_tasks = {}
        cog._name_cache_semaphore = asyncio.Semaphore(1)
        cog.tts_manager = SimpleNamespace(
            resource_manager=SimpleNamespace(prewarm_for_users=AsyncMock()),
            _is_local_provider=lambda p: p in ("voicevox", "sharevox", "coeiroink"),
            resolve_cache_text=lambda t, p, local_tts_kanji_reading=True: t,
            get_audio_path=AsyncMock(),
        )
        return cog, guild

    async def test_debounces_repeated_updates_and_invalidates_clean_cache(self):
        m_in = SimpleNamespace(id=1, bot=False, display_name="【ど】syuurann【洋弓銃】")
        m_out = SimpleNamespace(id=2, bot=False, display_name="不参加ユーザー")
        cog, guild = self._make_cog([m_in])
        cog._author_name_clean_cache[(guild.id, m_in.id, m_in.display_name, True, 0, 0)] = (time.monotonic(), "syuurann", [])
        cog._author_name_clean_cache[(guild.id, m_out.id, m_out.display_name, True, 0, 0)] = (time.monotonic(), "不参加", [])
        cog._cache_member_name_prefix = AsyncMock()

        # 連続 3 回呼び出してもデバウンスされ最後の 1 回だけ実行
        self.assertEqual(cog.schedule_member_name_precache(m_in.id, guild_id=guild.id, delay=0.05, warmup_model=True), 1)
        self.assertEqual(cog.schedule_member_name_precache(m_in.id, guild_id=guild.id, delay=0.05, warmup_model=True), 1)
        self.assertEqual(cog.schedule_member_name_precache(m_in.id, guild_id=guild.id, delay=0.05, warmup_model=True), 1)
        # VC 不参加メンバーにはスケジュールされない
        self.assertEqual(cog.schedule_member_name_precache(m_out.id, guild_id=guild.id, delay=0.05, warmup_model=True), 0)

        # 短期クリーンキャッシュは即座に無効化されていること
        self.assertEqual(len(cog._author_name_clean_cache), 0)

        await asyncio.sleep(0.15)
        cog._cache_member_name_prefix.assert_awaited_once_with(guild, m_in)
        cog.tts_manager.resource_manager.prewarm_for_users.assert_awaited_once_with(guild.id, [m_in.id])

    async def test_guild_dict_change_only_precaches_matching_members(self):
        m_match = SimpleNamespace(id=1, bot=False, display_name="【ど】syuurann【洋弓銃】")
        m_other = SimpleNamespace(id=2, bot=False, display_name="たろう")
        cog, guild = self._make_cog([m_match, m_other])
        cog._cache_member_name_prefix = AsyncMock()

        count = cog.schedule_guild_vc_name_precache(guild.id, changed_words=["SYUURANN"], delay=0.02)
        self.assertEqual(count, 1)
        await asyncio.sleep(0.1)
        cog._cache_member_name_prefix.assert_awaited_once_with(guild, m_match)
        cog.tts_manager.resource_manager.prewarm_for_users.assert_not_awaited()

    async def test_cache_member_name_prefix_uses_local_only_and_longer_timeout(self):
        m = SimpleNamespace(id=1, bot=False, display_name="テスト太郎")
        cog, guild = self._make_cog([m])
        cog.config = SimpleNamespace(
            voices={"ci_5": SimpleNamespace(provider="coeiroink")},
            default_pitch="0%",
            default_speed=1.0,
        )
        cog.db = SimpleNamespace(
            get_or_create_guild_user_settings=AsyncMock(return_value={
                "speaker_id": "ci_5", "pitch": "0%", "speed": 1.0, "strip_name_brackets": True
            }),
            get_dictionary_words=AsyncMock(return_value=[]),
            get_ng_words=AsyncMock(return_value=[]),
            get_guild_settings=AsyncMock(return_value={"local_tts_kanji_reading": 1}),
        )
        cog._get_user_dict_words_safe = AsyncMock(return_value=[])
        cog.text_cleaner = SimpleNamespace(clean=lambda **kw: kw["raw_text"])
        cog.cache_manager = SimpleNamespace(get=AsyncMock(return_value=None))

        recorded_timeouts = []
        real_wait_for = asyncio.wait_for

        async def spy_wait_for(coro, timeout=None):
            recorded_timeouts.append(timeout)
            return await real_wait_for(coro, timeout=timeout)

        with patch("src.cogs.vc_handler.asyncio.wait_for", side_effect=spy_wait_for):
            await cog._cache_member_name_prefix(guild, m)

        self.assertTrue(recorded_timeouts and recorded_timeouts[0] > 5.0)
        cog.tts_manager.get_audio_path.assert_awaited_once()
        _, kwargs = cog.tts_manager.get_audio_path.call_args
        self.assertTrue(kwargs.get("local_only"))


if __name__ == "__main__":
    unittest.main()
