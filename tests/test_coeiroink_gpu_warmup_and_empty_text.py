"""GPU 版 COEIROINK の libcuda 互換リンク・初回推論ウォームアップと、読み上げ不能テキストの静かなスキップのテスト"""
import ast
import asyncio
import os
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web

from src.tts.base import NothingToSpeakError, TTSError
from src.tts.manager import TTSManager
from src.web.static import agent as agent_mod
from src.web.server import WebServer

REPO = Path(__file__).resolve().parent.parent
# COEIROINK v2 の /v1/synthesis 必須フィールド (欠けると HTTP 422)
COEIROINK_REQUIRED = (
    "speakerUuid", "styleId", "text", "speedScale", "volumeScale", "pitchScale", "intonationScale",
    "prePhonemeLength", "postPhonemeLength", "outputSamplingRate",
)


def _manifest_entrypoint() -> str:
    tree = ast.parse((REPO / "src/web/server.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value == "entrypoint_sh":
                    return ast.literal_eval(v)
    raise AssertionError("entrypoint_sh not found in worker manifest")


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@unittest.skipUnless(shutil.which("bash"), "bash is required")
class TestCoeiroinkLibcudaCompatShim(unittest.TestCase):
    """WSL2 で libcuda.so.1 しか公開されない GPU ドライバー向けの互換リンク"""

    LDCONFIG = {
        "so1_only": "\tlibcuda.so.1 (libc6,x86-64) => /usr/lib/wsl/drivers/nv_x/libcuda.so.1",
        "both": "\tlibcuda.so.1 (libc6,x86-64) => /usr/lib/x86_64-linux-gnu/libcuda.so.1\n"
                "\tlibcuda.so (libc6,x86-64) => /usr/lib/x86_64-linux-gnu/libcuda.so",
        "cpu": "\tlibc.so.6 (libc6,x86-64) => /lib/x86_64-linux-gnu/libc.so.6",
    }

    def setUp(self):
        script = _manifest_entrypoint()
        self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True).returncode, 0)
        lines = script.splitlines()
        start = next(i for i, l in enumerate(lines) if l.startswith("if ! ldconfig"))
        end = next(i for i in range(start, len(lines)) if lines[i] == "fi")
        self.tmp = tempfile.TemporaryDirectory()
        self.compat = os.path.join(self.tmp.name, "cuda-compat")
        self.shim = "\n".join(lines[start:end + 1]).replace("/opt/cuda-compat", self.compat)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, case: str):
        out_file = os.path.join(self.tmp.name, "ldconfig.out")
        Path(out_file).write_text(self.LDCONFIG[case] + "\n", encoding="utf-8")
        script = (
            f"ldconfig() {{ cat '{out_file}'; }}\n"
            "set -e\nLD_LIBRARY_PATH=/base\n"
            f"{self.shim}\n"
            "echo \"LD=$LD_LIBRARY_PATH\"\n"
        )
        res = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        link = os.path.join(self.compat, "libcuda.so")
        return res.stdout, (os.readlink(link) if os.path.islink(link) else None)

    def test_links_unversioned_libcuda_when_only_so1_is_exposed(self):
        out, link = self._run("so1_only")
        self.assertEqual(link, "/usr/lib/wsl/drivers/nv_x/libcuda.so.1")
        self.assertIn(f"LD={self.compat}:/base", out)

    def test_noop_when_libcuda_so_already_resolvable(self):
        out, link = self._run("both")
        self.assertIsNone(link)
        self.assertIn("LD=/base", out)

    def test_noop_on_cpu_images(self):
        out, link = self._run("cpu")
        self.assertIsNone(link)
        self.assertIn("LD=/base", out)


