"""Irodori-TTS ボイスクローンバックエンドと、GPU 世代によるイメージ自動選択のテスト。"""

import base64
import importlib.util
import io
import os
import re
import sys
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

ENGINE_DIR = Path(__file__).resolve().parent.parent / "worker" / "voice_clone_engine"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ENGINE_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _wav(seconds: float = 0.2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\x10\x00" * int(24000 * seconds))
    return buf.getvalue()


class _RawTextBackend:
    prefers_raw_text = True

    def __init__(self):
        self.texts = []
        self.warmups = 0
        self.last_timing = {}

    def warmup(self):
        self.warmups += 1

    def synthesize(self, text, ref, lang, exaggeration, cfg_weight, speed=1.0):
        self.texts.append(text)
        return _wav(), "silentcipher-v1"


class IrodoriEngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_text_is_preferred_and_warmup_runs_on_startup(self):
        mod = _load("vc_engine_irodori_test", "server.py")
        ref = base64.b64encode(_wav()).decode()
        headers = {"Authorization": "Bearer s"}
        backend = _RawTextBackend()
        async with TestClient(TestServer(mod.create_app(backend=backend, secret="s"))) as client:
            body = {"text": "きょーわあつい", "raw_text": "今日は暑い", "reference_wav_b64": ref}
            r = await client.post("/v1/synthesize", json=body, headers=headers)
            self.assertEqual(r.status, 200)
            # raw_text を送らない旧 Master からの要求も受け付ける
            r = await client.post("/v1/synthesize", json={"text": "かな", "reference_wav_b64": ref}, headers=headers)
            self.assertEqual(r.status, 200)
        self.assertEqual(backend.texts, ["今日は暑い", "かな"])
        self.assertEqual(backend.warmups, 1)

    async def test_backend_without_raw_text_support_uses_kana(self):
        mod = _load("vc_engine_irodori_test", "server.py")
        backend = _RawTextBackend()
        backend.prefers_raw_text = False
        async with TestClient(TestServer(mod.create_app(backend=backend, secret="s"))) as client:
            await client.post(
                "/v1/synthesize",
                json={"text": "かな", "raw_text": "漢字", "reference_wav_b64": base64.b64encode(_wav()).decode()},
                headers={"Authorization": "Bearer s"},
            )
        self.assertEqual(backend.texts, ["かな"])

    def test_model_selection_by_env(self):
        mod = _load("vc_engine_irodori_test", "server.py")
        irodori = _load("irodori_backend", "irodori_backend.py")
        with patch.dict(os.environ, {"VOICE_CLONE_MODEL": "irodori"}):
            self.assertIsInstance(mod._create_backend(0.3, True), irodori.IrodoriBackend)
        with patch.dict(os.environ, {"VOICE_CLONE_MODEL": ""}):
            self.assertIsInstance(mod._create_backend(0.3, True), mod.ChatterboxAudioSealBackend)
        with patch.dict(os.environ, {"VOICE_CLONE_MODEL": "unknown"}):
            with self.assertRaises(ValueError):
                mod._create_backend(0.3, True)

    def test_backend_caches_reference_and_leaves_no_files(self):
        irodori = _load("irodori_backend", "irodori_backend.py")
        seen, encodes = [], []

        def _encode(codec, paths, **kw):
            encodes.append(paths)
            return ("latent", [])

        cache = irodori._MemoryReferenceCache(_encode, max_entries=2)

        class _Audio:
            def float(self): return self
            def cpu(self): return self
            def numpy(self):
                import numpy as np
                return np.ones(2400, dtype="float32") * 0.1

        def _synth(req):
            self.assertTrue(os.path.isfile(req.ref_wavs[0]))
            seen.append(req)
            cache.encode(None, req.ref_wavs, normalize_db=-16.0)
            return SimpleNamespace(audio=_Audio(), sample_rate=24000, stage_timings=[("sample_meanflow", 0.01)])

        b = irodori.IrodoriBackend(lambda a, sr: b"RIFF", require_cuda=False)
        b.model_loaded, b._ref_cache = True, cache
        b.runtime = SimpleNamespace(synthesize=_synth, watermarker=SimpleNamespace(ready=True))
        fake = SimpleNamespace(SamplingRequest=lambda **kw: SimpleNamespace(**kw))
        with patch.dict(sys.modules, {"irodori_tts": SimpleNamespace(), "irodori_tts.inference_runtime": fake}):
            b.synthesize("今日は", _wav(), speed=1.25)
            self.assertFalse(b.last_timing["cond_hit"])
            b.synthesize("明日は", _wav())
        self.assertTrue(b.last_timing["cond_hit"])
        self.assertEqual(len(encodes), 1)
        self.assertAlmostEqual(seen[0].duration_scale, 0.8)
        self.assertFalse(os.path.exists(seen[0].ref_wavs[0]))
        self.assertIn("sample=10ms", irodori.format_timing(b.last_timing))


class IrodoriMasterTests(unittest.TestCase):
    def test_raw_text_removes_control_tags_and_keeps_kanji(self):
        from src.tts.voice_clone_client import prepare_raw_text_ja

        self.assertEqual(prepare_raw_text_ja("今日は暑いwww"), "今日は暑い")
        out = prepare_raw_text_ja("[laugh]<whisper>秘密</whisper>")
        self.assertIn("秘密", out)
        self.assertFalse(re.search(r"[\[\]<>]", out))

    def test_image_selection_by_gpu_generation(self):
        from src.web.server import WebServer

        ver = (ENGINE_DIR / "VERSION_IRODORI").read_text().strip()
        img = "madpiero/ttsbot-voice-clone:irodori-{}-v" + ver
        self.assertIn(f"ARG VOICE_CLONE_IMAGE_TAG=irodori-cu128-v{ver}", (ENGINE_DIR / "Dockerfile.irodori").read_text())
        pick = WebServer._select_voice_clone_image
        for gpu, vram in (
            ("NVIDIA GeForce RTX 3090", 24), ("NVIDIA GeForce RTX 4060 Ti", 8), ("NVIDIA GeForce RTX 5090", 32),
            ("NVIDIA RTX A4000", 16), ("NVIDIA GeForce RTX 3060 Laptop GPU", 6), ("NVIDIA RTX 4000 SFF Ada Generation", 20), ("NVIDIA RTX PRO 6000 Blackwell", 96),
        ):
            self.assertEqual(pick(gpu, vram, "gpu"), img.format("cu128"), gpu)
        for gpu, vram, mode in (
            ("NVIDIA GeForce RTX 3050", 4, "gpu"), ("NVIDIA GeForce GTX 1050 Ti", 4, "gpu"),
            ("NVIDIA GeForce GTX 1660 SUPER", 6, "gpu"), ("NVIDIA GeForce GTX 980 Ti", 6, "gpu"), ("", 24, "gpu"),
        ):
            self.assertIsNone(pick(gpu, vram, mode), gpu)
        for gpu, vram in (
            ("NVIDIA GeForce GTX 1080 Ti", 11), ("NVIDIA GeForce GTX 1060 6GB", 6), ("NVIDIA GeForce RTX 2080 SUPER", 8),
            ("NVIDIA TITAN Xp", 12), ("Quadro RTX 4000", 8), ("Quadro P5000", 16), ("Tesla T4", 15),
        ):
            self.assertEqual(pick(gpu, vram, "gpu"), img.format("cu126"), gpu)
        self.assertEqual(pick("", 0, "cpu"), img.format("cpu"))
        # CI が作るイメージの種類と、選択先・Dockerfile の種類を一致させる
        dockerfile = (ENGINE_DIR / "Dockerfile.irodori").read_text(encoding="utf-8")
        for variant in ("cu128", "cu126", "cpu"):
            self.assertIn(variant, dockerfile)
        workflow = ENGINE_DIR.parent.parent / ".github" / "workflows" / "docker-publish.yml"
        if workflow.is_file():
            wf = workflow.read_text(encoding="utf-8")
            self.assertIn("variant: [cu128, cu126, cpu]", wf)
            self.assertIn("IRODORI_VARIANT=${{ matrix.variant }}", wf)

    def test_device_selection_and_low_peak_load(self):
        irodori = _load("irodori_backend", "irodori_backend.py")
        moves = []

        def _original(module, *, device, dtype):
            moves.append((device, dtype))
            return module

        runtime_mod = SimpleNamespace(move_module=_original)
        with patch.dict(sys.modules, {"torch": SimpleNamespace(device=lambda name: name)}):
            irodori._patch_low_peak_load(runtime_mod)
            irodori._patch_low_peak_load(runtime_mod)  # 二重に適用しない
            self.assertEqual(runtime_mod.move_module("m", device="cuda", dtype="fp16"), "m")
        self.assertEqual(moves, [("cpu", "fp16"), ("cuda", "fp16")])

        threads = []
        no_gpu = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False), set_num_threads=threads.append)
        with patch.dict(sys.modules, {"torch": no_gpu, "huggingface_hub": None}), \
                patch.dict(os.environ, {"VOICE_CLONE_CPU_THREADS": "3"}):
            strict = irodori.IrodoriBackend(lambda a, sr: b"", require_cuda=True)
            with self.assertRaisesRegex(RuntimeError, "CUDA is required"):
                strict.ensure_loaded()
            cpu = irodori.IrodoriBackend(lambda a, sr: b"", require_cuda=False)
            with self.assertRaises(ImportError):  # デバイス確定後の import で止まる
                cpu.ensure_loaded()
        self.assertEqual((cpu.device, cpu.precision, threads), ("cpu", "fp32", [3]))


if __name__ == "__main__":
    unittest.main()
