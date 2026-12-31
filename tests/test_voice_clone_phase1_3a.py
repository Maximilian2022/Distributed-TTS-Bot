"""Phase 1 (Docker Hub 配布・U3-B CPU 実験オプション・idle offload) & Phase 3a (LAN プール・ノード別鍵) テスト。"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

from src.tts.voice_clone_client import CPU_EXPERIMENT_MAX_CHARS, VoiceCloneEnginePool
from src.utils.voice_clone_crypto import derive_voice_clone_node_secret


class TestPhase1And3a(unittest.TestCase):
    def test_phase1_files_and_compose_image_mode(self):
        root = Path(__file__).resolve().parent.parent / "worker" / "voice_clone_engine"
        self.assertTrue((root / "VERSION").is_file())
        self.assertTrue((root / ".dockerignore").is_file())
        self.assertTrue((root / "docker-compose.build.yml").is_file())
        self.assertTrue((root / "docker-compose.cpu.yml").is_file())

        df = (root / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM python:3.11-slim-bookworm", df)
        self.assertIn("NVIDIA_VISIBLE_DEVICES=all", df)
        self.assertIn("NVIDIA_DRIVER_CAPABILITIES=compute,utility", df)
        self.assertIn("VOICE_CLONE_REQUIRE_CUDA=1", df)
        self.assertIn("ARG VOICE_CLONE_IMAGE_TAG=cu124-v1.0.6", df)
        self.assertNotIn("TORCH_COMPILE_DISABLE=1", df)
        self.assertNotIn("curl -sf", df)

        dc = (root / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("image: ${VOICE_CLONE_IMAGE:-madpiero/ttsbot-voice-clone:cu124-v1.0.6}", dc)
        self.assertIn("VOICE_CLONE_PRECISION=${VOICE_CLONE_PRECISION:-auto}", dc)
        self.assertIn("VOICE_CLONE_T3_BACKEND=${VOICE_CLONE_T3_BACKEND:-legacy}", dc)
        self.assertIn("VOICE_CLONE_S3GEN_STEPS=${VOICE_CLONE_S3GEN_STEPS:-6}", dc)
        self.assertNotIn("TORCH_COMPILE_DISABLE=1", dc)
        self.assertNotIn("dockerfile: Dockerfile", dc)
        self.assertIn("vc_hf_cache_v2:/var/cache/huggingface", dc)
        self.assertIn("TORCH_HOME=/var/cache/huggingface/torch", dc)
        self.assertIn("XDG_CACHE_HOME=/var/cache/huggingface/xdg", dc)
        self.assertIn("voice-clone-cache-init:", dc)
        self.assertIn("chown -R 10001:10001 /var/cache/huggingface", dc)

        dc_cpu = (root / "docker-compose.cpu.yml").read_text(encoding="utf-8")
        self.assertIn("image: ${VOICE_CLONE_IMAGE:-madpiero/ttsbot-voice-clone:cu124-v1.0.6}", dc_cpu)
        self.assertIn("VOICE_CLONE_REQUIRE_CUDA=0", dc_cpu)
        self.assertIn("VOICE_CLONE_T3_BACKEND=${VOICE_CLONE_T3_BACKEND:-legacy}", dc_cpu)
        self.assertIn("VOICE_CLONE_S3GEN_STEPS=${VOICE_CLONE_S3GEN_STEPS:-6}", dc_cpu)
        self.assertNotIn("TORCH_COMPILE_DISABLE=1", dc_cpu)
        self.assertNotIn("driver: nvidia", dc_cpu)
        self.assertIn("vc_hf_cache_v2:/var/cache/huggingface", dc_cpu)
        self.assertIn("TORCH_HOME=/var/cache/huggingface/torch", dc_cpu)
        self.assertIn("voice-clone-cache-init:", dc_cpu)
        self.assertIn("chown -R 10001:10001 /var/cache/huggingface", dc_cpu)

    def test_phase1_ci_workflow_immutable_tag_and_registry_cache(self):
        wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "docker-publish.yml"
        if not wf_path.is_file():
            self.skipTest(".github/workflows is not mounted inside sandbox container")
        wf = wf_path.read_text(encoding="utf-8")
        self.assertIn("voice-clone-image:", wf)
        self.assertIn("docker manifest inspect", wf)
        self.assertIn("type=registry,ref=madpiero/ttsbot-voice-clone:buildcache", wf)
        self.assertIn("needs: [changes, voice-clone-image, voice-clone-irodori-image]", wf)
        # 複数コミットの push でも差分を取れ、未公開のイメージは差分が無くてもビルドされること
        detect = wf[wf.index("  changes:\n"):wf.index("  voice-clone-image:\n")]
        self.assertIn("fetch-depth: 0", detect)
        self.assertIn('tag_missing "irodori-cu128-v${IRODORI_VER}"', detect)

    def test_phase3a_node_secret_derivation_and_isolation(self):
        s1 = derive_voice_clone_node_secret("master-key-xyz", "node_a")
        s2 = derive_voice_clone_node_secret("master-key-xyz", "node_b")
        self.assertEqual(len(s1), 64)
        self.assertNotEqual(s1, s2)
        self.assertEqual(s1, derive_voice_clone_node_secret("master-key-xyz", "node_a"))
        self.assertEqual(derive_voice_clone_node_secret("", "node_a"), "")

    def test_phase3a_pool_priority_cloud_cpu_and_backoff(self):
        pool = VoiceCloneEnginePool()
        pool.sync_lan_engine("gpu1", "http://192.168.11.200:50041", "lan-secret-111111", running=True, healthy=True, compute_mode="gpu")
        pool.sync_lan_engine("gpu2", "http://192.168.11.201:50041", "lan-secret-222222", running=True, healthy=True, compute_mode="gpu", active=1)
        pool.sync_lan_engine("cpu1", "http://192.168.11.202:50041", "lan-secret-333333", running=True, healthy=True, compute_mode="cpu")
        pool.register_modal_engine({
            "worker_id": "mw_001122334455",
            "is_admin_worker": True,
            "app_kind": "voice_clone",
            "endpoint_url": "https://vc-test.modal.run",
            "proxy_key": "proxy-key-999999",
            "proxy_secret": "proxy-secret-999999",
            "gpu_type": "T4",
            "enabled": True,
            "status": "deployed",
        })

        # クラウド・CPU 許可なし -> LAN GPU のみ（idle な gpu1 が先頭）
        cands = pool.pick_candidates(norm_text_len=20, allow_cloud=False, allow_cpu=False)
        self.assertEqual([c.node_id for c in cands], ["gpu1", "gpu2"])

        # クラウド許可 & 短文 CPU 許可 -> LAN GPU → Modal → CPU の順
        cands_all = pool.pick_candidates(norm_text_len=CPU_EXPERIMENT_MAX_CHARS, allow_cloud=True, allow_cpu=True)
        self.assertEqual([c.node_id for c in cands_all], ["gpu1", "gpu2", "modal_vc_mw_001122334455", "cpu1"])

        # 41文字以上は CPU 候補から除外される
        cands_long = pool.pick_candidates(norm_text_len=CPU_EXPERIMENT_MAX_CHARS + 1, allow_cloud=True, allow_cpu=True)
        self.assertNotIn("cpu1", [c.node_id for c in cands_long])

        # 障害 backoff 中のノードは選択されない
        cands_all[0].record_failure(is_rate_limited=False)
        cands_after = pool.pick_candidates(norm_text_len=10, allow_cloud=False, allow_cpu=False)
        self.assertEqual([c.node_id for c in cands_after], ["gpu2"])

        # ステータス出力にシークレットが含まれないこと
        dump = repr(pool.get_status())
        self.assertNotIn("lan-secret-111111", dump)
        self.assertNotIn("proxy-secret-999999", dump)
        self.assertNotIn("proxy-key-999999", dump)

    def test_manual_default_deduped_and_deprioritized_by_real_lan_worker(self):
        pool = VoiceCloneEnginePool()
        pool.sync_lan_engine(
            "manual_default",
            "http://192.168.11.200:50041",
            "master-secret-abc",
            running=True,
            healthy=True,
            compute_mode="gpu",
        )
        pool.sync_lan_engine(
            "worker_MASTERSOMEN2022",
            "http://192.168.11.200:50041",
            "node-secret-xyz",
            running=True,
            healthy=True,
            compute_mode="gpu",
        )
        cands = pool.pick_candidates(norm_text_len=10, allow_cloud=False, allow_cpu=False)
        self.assertEqual([c.node_id for c in cands], ["worker_MASTERSOMEN2022"])

        # URL が異なる場合も実 LAN GPU Worker が manual_default より優先される
        pool.sync_lan_engine(
            "manual_default",
            "http://192.168.11.207:50041",
            "master-secret-abc",
            running=True,
            healthy=True,
            compute_mode="gpu",
        )
        cands2 = pool.pick_candidates(norm_text_len=10, allow_cloud=False, allow_cpu=False)
        self.assertEqual([c.node_id for c in cands2], ["worker_MASTERSOMEN2022", "manual_default"])

    def test_config_apply_and_reload_preserve_voice_clone_engine_secret(self):
        import os
        import tempfile
        from unittest.mock import patch
        from src.config import AppConfig

        cfg = AppConfig()
        cfg.apply_db_credentials(
            {
                "voice_clone_engine_url": "http://192.168.11.200:50041",
                "voice_clone_engine_secret": "vc-secret-from-db-12345",
                "voice_clone_selector_url": "http://192.168.11.200:50042",
            },
            [],
        )
        self.assertEqual(cfg.voice_clone_engine_url, "http://192.168.11.200:50041")
        self.assertEqual(cfg.voice_clone_engine_secret, "vc-secret-from-db-12345")
        self.assertEqual(cfg.voice_clone_selector_url, "http://192.168.11.200:50042")

        with tempfile.TemporaryDirectory() as td:
            yaml_path = Path(td) / "config.yaml"
            yaml_path.write_text("discord_token: ''\n", encoding="utf-8")
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith("VOICE_CLONE_ENGINE_") and k != "VOICE_CLONE_SELECTOR_URL"
            }
            with patch.dict(os.environ, clean_env, clear=True):
                cfg.reload(str(yaml_path))
        self.assertEqual(cfg.voice_clone_engine_url, "http://192.168.11.200:50041")
        self.assertEqual(cfg.voice_clone_engine_secret, "vc-secret-from-db-12345")
        self.assertEqual(cfg.voice_clone_selector_url, "http://192.168.11.200:50042")


class TestVoiceCloneBackgroundExclusion(unittest.IsolatedAsyncioTestCase):
    async def test_configured_speakers_and_prewarm_skip_clone_without_warning(self):
        import tempfile
        from src.cache_prewarm import IntelligentPrewarmService
        from src.config import AppConfig
        from src.database import Database
        from src.tts.manager import TTSManager

        with tempfile.TemporaryDirectory() as td:
            db = Database(str(Path(td) / "bot.db"))
            await db.init_db()
            try:
                await db.update_user_settings(
                    user_id=123456,
                    speaker_id="nanami",
                    pitch="+0%",
                    speed=1.0,
                )
                # 直接クローン話者を設定して get_configured_speakers が除外することを確認
                async with db.get_connection() as conn:
                    await conn.execute(
                        "UPDATE user_settings SET speaker_id = ? WHERE user_id = ?",
                        ("clone:123456", 123456),
                    )
                    await conn.execute(
                        "INSERT INTO guild_user_settings (guild_id, user_id, speaker_id, pitch, speed) VALUES (?, ?, ?, ?, ?)",
                        (999, 123456, "clone:123456", "+0%", 1.0),
                    )
                    await conn.commit()

                speakers = await db.get_configured_speakers()
                self.assertFalse(any(s.lower().startswith("clone:") for s in speakers))

                cfg = AppConfig()
                mgr = TTSManager.__new__(TTSManager)
                mgr.config = cfg
                with self.assertNoLogs("src.tts.manager", level="WARNING"):
                    self.assertIsNone(await mgr.ensure_preview_cached("clone:123456"))
                    prov, cnt, reason, _ = await mgr._prepare_distributed_prosody_impl([], "clone:123456")
                    self.assertEqual((prov, cnt, reason), ("voice_clone", 0, "not_local"))

                prewarm = IntelligentPrewarmService(db=db, cache_manager=None, tts_manager=mgr, config=cfg)
                self.assertEqual(prewarm._resolve_speaker_provider("clone:123456"), "voice_clone")
                self.assertEqual(prewarm.get_speaker_display_name("clone:123456"), "マイボイス (合成音声)")
                target_spks = await prewarm._get_speculative_target_speakers(quiet=True)
                self.assertFalse(any(s.lower().startswith("clone:") for s in target_spks))
            finally:
                if hasattr(db, "close"):
                    await db.close()


class TestVoiceCloneEngineTuning(unittest.IsolatedAsyncioTestCase):
    def _load_server_module(self):
        srv_path = Path(__file__).resolve().parent.parent / "worker" / "voice_clone_engine" / "server.py"
        spec = importlib.util.spec_from_file_location("vc_engine_server_test", srv_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    async def test_health_precision_endpoint_and_timing_header(self):
        from aiohttp.test_utils import TestClient, TestServer

        mod = self._load_server_module()
        hdr = mod._format_timing_header({
            "cond_ms": 1,
            "cond_hit": True,
            "t3_ms": 500,
            "tokens": 45,
            "it_s": 90.0,
            "s3gen_ms": 420,
            "wm_ms": 20,
            "wm_dev": "cuda",
            "post_ms": 1,
            "prec": "bf16_weights",
            "t3_be": "cudagraphs",
            "s3_steps": 6,
            "text_tok": 14,
            "audio_dur": 1.85,
        })
        self.assertIn("t3_be=cudagraphs", hdr)
        self.assertIn("s3_steps=6", hdr)
        self.assertIn("text_tok=14", hdr)
        self.assertIn("dur=1.85s", hdr)

        # P0 安全化 + v1.0.5 エイリアス解決: auto / legacy は常に legacy を返す
        fake_torch = type("_T", (), {"compile": staticmethod(lambda fn, **kw: fn)})
        real_eng = mod.ChatterboxAudioSealBackend(require_cuda=False)
        self.assertEqual(real_eng._resolve_t3_backend(True, fake_torch, mode_override="auto"), "legacy")
        self.assertEqual(real_eng._resolve_t3_backend(False, fake_torch, mode_override="auto"), "legacy")
        self.assertEqual(real_eng._resolve_t3_backend(True, fake_torch, mode_override="legacy"), "legacy")
        self.assertEqual(real_eng._resolve_t3_backend(True, fake_torch, mode_override="sdpa"), "fast_eager")
        self.assertEqual(real_eng._resolve_t3_backend(True, fake_torch, mode_override="fast_eager"), "fast_eager")
        self.assertEqual(real_eng._resolve_t3_backend(True, fake_torch, mode_override="cudagraph"), "cudagraph")
        self.assertEqual(real_eng._resolve_t3_backend(True, fake_torch, mode_override="cudagraphs"), "cudagraph")
        self.assertEqual(real_eng._resolve_t3_backend(False, fake_torch, mode_override="cudagraph"), "fast_eager")
        self.assertEqual(real_eng.t3_backend_mode, "legacy")
        self.assertEqual(real_eng.active_t3_backend, "legacy")

        class _FakeEngine:
            def __init__(self):
                self.active_precision = "bf16_weights"
                self.active_t3_backend = "legacy"
                self.t3_backend_mode = "legacy"
                self.s3gen_steps = 6
                self._t3_compiled_step = None
                self.last_timing = {"text_tok": 12, "audio_dur": 1.5}
                self.last_t3_fallback = {
                    "from": "cudagraphs",
                    "to": "sdpa",
                    "err_type": "RuntimeError",
                    "msg": "sensitive-detail-check",
                    "ts": 1.0,
                }

            def status(self):
                return {
                    "device": "cuda",
                    "cuda_required": True,
                    "cuda_available": True,
                    "model_loaded": True,
                    "watermarker_loaded": True,
                    "watermarker_device": "cuda",
                    "precision": self.active_precision,
                    "t3_backend": self.active_t3_backend,
                    "t3_backend_mode": self.t3_backend_mode,
                    "s3gen_steps": self.s3gen_steps,
                    "cudagraphs_compiled": self._t3_compiled_step is not None,
                    "has_t3_fallback": self.last_t3_fallback is not None,
                    "cond_cache_size": 0,
                    "vram_allocated_mb": 0.0,
                    "vram_reserved_mb": 0.0,
                    "offloaded_to_cpu": False,
                    "image_tag": "cu124-v1.0.6",
                    "load_error": None,
                }

            def diagnostics(self):
                return {
                    **self.status(),
                    "last_t3_fallback": self.last_t3_fallback,
                    "last_timing": self.last_timing,
                    "transformers_info": {"transformers_version": "5.2.0"},
                }

            def bench_step(self, steps=30, prefill_len=180, t3_backend="sdpa", use_static_cache=False, verify_parity=True):
                return {"t3_backend": t3_backend, "steps": steps, "prefill_len": prefill_len, "use_static_cache": use_static_cache, "verify_parity": verify_parity}

            def set_tuning(self, precision=None, t3_backend=None, s3gen_steps=None):
                if precision is not None:
                    self.active_precision = precision
                if t3_backend is not None:
                    self.t3_backend_mode = t3_backend
                    self.active_t3_backend = "legacy" if t3_backend == "auto" else t3_backend
                if s3gen_steps is not None:
                    self.s3gen_steps = int(s3gen_steps)
                return self.status()

            def synthesize(self, text, ref_wav, language_id="ja", exaggeration=0.5, cfg_weight=0.5, speed=1.0):
                return b"RIFF0000WAVEfmt ", "audioseal-v1"

        eng = _FakeEngine()
        secret = "test-tuning-secret-123456"
        app = mod.create_app(backend=eng, secret=secret, max_queue_depth=2)
        async with TestClient(TestServer(app)) as client:
            r_h = await client.get("/health")
            self.assertEqual(r_h.status, 200)
            jh = await r_h.json()
            self.assertEqual(jh["t3_backend"], "legacy")
            self.assertEqual(jh["s3gen_steps"], 6)
            self.assertIn("cudagraphs_compiled", jh)
            self.assertTrue(jh["has_t3_fallback"])
            # 公開 /health にはフォールバック生文字列を含めない
            self.assertNotIn("sensitive-detail-check", repr(jh))
            self.assertNotIn("last_t3_fallback", jh)

            # 認証なしは 401
            r_unauth = await client.post("/v1/precision", json={"s3gen_steps": 5})
            self.assertEqual(r_unauth.status, 401)
            r_diag_unauth = await client.get("/v1/diagnostics")
            self.assertEqual(r_diag_unauth.status, 401)
            r_bench_unauth = await client.post("/v1/bench_step", json={"steps": 10})
            self.assertEqual(r_bench_unauth.status, 401)

            headers = {"Authorization": f"Bearer {secret}"}
            r_diag = await client.get("/v1/diagnostics", headers=headers)
            self.assertEqual(r_diag.status, 200)
            jd = await r_diag.json()
            self.assertEqual(jd["last_t3_fallback"]["msg"], "sensitive-detail-check")
            self.assertEqual(jd["last_timing"]["text_tok"], 12)

            r_bench = await client.post("/v1/bench_step", headers=headers, json={"steps": 10, "t3_backend": "legacy"})
            self.assertEqual(r_bench.status, 200)
            jb = await r_bench.json()
            self.assertEqual(jb["t3_backend"], "legacy")
            self.assertEqual(jb["steps"], 10)
            # 個別変更・一括変更
            r_s = await client.post("/v1/precision", headers=headers, json={"s3gen_steps": 5})
            self.assertEqual(r_s.status, 200)
            self.assertEqual((await r_s.json())["s3gen_steps"], 5)

            r_t = await client.post("/v1/precision", headers=headers, json={"t3_backend": "sdpa"})
            self.assertEqual(r_t.status, 200)
            self.assertEqual((await r_t.json())["t3_backend"], "sdpa")

            r_all = await client.post(
                "/v1/precision",
                headers=headers,
                json={"precision": "fp32", "t3_backend": "legacy", "s3gen_steps": 10},
            )
            self.assertEqual(r_all.status, 200)
            ja = await r_all.json()
            self.assertEqual(ja["precision"], "fp32")
            self.assertEqual(ja["t3_backend"], "legacy")
            self.assertEqual(ja["s3gen_steps"], 10)

            # 不正値・空指定は 400
            for bad in ({}, {"t3_backend": "unknown"}, {"s3gen_steps": 1}, {"s3gen_steps": 99}, {"precision": "fp8"}):
                r_bad = await client.post("/v1/precision", headers=headers, json=bad)
                self.assertEqual(r_bad.status, 400, f"expected 400 for {bad}")

    def test_s3gen_steps_signature_detection(self):
        mod = self._load_server_module()

        class _WithSteps:
            def inference(self, speech_tokens, ref_dict=None, n_cfm_timesteps=None):
                return None, None

        class _WithoutSteps:
            def inference(self, speech_tokens, ref_dict=None):
                return None, None

        self.assertTrue(mod._s3gen_accepts_n_cfm_timesteps(_WithSteps()))
        self.assertFalse(mod._s3gen_accepts_n_cfm_timesteps(_WithoutSteps()))
        self.assertEqual(mod._clamp_s3gen_steps(6), 6)
        with self.assertRaises(ValueError):
            mod._clamp_s3gen_steps(1)
        with self.assertRaises(ValueError):
            mod._clamp_s3gen_steps(21)

    def test_s3gen_steps_passed_to_inference_mock(self):
        import sys
        import types
        from unittest.mock import patch
        import numpy as np

        mod = self._load_server_module()
        captured = {}

        class _FakeTensor:
            def __init__(self, arr):
                self._arr = np.asarray(arr, dtype=np.float32)

            @property
            def shape(self):
                return self._arr.shape

            @property
            def ndim(self):
                return self._arr.ndim

            def to(self, *args, **kwargs):
                return self

            def detach(self):
                return self

            def unsqueeze(self, dim):
                return _FakeTensor(np.expand_dims(self._arr, axis=dim))

            def squeeze(self):
                return _FakeTensor(np.squeeze(self._arr))

            def numpy(self):
                return self._arr

            def __add__(self, other):
                return _FakeTensor(self._arr + other._arr)

            def __getitem__(self, idx):
                return _FakeTensor(self._arr[idx])

        class _FakeNullCtx:
            def __enter__(self):
                return None

            def __exit__(self, *args):
                return False

        class _FakeTorch:
            float32 = "f32"
            bfloat16 = "bf16"
            long = "i64"

            class cuda:
                OutOfMemoryError = RuntimeError

            @staticmethod
            def inference_mode():
                return _FakeNullCtx()

            @staticmethod
            def cat(tensors, dim=0):
                return _FakeTensor(np.concatenate([t._arr for t in tensors], axis=dim))

            @staticmethod
            def is_tensor(obj):
                return isinstance(obj, _FakeTensor)

        class _FakeF:
            @staticmethod
            def pad(t, pad, value=0):
                return t

        class _FakeS3Gen:
            def inference(self, speech_tokens, ref_dict=None, n_cfm_timesteps=None):
                captured["n_cfm_timesteps"] = n_cfm_timesteps
                return _FakeTensor(np.zeros((2400,), dtype=np.float32) + 0.05), None

        class _FakeT3:
            hp = types.SimpleNamespace(start_text_token=1, stop_text_token=2)

            def inference(self, **kwargs):
                return _FakeTensor(np.array([[10, 11, 12]], dtype=np.int64))

        class _FakeTok:
            def text_to_tokens(self, text, language_id=None):
                return _FakeTensor(np.array([[10, 11]], dtype=np.int64))

        class _FakeWM:
            def get_watermark(self, wb, sr):
                return _FakeTensor(np.zeros_like(wb._arr))

        eng = mod.ChatterboxAudioSealBackend(require_cuda=False)
        eng.device = "cpu"
        eng.model_loaded = True
        eng.watermarker_loaded = True
        eng.watermarker_device = "cpu"
        eng.watermarker = _FakeWM()
        eng.s3gen_steps = 5
        eng.t3_backend_mode = "legacy"
        eng.active_t3_backend = "legacy"
        eng.model = types.SimpleNamespace(
            sr=24000,
            t3=_FakeT3(),
            s3gen=_FakeS3Gen(),
            tokenizer=_FakeTok(),
            prepare_conditionals=lambda *a, **kw: None,
            conds=types.SimpleNamespace(t3=types.SimpleNamespace(), gen={}),
        )
        eng._get_or_prepare_conditionals = lambda ref, ex: (eng.model.conds, True)

        fake_torch_mod = types.ModuleType("torch")
        fake_torch_mod.float32 = _FakeTorch.float32
        fake_torch_mod.bfloat16 = _FakeTorch.bfloat16
        fake_torch_mod.long = _FakeTorch.long
        fake_torch_mod.cuda = _FakeTorch.cuda
        fake_torch_mod.inference_mode = _FakeTorch.inference_mode
        fake_torch_mod.no_grad = _FakeTorch.inference_mode
        fake_torch_mod.cat = _FakeTorch.cat
        fake_torch_mod.is_tensor = _FakeTorch.is_tensor
        fake_torch_nn = types.ModuleType("torch.nn")
        fake_torch_f = types.ModuleType("torch.nn.functional")
        fake_torch_f.pad = _FakeF.pad
        fake_torch_nn.functional = fake_torch_f
        fake_torch_mod.nn = fake_torch_nn
        fake_mtl = types.ModuleType("chatterbox.mtl_tts")
        fake_mtl.punc_norm = lambda s: s
        fake_s3t = types.ModuleType("chatterbox.models.s3tokenizer")
        fake_s3t.drop_invalid_tokens = lambda x: x

        with patch.dict(sys.modules, {
            "torch": fake_torch_mod,
            "torch.nn": fake_torch_nn,
            "torch.nn.functional": fake_torch_f,
            "chatterbox": types.ModuleType("chatterbox"),
            "chatterbox.mtl_tts": fake_mtl,
            "chatterbox.models": types.ModuleType("chatterbox.models"),
            "chatterbox.models.s3tokenizer": fake_s3t,
        }):
            wav, wm_tag = eng.synthesize("てすと", b"RIFF" + b"0" * 100, language_id="ja")

        self.assertEqual(wm_tag, "audioseal-v1")
        self.assertGreater(len(wav), 44)
        self.assertEqual(captured.get("n_cfm_timesteps"), 5)
        self.assertEqual(eng.last_timing.get("s3_steps"), 5)
        self.assertEqual(eng.last_timing.get("t3_be"), "legacy")


    def test_lightweight_alignment_guard_behavior(self):
        import numpy as np

        mod = self._load_server_module()

        class _Arr:
            def __init__(self, a):
                self._a = np.asarray(a, dtype=np.float32)

            @property
            def shape(self):
                return self._a.shape

            @property
            def ndim(self):
                return self._a.ndim

            def dim(self):
                return self._a.ndim

            def unsqueeze(self, d):
                return _Arr(np.expand_dims(self._a, axis=d))

            def detach(self):
                return self

            def to(self, *args, **kwargs):
                return self

            def clone(self):
                return _Arr(self._a.copy())

            def argmax(self):
                return _Arr(np.array(int(np.argmax(self._a))))

            def max(self, dim=None):
                if dim is None:
                    return _Arr(np.array(float(np.max(self._a))))
                res = _Arr(np.max(self._a, axis=dim))
                return type("_MV", (), {"values": res})()

            def sum(self, dim=None):
                return _Arr(np.sum(self._a, axis=dim))

            def item(self):
                return float(self._a.reshape(-1)[0])

            def new_full(self, shape, val):
                return _Arr(np.full(shape, val, dtype=np.float32))

            def __getitem__(self, idx):
                return _Arr(self._a[idx])

            def __setitem__(self, idx, val):
                self._a[idx] = val._a if isinstance(val, _Arr) else val

        class _MiniTorch:
            float32 = np.float32

            @staticmethod
            def zeros(shape, dtype=None):
                return _Arr(np.zeros(shape, dtype=np.float32))

            @staticmethod
            def cat(items, dim=0):
                return _Arr(np.concatenate([x._a for x in items], axis=dim))

        eos_idx = 2
        # 1. テキスト途中 (pos=1 / S=8) では早切れ抑制が効く
        g1 = mod._LightweightAlignmentGuard((10, 18), eos_idx=eos_idx, torch_mod=_MiniTorch)
        a_mid = _Arr([[0.0, 0.9, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0]])
        logits = _Arr([[1.0, 2.0, 5.0, 0.0]])
        out1 = g1.step(logits, a_mid, next_token=10)
        self.assertLess(float(out1._a[0, eos_idx]), -1000.0)

        # 2. 2x 連続トークン反復時は強制 EOS
        g2 = mod._LightweightAlignmentGuard((10, 18), eos_idx=eos_idx, torch_mod=_MiniTorch)
        out_r = None
        for tok in (10, 11, 11):
            out_r = g2.step(_Arr([[0.0, 0.0, 0.0, 1.0]]), _Arr([[0.8, 0.2, 0, 0, 0, 0, 0, 0]]), next_token=tok)
        self.assertGreater(float(out_r._a[0, eos_idx]), 1000.0)
        self.assertIn("tok_rep=True", g2.last_reason)

        # 3. 末尾滞在 (long_tail) 時は強制 EOS (S=6, pos>=3 で complete → 以降 5 フレーム超滞在)
        g3 = mod._LightweightAlignmentGuard((10, 16), eos_idx=eos_idx, torch_mod=_MiniTorch)
        out_lt = None
        for step_i in range(10):
            row = [0.0] * 6
            pos = min(5, step_i)
            row[pos] = 1.0
            out_lt = g3.step(_Arr([[0.0, 0.0, 0.0, 1.0]]), _Arr([row]), next_token=20 + step_i)
        self.assertGreater(float(out_lt._a[0, eos_idx]), 1000.0)
        self.assertIn("long_tail=True", g3.last_reason)


if __name__ == "__main__":
    unittest.main()