class TestCoeiroinkGpuWarmup(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        agent_mod._ENGINE_HOST_CACHE.clear()
        self.synth_calls = []
        self.synth_status = 200

        async def speakers(request):
            return web.json_response([
                {"speakerName": "empty", "speakerUuid": "u0", "styles": []},
                {"speakerName": "spk", "speakerUuid": "u1", "styles": [{"styleName": "n", "styleId": 7}]},
                {"speakerName": "spk2", "speakerUuid": "u2", "styles": [{"styleName": "a", "styleId": 1}, {"styleName": "b", "styleId": 2}]},
            ])

        async def synthesis(request):
            body = await request.json()
            self.synth_calls.append(body)
            missing = [k for k in COEIROINK_REQUIRED if k not in body]
            if missing:
                return web.json_response({"detail": [{"loc": ["body", k], "msg": "field required"} for k in missing]}, status=422)
            return web.Response(status=self.synth_status, body=b"RIFFwav")

        app = web.Application()
        app.router.add_get("/v1/speakers", speakers)
        app.router.add_post("/v1/synthesis", synthesis)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.port = _free_port()
        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()

        self.patches = [
            patch.dict(agent_mod.ENGINES["coeiroink"], {"port": self.port}),
            patch.object(agent_mod, "engine_candidate_hosts", return_value=["127.0.0.1"]),
        ]
        for p in self.patches:
            p.start()

        import aiohttp
        self.session = aiohttp.ClientSession()
        self.agent = agent_mod.WorkerAgent.__new__(agent_mod.WorkerAgent)
        self.agent.specs = {"gpu": True}
        self.agent._coeiroink_warmed_started_at = ""
        self.agent._coeiroink_warmup_task = None
        self.agent._coeiroink_warmup_failures = 0
        self.agent._coeiroink_warmup_last_failure = 0.0
        self.agent.get_session = AsyncMock(return_value=self.session)

    async def asyncTearDown(self):
        await self.session.close()
        await self.runner.cleanup()
        for p in self.patches:
            p.stop()
        agent_mod._ENGINE_HOST_CACHE.clear()

    async def _tick(self, started_at: str):
        with patch.object(agent_mod, "get_container_started_at", return_value=started_at):
            self.agent._maybe_schedule_coeiroink_warmup()
        task = self.agent._coeiroink_warmup_task
        if task is not None:
            await task

    async def test_warms_once_per_container_start(self):
        await self._tick("2026-12-11T00:00:00Z")
        self.assertEqual(len(self.synth_calls), 1)
        self.assertEqual(self.synth_calls[0]["speakerUuid"], "u1")
        self.assertEqual(self.synth_calls[0]["styleId"], 7)
        await self._tick("2026-12-11T00:00:00Z")
        self.assertEqual(len(self.synth_calls), 1)
        # コンテナが再起動された (StartedAt が変わった) ら再度ウォームアップする
        await self._tick("2026-12-11T01:00:00Z")
        self.assertEqual(len(self.synth_calls), 2)

    async def test_warms_the_voice_master_is_about_to_use(self):
        self.agent.remember_coeiroink_voice("ci_u2_2")
        await self._tick("a")
        self.assertEqual((self.synth_calls[0]["speakerUuid"], self.synth_calls[0]["styleId"]), ("u2", 2))
        # 形式が正しくない値は無視し、この Worker に無い声なら先頭の声で GPU の初期化だけ済ませる
        for bad in (None, "", "x" * 200, "u2_2; rm", {"a": 1}):
            self.agent.remember_coeiroink_voice(bad)
        self.assertEqual(self.agent._coeiroink_voice_hint, "u2_2")
        self.agent.remember_coeiroink_voice("unknown_9")
        await self._tick("b")
        self.assertEqual(self.synth_calls[1]["speakerUuid"], "u1")

    async def test_skips_cpu_workers(self):
        self.agent.specs = {"gpu": False}
        await self._tick("2026-12-11T00:00:00Z")
        self.assertEqual(self.synth_calls, [])

    async def test_backs_off_after_repeated_failures(self):
        self.synth_status = 500
        await self._tick("a")
        await self._tick("b")  # クラッシュ後の再起動を模擬 (StartedAt が変わる)
        self.assertEqual(len(self.synth_calls), 2)
        self.assertEqual(self.agent._coeiroink_warmup_failures, 2)
        await self._tick("c")
        self.assertEqual(len(self.synth_calls), 2)  # 連続失敗後は一定時間試さない (クラッシュループ防止)
        self.agent._coeiroink_warmup_last_failure = time.time() - agent_mod.WorkerAgent.COEIROINK_WARMUP_FAILURE_BACKOFF - 1
        self.synth_status = 200
        await self._tick("c")
        self.assertEqual(len(self.synth_calls), 3)
        self.assertEqual(self.agent._coeiroink_warmup_failures, 0)


class TestTunnelSynthesisPayload(unittest.IsolatedAsyncioTestCase):
    async def test_coeiroink_tunnel_payload_has_required_fields(self):
        captured = {}

        async def fake_engine_request(session, method, port, path, *, timeout, params=None, json_body=None):
            captured.update(json_body or {})
            return 200, b"RIFFwav"

        with patch.object(agent_mod, "engine_request", side_effect=fake_engine_request):
            out = await agent_mod.synthesize_local("coeiroink", 0, "テスト", speaker_uuid="u1", style_id=3)
        self.assertEqual(out, b"RIFFwav")
        for k in COEIROINK_REQUIRED:
            self.assertIn(k, captured, k)


class TestEngineControlDuringUpdate(unittest.IsolatedAsyncioTestCase):
    async def test_engine_start_is_rejected_while_updating(self):
        from aiohttp.test_utils import make_mocked_request
        agent = agent_mod.WorkerAgent.__new__(agent_mod.WorkerAgent)
        agent._update_lock = asyncio.Lock()
        agent.start_engine = AsyncMock(return_value=True)
        app = web.Application()
        app[agent_mod.AGENT_APP_KEY] = agent
        req = make_mocked_request("POST", "/engine/start?engine=coeiroink", app=app)
        async with agent._update_lock:
            resp = await agent_mod.handle_engine_start(req)
        self.assertEqual(resp.status, 409)
        agent.start_engine.assert_not_called()
        resp = await agent_mod.handle_engine_start(make_mocked_request("POST", "/engine/start?engine=coeiroink", app=app))
        self.assertEqual(resp.status, 200)
        agent.start_engine.assert_awaited_once_with("coeiroink")


class TestStagedPiggybackUpdate(unittest.TestCase):
    """旧 Agent には Agent のみを先に更新させ、新 Agent で構成を再適用させる"""

    def _server(self):
        server = WebServer.__new__(WebServer)
        server.FULL_RECONFIG_MIN_AGENT_VERSION = "3.15.5"
        server._piggyback_stage = None
        return server

    def test_old_agent_needing_both_gets_agent_only_stage(self):
        server = self._server()
        self.assertTrue(server._is_agent_only_update_stage("3.15.3", True, True))
        self.assertFalse(server._is_agent_only_update_stage("3.15.5", False, True))  # 新 Agent は構成再適用できる
        self.assertFalse(server._is_agent_only_update_stage("3.15.3", True, False))  # 構成変更が無ければ通常の Agent 更新
        self.assertFalse(server._is_agent_only_update_stage("", True, True))

    def test_full_stage_is_granted_once_after_agent_stage(self):
        server = self._server()
        server._piggyback_stage = "agent"
        self.assertFalse(server._should_grant_full_stage(True, True))  # Agent 更新がまだ終わっていない
        self.assertTrue(server._should_grant_full_stage(False, True))
        self.assertEqual(server._piggyback_stage, "full")
        self.assertFalse(server._should_grant_full_stage(False, True))  # 許可は 1 回だけ


class TestNothingToSpeak(unittest.IsolatedAsyncioTestCase):
    def _manager(self):
        mgr = TTSManager.__new__(TTSManager)
        mgr._get_voice_config = MagicMock(return_value=SimpleNamespace(provider="azure", name="n"))
        mgr.resolve_cache_text = MagicMock(side_effect=lambda t, *a, **k: t)
        mgr.cache_manager = MagicMock()
        mgr.cache_manager.get = AsyncMock(return_value=None)
        mgr.cache_manager.save = AsyncMock()
        mgr.db = None
        return mgr

    async def test_unspeakable_text_raises_nothing_to_speak_without_saving(self):
        mgr = self._manager()
        with self.assertRaises(NothingToSpeakError):
            await mgr.get_audio_path(user_id=1, speaker_id="x", pitch="0%", speed=1.0, text="!!", chunks=[])
        mgr.cache_manager.save.assert_not_called()

    def test_nothing_to_speak_is_a_tts_error(self):
        self.assertTrue(issubclass(NothingToSpeakError, TTSError))


if __name__ == "__main__":
    unittest.main()
