import asyncio
import base64
import importlib.util
import io
import os
import shutil
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.cache_manager import CacheManager
from src.cogs.commands import CommandsCog
from src.cogs.vc_handler import GuildVCState, QueueItem, VCHandlerCog
from src.config import AppConfig, VoiceConfig
from src.database import Database
from src.tts.manager import TTSManager
from src.tts.voice_clone_client import VoiceCloneClient, normalize_for_chatterbox_ja
from src.utils.voice_clone_crypto import CLONE_PROVIDER, VoiceCloneCrypto
from src.utils.voice_clone_storage import save_encrypted_audio_blob


def _make_wav(amp: int = 1200, frames: int = 4800) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        samples = [amp if (i % 40) < 20 else -amp for i in range(frames)]
        wf.writeframes(struct.pack("<" + "h" * len(samples), *samples))
    return buf.getvalue()


def _load_engine_module():
    path = Path("worker/voice_clone_engine/server.py").resolve()
    spec = importlib.util.spec_from_file_location("vc_engine_server_test", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class _FakeEngineBackend:
    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.calls = 0

    def status(self):
        return {"device": "cpu", "model_loaded": True, "watermarker_loaded": True, "load_error": None}

    def synthesize(self, text, ref_wav_bytes, language_id="ja", exaggeration=0.5, cfg_weight=0.5):
        import time
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        return _make_wav(), "audioseal-v1"


class TestVoiceClonePhaseB(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="vc_phase_b_")
        self.data_dir = os.path.join(self.tmpdir, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "bot.db")
        self.db = Database(self.db_path)
        await self.db.init_db()
        self.cache = CacheManager(
            cache_dir=os.path.join(self.tmpdir, "cache"),
            voicevox_cache_dir=os.path.join(self.tmpdir, "cache_vv"),
            clone_cache_dir=os.path.join(self.tmpdir, "cache_clone"),
        )
        self.cache.set_database(self.db)
        self.kek = "ef" * 32
        self.crypto = VoiceCloneCrypto(self.kek)
        self.config = AppConfig(
            db_path=self.db_path,
            cache_dir=os.path.join(self.tmpdir, "cache"),
            voicevox_cache_dir=os.path.join(self.tmpdir, "cache_vv"),
            default_speaker="nanami",
            voice_clone_engine_secret="test-engine-secret",
            voice_clone_timeout_seconds=10.0,
            voices={
                "nanami": VoiceConfig(
                    id="nanami",
                    name="Nanami",
                    gender="female",
                    description="default",
                    provider="azure",
                    azure_voice="ja-JP-NanamiNeural",
                )
            },
        )

    async def asyncTearDown(self):
        await self.db.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _activate_user(self, uid: int) -> int:
        dek = self.crypto.generate_user_dek()
        wrapped = self.crypto.wrap_dek(dek, uid)
        await self.db.upsert_voice_clone_consent(uid, "2026-12-v1", wrapped, auto_collect_enabled=True)
        rel = save_encrypted_audio_blob(self.crypto, self.data_dir, uid, dek, "reference_audio", "ref.wav.enc", _make_wav())
        prof = await self.db.update_voice_clone_profile_state(
            uid, status="active", reference_rel_path=rel, reference_sha256="abc"
        )
        return int(prof["epoch"])

    def test_normalize_for_chatterbox_ja_no_pykakasi_no_particle_space(self):
        with patch.dict(sys.modules, {"pykakasi": None}):
            out = normalize_for_chatterbox_ja("新しい企画について話し合うマジ助かるw")
            self.assertNotIn("はなしあう ", out)
            self.assertIn("はなしあう", out)
            self.assertNotRegex(out, r"[\u4E00-\u9FFF]")
            self.assertFalse(out.endswith("w"))
            self.assertNotIn("  ", out)

            for sample in ("何してるの", "という機能紹介でした", "成長しろよ", "そういう時代なん？"):
                norm_s = normalize_for_chatterbox_ja(sample)
                self.assertNotRegex(norm_s, r"[\u4E00-\u9FFF]", msg=f"Kanji remained for {sample!r}: {norm_s!r}")
                if "？" in sample:
                    self.assertIn("?", norm_s)

            out_en = normalize_for_chatterbox_ja("DiscordのURLとGitHubのPR見ておいて")
            self.assertIn("Discord", out_en)
            self.assertIn("GitHub", out_en)
            self.assertIn("みて", out_en)
            self.assertNotRegex(out_en, r"[\u4E00-\u9FFF]")

    def test_strip_trailing_laugh_w_linear_time_and_edges(self):
        import time
        from src.tts.voice_clone_client import _strip_trailing_laugh_w

        self.assertEqual(_strip_trailing_laugh_w("show"), "show")
        self.assertEqual(_strip_trailing_laugh_w("マジ助かるw"), "マジ助かる")
        self.assertEqual(_strip_trailing_laugh_w("草。w"), "草")
        self.assertEqual(_strip_trailing_laugh_w("www"), "")
        self.assertEqual(_strip_trailing_laugh_w("おい   ww"), "おい")
        self.assertEqual(_strip_trailing_laugh_w("やった！ｗ"), "やった")
        t0 = time.monotonic()
        res = _strip_trailing_laugh_w("\t" * 20000 + "w" * 20000)
        elapsed = time.monotonic() - t0
        self.assertEqual(res, "")
        self.assertLess(elapsed, 0.1)

    async def test_engine_http_auth_health_watermark_and_429(self):
        mod = _load_engine_module()
        backend = _FakeEngineBackend(delay=0.15)
        app = mod.create_app(backend=backend, secret="sec-123", max_queue_depth=0)
        async with TestClient(TestServer(app)) as client:
            h = await client.get("/health")
            self.assertEqual(h.status, 200)
            h_data = await h.json()
            self.assertEqual(h_data["status"], "ok")
            self.assertTrue(h_data["auth_configured"])

            ref_b64 = base64.b64encode(_make_wav()).decode("ascii")
            body = {"text": "こんにちは", "reference_wav_b64": ref_b64}

            # 未認証 401
            r_unauth = await client.post("/v1/synthesize", json=body)
            self.assertEqual(r_unauth.status, 401)

            # 同時 2 リクエストで max_queue_depth=0 超過 -> 片方 429、もう片方 200 + 透かしヘッダ
            headers = {"Authorization": "Bearer sec-123"}
            r1, r2 = await asyncio.gather(
                client.post("/v1/synthesize", json=body, headers=headers),
                client.post("/v1/synthesize", json=body, headers=headers),
            )
            statuses = sorted([r1.status, r2.status])
            self.assertEqual(statuses, [200, 429])
            ok_resp = r1 if r1.status == 200 else r2
            self.assertEqual(ok_resp.headers.get("X-VoiceClone-Watermarked"), "audioseal-v1")
            self.assertEqual(ok_resp.headers.get("X-Synthetic-Voice"), "true")

        # secret 未設定は 503 フェイルクローズ (WORKER_SHARED_SECRET があってもフォールバックしない)
        with patch.dict(os.environ, {"WORKER_SHARED_SECRET": "cluster-only", "VOICE_CLONE_ENGINE_SECRET": ""}):
            app_closed = mod.create_app(backend=_FakeEngineBackend())
            async with TestClient(TestServer(app_closed)) as client:
                r = await client.post("/v1/synthesize", json={"text": "a", "reference_wav_b64": base64.b64encode(_make_wav()).decode()})
                self.assertEqual(r.status, 503)

        # M12: Dockerfile に括弧付き uninstall と ChatterboxMultilingualTTS スモークテスト
        df = Path("worker/voice_clone_engine/Dockerfile").read_text(encoding="utf-8")
        self.assertIn("(python3 -m pip uninstall -y pykakasi spacy-pkuseg || true)", df)
        self.assertIn("ChatterboxMultilingualTTS", df)

    async def test_client_and_tts_manager_end_to_end_and_revoke_race(self):
        uid = 20001
        await self._activate_user(uid)
        mod = _load_engine_module()
        engine_app = mod.create_app(backend=_FakeEngineBackend(), secret="test-engine-secret")
        async with TestServer(engine_app) as server:
            self.config.voice_clone_engine_url = str(server.make_url("")).rstrip("/")
            with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek}):
                tts = TTSManager(config=self.config, cache_manager=self.cache, database=self.db)
                try:
                    out_path = await tts.get_audio_path(
                        user_id=uid,
                        speaker_id=f"clone:{uid}",
                        pitch="0%",
                        speed=1.0,
                        text="こんにちは",
                    )
                    self.assertTrue(out_path.exists())
                    self.assertIn(str(Path(self.tmpdir, "cache_clone").resolve()), str(out_path.resolve()))
                    self.assertEqual(tts.last_synthesis_meta["provider"], CLONE_PROVIDER)
                    self.assertFalse(tts.last_synthesis_meta["is_fallback"])
                finally:
                    await tts.close()

    async def test_async_clone_dispatch_queue_tail_and_clear_cancel(self):
        uid = 20002
        await self._activate_user(uid)

        cog = object.__new__(VCHandlerCog)
        cog.config = self.config
        cog.db = self.db
        cog.cache_manager = self.cache
        cog.bot_index = 1
        cog.bot_pool = None
        cog.guild_states = {1: GuildVCState(1)}
        cog._playback_loop = AsyncMock()
        fake_guild = SimpleNamespace(id=1, name="g1")

        # 1. 通常成功時は pre_synthesized_audio_path 付きで末尾投入
        wav_path = Path(self.tmpdir) / "clone_out.wav"
        wav_path.write_bytes(_make_wav())
        cog.tts_manager = SimpleNamespace(
            get_audio_path=AsyncMock(return_value=wav_path),
            last_synthesis_meta={"provider": CLONE_PROVIDER, "is_fallback": False},
        )
        item = QueueItem(text="hi", user_id=uid, user_name="u", speaker_id=f"clone:{uid}", pitch="0%", speed=1.0)
        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek}):
            await cog._dispatch_voice_clone_item(fake_guild, cog.guild_states[1], item)
            await asyncio.sleep(0.05)
        items = cog.guild_states[1].queue.get_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].pre_synthesized_audio_path, str(wav_path))

        # 2. 合成中に state.clear() が呼ばれた場合はキャンセル/破棄されてキューに残らない
        st2 = GuildVCState(2)
        async def _slow(*_a, **_kw):
            await asyncio.sleep(5)
            return wav_path
        cog.tts_manager = SimpleNamespace(get_audio_path=_slow, last_synthesis_meta={})
        item2 = QueueItem(text="slow", user_id=uid, user_name="u", speaker_id=f"clone:{uid}", pitch="0%", speed=1.0)
        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek}):
            await cog._dispatch_voice_clone_item(SimpleNamespace(id=2, name="g2"), st2, item2)
            self.assertEqual(len(st2.pending_clone_tasks), 1)
            st2.clear()
            await asyncio.sleep(0.05)
        self.assertEqual(len(st2.queue.get_items()), 0)

    async def test_myvoice_slash_commands(self):
        uid = 20003
        cog = CommandsCog(
            bot=SimpleNamespace(guilds=[]),
            config=self.config,
            database=self.db,
            cache_manager=self.cache,
            vc_handler=SimpleNamespace(),
            bot_pool=None,
        )

        def _make_inter():
            sent = []
            resp = SimpleNamespace(send_message=AsyncMock(side_effect=lambda c, **kw: sent.append(c)))
            inter = SimpleNamespace(
                user=SimpleNamespace(id=uid, display_name="User"),
                guild=None,
                guild_id=100,
                response=resp,
                followup=SimpleNamespace(send=AsyncMock()),
            )
            return inter, sent

        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek}):
            i1, s1 = _make_inter()
            await cog.myvoice_consent.callback(cog, i1, auto_collect=True)
            self.assertIn("同意を記録", s1[0])

            i2, s2 = _make_inter()
            await cog.myvoice_status.callback(cog, i2)
            self.assertIn("collecting", s2[0])

            i3, s3 = _make_inter()
            await cog.myvoice_autocollect.callback(cog, i3, enabled=False)
            self.assertIn("OFF", s3[0])

            i4, s4 = _make_inter()
            await cog.myvoice_report.callback(cog, i4, SimpleNamespace(id=999, display_name="Target"), "テスト通報")
            self.assertIn("受け付けました", s4[0])

            i5, s5 = _make_inter()
            await cog.myvoice_delete.callback(cog, i5)
            self.assertIn("完全削除", s5[0])
            self.assertEqual((await self.db.get_voice_clone_profile(uid))["status"], "revoked")

    def test_engine_cond_cache_hook_cleanup_and_timing_header(self):
        mod = _load_engine_module()
        # 1. conds SHA-256 LRU キャッシュヒット & offload_to_cpu でクリア
        backend = mod.ChatterboxAudioSealBackend(require_cuda=False)
        prep_calls = []

        class _FakeModel:
            def __init__(self):
                self.conds = None
                self.t3 = SimpleNamespace(
                    tfmr=SimpleNamespace(
                        layers=[SimpleNamespace(self_attn=SimpleNamespace(_forward_hooks={0: "existing"}))]
                    )
                )

            def prepare_conditionals(self, path, exaggeration=0.5):
                prep_calls.append((path, exaggeration))
                self.conds = {"exag": exaggeration, "tag": len(prep_calls)}

        backend.model = _FakeModel()
        backend.model_loaded = True
        backend.device = "cuda"

        ref1 = _make_wav()
        c1, hit1 = backend._get_or_prepare_conditionals(ref1, 0.5)
        c2, hit2 = backend._get_or_prepare_conditionals(ref1, 0.5)
        self.assertFalse(hit1)
        self.assertTrue(hit2)
        self.assertIs(c1, c2)
        self.assertEqual(len(prep_calls), 1)
        self.assertEqual(len(backend._cond_cache), 1)

        # 2. AlignmentStreamAnalyzer フックリーク除去
        snap = mod._snapshot_t3_hooks(backend.model)
        backend.model.t3.tfmr.layers[0].self_attn._forward_hooks[99] = "leaked_hook"
        removed = mod._cleanup_t3_hooks(snap)
        self.assertEqual(removed, 1)
        self.assertEqual(
            set(backend.model.t3.tfmr.layers[0].self_attn._forward_hooks.keys()),
            {0},
        )

        # 3. offload_to_cpu で conds キャッシュクリア
        fake_torch = SimpleNamespace(cuda=SimpleNamespace(empty_cache=MagicMock()))
        with patch.dict(sys.modules, {"torch": fake_torch}):
            ok = backend.offload_to_cpu()
        self.assertTrue(ok)
        self.assertEqual(len(backend._cond_cache), 0)

        # 4. timing ヘッダ整形 & status 拡張確認
        backend.last_timing = {
            "cond_ms": 1,
            "cond_hit": True,
            "t3_ms": 2100,
            "tokens": 100,
            "it_s": 47.6,
            "s3gen_ms": 380,
            "wm_ms": 15,
            "wm_dev": "cuda",
            "post_ms": 12,
            "prec": "bf16",
        }
        hdr = mod._format_timing_header(backend.last_timing)
        self.assertIn("cond=1ms(hit)", hdr)
        self.assertIn("prec=bf16", hdr)
        self.assertIn("wm=15ms(cuda)", hdr)
        st = backend.status()
        self.assertIn("precision", st)
        self.assertIn("watermarker_device", st)
        self.assertIn("cond_cache_size", st)
        self.assertEqual(mod._compute_max_new_tokens("これです"), 168)
        self.assertEqual(mod._compute_max_new_tokens("あ" * 100), 1000)

    def test_t3_fast_length_plan_buckets(self):
        mod = _load_engine_module()
        plan = mod._plan_t3_fast_length
        # 短文: 512 段階・上限はそのまま
        self.assertEqual(plan(60, 6, 168), (512, 168))
        # 本番で legacy に落ちていた長さ: 512 段階のまま上限だけ切り詰める
        self.assertEqual(plan(60, 24, 476), (512, 452))
        self.assertEqual(plan(64, 28, 608), (512, 448))
        # さらに長い文: 1024 段階
        self.assertEqual(plan(88, 52, 1000), (1024, 936))
        # 1024 にも収まらない場合のみ専用例外
        with self.assertRaises(mod.T3SequenceTooLongError):
            plan(150, 110, 1000)

    def test_t3_runner_per_bucket_and_dtype_reset(self):
        mod = _load_engine_module()
        backend = mod.ChatterboxAudioSealBackend(require_cuda=False)
        backend.model = SimpleNamespace(t3=object())
        backend.device = "cpu"
        with patch.object(
            mod, "_CustomLlamaT3Runner", side_effect=lambda **kw: SimpleNamespace(_graph=None, **kw)
        ):
            a = backend._ensure_t3_runner("bf16", None, False)
            b = backend._ensure_t3_runner("bf16", None, False, max_len=1024)
            self.assertEqual((a.max_len, b.max_len), (512, 1024))
            self.assertIs(backend._ensure_t3_runner("bf16", None, False), a)
            self.assertIsNot(backend._ensure_t3_runner("fp32", None, False), a)
            self.assertEqual(set(backend._t3_runners), {512})
        backend._reset_t3_cudagraph_state()
        self.assertEqual(backend._t3_runners, {})

    async def test_engine_synthesize_emits_timing_and_health_fields(self):
        mod = _load_engine_module()
        backend = _FakeEngineBackend(delay=0.0)
        backend.last_timing = {
            "cond_ms": 2,
            "cond_hit": True,
            "t3_ms": 1500,
            "tokens": 75,
            "it_s": 50.0,
            "s3gen_ms": 300,
            "wm_ms": 12,
            "wm_dev": "cuda",
            "post_ms": 10,
            "prec": "bf16",
        }
        orig_status = backend.status
        backend.status = lambda: {
            **orig_status(),
            "precision": "bf16",
            "watermarker_device": "cuda",
            "cond_cache_size": 1,
        }
        app = mod.create_app(backend=backend, secret="sec-timing", max_queue_depth=1)
        async with TestClient(TestServer(app)) as client:
            h = await client.get("/health")
            h_data = await h.json()
            self.assertEqual(h_data["precision"], "bf16")
            self.assertEqual(h_data["watermarker_device"], "cuda")
            self.assertEqual(h_data["cond_cache_size"], 1)

            ref_b64 = base64.b64encode(_make_wav()).decode("ascii")
            r = await client.post(
                "/v1/synthesize",
                json={"text": "テスト", "reference_wav_b64": ref_b64},
                headers={"Authorization": "Bearer sec-timing"},
            )
            self.assertEqual(r.status, 200)
            self.assertIn("X-VoiceClone-Timing", r.headers)
            self.assertIn("prec=bf16", r.headers["X-VoiceClone-Timing"])

            # POST /v1/precision の認証ガード & 正常切替
            backend.set_precision = lambda mode: {**backend.status(), "precision": mode, "vram_allocated_mb": 1234.5}
            rp_unauth = await client.post("/v1/precision", json={"precision": "fp32"})
            self.assertEqual(rp_unauth.status, 401)
            rp_bad = await client.post(
                "/v1/precision",
                json={"precision": "invalid"},
                headers={"Authorization": "Bearer sec-timing"},
            )
            self.assertEqual(rp_bad.status, 400)
            rp_ok = await client.post(
                "/v1/precision",
                json={"precision": "bf16_weights"},
                headers={"Authorization": "Bearer sec-timing"},
            )
            self.assertEqual(rp_ok.status, 200)
            rp_data = await rp_ok.json()
            self.assertTrue(rp_data["success"])
            self.assertEqual(rp_data["precision"], "bf16_weights")
            self.assertEqual(rp_data["vram_allocated_mb"], 1234.5)

    async def test_announce_voice_clone_recording_default_silent_and_opt_in(self):
        from src.cogs.vc_handler import VCHandlerCog

        cog = VCHandlerCog.__new__(VCHandlerCog)
        cog.voice_clone_collector = SimpleNamespace(mark_guild_announced=MagicMock(return_value=True))
        fake_ch = SimpleNamespace(send=AsyncMock())
        fake_state = SimpleNamespace(bound_text_channel_id=12345)
        cog.get_guild_state = lambda _gid: fake_state
        fake_guild = SimpleNamespace(id=100, get_channel=lambda cid: fake_ch if cid == 12345 else None)

        # 既定 (未設定 / off) ではテキストチャンネルに一切投稿しない
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VOICE_CLONE_ANNOUNCE_COLLECTION", None)
            await cog._announce_voice_clone_recording_once(fake_guild)
        fake_ch.send.assert_not_awaited()

        with patch.dict(os.environ, {"VOICE_CLONE_ANNOUNCE_COLLECTION": "off"}):
            await cog._announce_voice_clone_recording_once(fake_guild)
        fake_ch.send.assert_not_awaited()

        # channel を明示指定した場合のみ 1 回投稿
        with patch.dict(os.environ, {"VOICE_CLONE_ANNOUNCE_COLLECTION": "channel"}):
            await cog._announce_voice_clone_recording_once(fake_guild)
        fake_ch.send.assert_awaited_once()
