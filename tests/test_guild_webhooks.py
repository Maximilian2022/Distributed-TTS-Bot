"""外部 Webhook 読み上げ機能のテスト (DB / 受付 API / 管理 API / CSRF 除外 / キュー投入)"""
import asyncio
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord
from aiohttp.test_utils import AioHTTPTestCase, unittest_run_loop

from src.cogs.vc_handler import VCHandlerCog
from src.config import AppConfig
from src.database import Database, WEBHOOK_TOKEN_PREFIX
from src.web.server import WebServer

GUILD_ID = 111222333
VC_ID = 444555666


class TestGuildWebhookDB(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "bot.db"))
        await self.db.init_db()

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def test_create_verify_rotate_delete(self):
        hook, token = await self.db.create_guild_webhook(GUILD_ID, VC_ID, "地震速報", "", 42)
        self.assertTrue(token.startswith(WEBHOOK_TOKEN_PREFIX))
        wid = hook["webhook_id"]

        # トークン平文は保存しない
        stored = await self.db.get_guild_webhook(wid)
        self.assertNotIn(token, str(stored))
        self.assertIsNone(stored["last_used_at"])

        verified = await self.db.verify_guild_webhook(wid, token)
        self.assertIsNotNone(verified)
        self.assertEqual(int(verified["voice_channel_id"]), VC_ID)
        self.assertIsNotNone((await self.db.get_guild_webhook(wid))["last_used_at"])

        self.assertIsNone(await self.db.verify_guild_webhook(wid, token + "x"))
        self.assertIsNone(await self.db.verify_guild_webhook(wid, "no_prefix_token"))
        self.assertIsNone(await self.db.verify_guild_webhook("unknown", token))

        # 別ギルドからは更新・再発行・削除できない
        self.assertFalse(await self.db.update_guild_webhook(wid, 999, VC_ID, "x", ""))
        self.assertIsNone(await self.db.rotate_guild_webhook_token(wid, 999))
        self.assertFalse(await self.db.delete_guild_webhook(wid, 999))

        new_token = await self.db.rotate_guild_webhook_token(wid, GUILD_ID)
        self.assertNotEqual(new_token, token)
        self.assertIsNone(await self.db.verify_guild_webhook(wid, token))
        self.assertIsNotNone(await self.db.verify_guild_webhook(wid, new_token))

        self.assertTrue(await self.db.update_guild_webhook(wid, GUILD_ID, VC_ID + 1, "改名", ""))
        self.assertEqual((await self.db.get_guild_webhook(wid))["name"], "改名")
        self.assertEqual(len(await self.db.list_guild_webhooks(GUILD_ID)), 1)

        self.assertTrue(await self.db.delete_guild_webhook(wid, GUILD_ID))
        self.assertIsNone(await self.db.verify_guild_webhook(wid, new_token))
        self.assertEqual(await self.db.list_guild_webhooks(GUILD_ID), [])


def _member(is_bot):
    m = MagicMock()
    m.bot = is_bot
    return m


class _WebhookWebBase(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = tempfile.TemporaryDirectory()
        config = AppConfig()
        config.db_path = os.path.join(self.tmp.name, "bot.db")
        self.config = config
        self.db = Database(config.db_path)
        await self.db.init_db()
        tts = MagicMock()
        tts.ws_worker_nodes = {}
        for pool_name in ("voicevox_pool", "sharevox_pool", "coeiroink_pool"):
            pool_mock = MagicMock()
            pool_mock.nodes = []
            pool_mock.get_status.return_value = []
            setattr(tts, pool_name, pool_mock)
        self.web_server = WebServer(
            bot=MagicMock(), config=config, database=self.db, cache_manager=MagicMock(), tts_manager=tts
        )
        return self.web_server.app

    async def tearDownAsync(self):
        await self.db.close()
        self.tmp.cleanup()

    def _install_bot(self, connected_vc_id=VC_ID, humans=True, result="queued"):
        """Bot が connected_vc_id に接続している状態を作る (None なら未接続)"""
        bot = MagicMock()
        guild = MagicMock()
        guild.id = GUILD_ID
        if connected_vc_id is None:
            guild.voice_client = None
        else:
            vc = MagicMock()
            vc.is_connected.return_value = True
            vc.channel.id = connected_vc_id
            vc.channel.members = [_member(True)] + ([_member(False)] if humans else [])
            guild.voice_client = vc
        bot.get_guild.side_effect = lambda gid: guild if gid == GUILD_ID else None
        cog = MagicMock()
        cog.enqueue_webhook_message = AsyncMock(return_value=result)
        bot.get_cog.return_value = cog
        pool = MagicMock()
        pool.get_all_bots.return_value = [bot]
        self.web_server.bot_pool = pool
        return cog, guild


class TestWebhookReceive(_WebhookWebBase):
    async def _hook(self, name="スクリプト", speaker=""):
        return await self.db.create_guild_webhook(GUILD_ID, VC_ID, name, speaker, 1)

    def _post(self, wid, token=None, json=None, data=None, headers=None):
        h = dict(headers or {})
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        kwargs = {"headers": h}
        if json is not None:
            kwargs["json"] = json
        if data is not None:
            kwargs["data"] = data
        return self.client.post(f"/api/webhook/{wid}", **kwargs)

    @unittest_run_loop
    async def test_auth_failures_are_indistinguishable(self):
        hook, token = await self._hook()
        self._install_bot()
        for wid, tok in ((hook["webhook_id"], None), (hook["webhook_id"], "whk_wrong"), ("deadbeefdeadbeef", token)):
            res = await self._post(wid, tok, json={"text": "hi"})
            self.assertEqual(res.status, 401)
            self.assertEqual(await res.json(), {"error": "Unauthorized"})

    @unittest_run_loop
    async def test_body_validation(self):
        hook, token = await self._hook()
        cog, _ = self._install_bot()
        wid = hook["webhook_id"]
        self.assertEqual((await self._post(wid, token, data=b"not json")).status, 400)
        self.assertEqual((await self._post(wid, token, json=["text"])).status, 400)
        self.assertEqual((await self._post(wid, token, json={"text": "   "})).status, 400)
        self.assertEqual((await self._post(wid, token, json={"text": 123})).status, 400)
        self.assertEqual((await self._post(wid, token, json={"text": "あ" * 201})).status, 400)
        self.assertEqual((await self._post(wid, token, data=b'{"text":"' + b"a" * 5000 + b'"}')).status, 413)
        cog.enqueue_webhook_message.assert_not_called()

    @unittest_run_loop
    async def test_delivered_and_priority(self):
        hook, token = await self._hook(name="速報", speaker="sp1")
        cog, guild = self._install_bot()
        res = await self._post(hook["webhook_id"], token, json={"text": "  テストです  "})
        self.assertEqual(res.status, 200)
        self.assertEqual(await res.json(), {"delivered": True, "priority": False})
        cog.enqueue_webhook_message.assert_awaited_once_with(
            guild, "テストです", speaker_id="sp1", source_name="速報", priority=False
        )

        res = await self._post(hook["webhook_id"], token, json={"text": "緊急", "priority": True})
        self.assertEqual((await res.json())["priority"], True)
        # 真偽値 true 以外 ("true" 文字列など) は優先扱いしない
        res = await self._post(hook["webhook_id"], token, json={"text": "緊急", "priority": "true"})
        self.assertEqual((await res.json())["priority"], False)

    @unittest_run_loop
    async def test_not_delivered_reasons(self):
        hook, token = await self._hook()
        wid = hook["webhook_id"]

        self._install_bot(connected_vc_id=None)
        self.assertEqual((await (await self._post(wid, token, json={"text": "a"})).json())["reason"], "no_bot_in_vc")

        self._install_bot(connected_vc_id=VC_ID + 1)
        self.assertEqual((await (await self._post(wid, token, json={"text": "a"})).json())["reason"], "no_bot_in_vc")

        cog, _ = self._install_bot(humans=False)
        self.assertEqual((await (await self._post(wid, token, json={"text": "a"})).json())["reason"], "no_humans")
        cog.enqueue_webhook_message.assert_not_called()

        self._install_bot(result="nothing_to_speak")
        body = await (await self._post(wid, token, json={"text": "a"})).json()
        self.assertEqual(body, {"delivered": False, "reason": "nothing_to_speak"})

    @unittest_run_loop
    async def test_rate_limit_per_webhook(self):
        hook, token = await self._hook()
        hook2, token2 = await self._hook(name="other")
        self._install_bot()
        for _ in range(WebServer.WEBHOOK_RATE_PER_MINUTE):
            self.assertEqual((await self._post(hook["webhook_id"], token, json={"text": "a"})).status, 200)
        res = await self._post(hook["webhook_id"], token, json={"text": "a"})
        self.assertEqual(res.status, 429)
        self.assertEqual(res.headers.get("Retry-After"), "60")
        # 別の Webhook は影響を受けない
        self.assertEqual((await self._post(hook2["webhook_id"], token2, json={"text": "a"})).status, 200)

    @unittest_run_loop
    async def test_csrf_exempt_only_with_authorization_header(self):
        hook, token = await self._hook()
        self._install_bot()
        self.web_server._is_wan_request = lambda request: True
        # スクリプトからの呼び出し (Origin なし + Bearer) はインターネット経由でも通る
        res = await self._post(hook["webhook_id"], token, json={"text": "a"})
        self.assertEqual(res.status, 200)
        # Authorization なしは通常どおり CSRF 検査で弾く
        res = await self._post(hook["webhook_id"], None, json={"text": "a"})
        self.assertEqual(res.status, 403)
        # 管理 API (Cookie 認証) は Authorization を付けても CSRF 除外にならない
        res = await self.client.post(
            "/api/webhooks", json={"guild_id": str(GUILD_ID)}, headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(res.status, 403)


class TestWebhookManagementAPI(_WebhookWebBase):
    def _cookie(self, user_id=777):
        token = self.web_server.auth.create_session_token(
            {"id": user_id, "username": "admin", "global_name": "admin"}, is_admin=False
        )
        return {"ttsbot_session": token}

    def _fake_guild(self, is_admin=True, has_role=False):
        guild = MagicMock()
        guild.id = GUILD_ID
        voice = MagicMock(spec=discord.VoiceChannel)
        voice.name = "雑談"
        text = MagicMock(spec=discord.TextChannel)
        guild.get_channel.side_effect = lambda cid: {VC_ID: voice, VC_ID + 1: text}.get(cid)
        self.web_server._get_guild_and_perms = AsyncMock(
            return_value=(guild, {"is_admin": is_admin, "has_role": has_role})
        )
        return guild

    @unittest_run_loop
    async def test_requires_admin_or_role(self):
        self._fake_guild(is_admin=False, has_role=False)
        res = await self.client.get(f"/api/webhooks?guild_id={GUILD_ID}", cookies=self._cookie())
        self.assertEqual(res.status, 403)
        res = await self.client.post(
            "/api/webhooks", json={"guild_id": str(GUILD_ID), "voice_channel_id": str(VC_ID)}, cookies=self._cookie()
        )
        self.assertEqual(res.status, 403)
        self.assertEqual(await self.db.list_guild_webhooks(GUILD_ID), [])

    @unittest_run_loop
    async def test_crud_flow(self):
        self._fake_guild(is_admin=False, has_role=True)
        cookies = self._cookie()

        # テキストチャンネル・存在しない話者は拒否
        res = await self.client.post(
            "/api/webhooks", json={"guild_id": str(GUILD_ID), "voice_channel_id": str(VC_ID + 1)}, cookies=cookies
        )
        self.assertEqual(res.status, 400)
        res = await self.client.post(
            "/api/webhooks",
            json={"guild_id": str(GUILD_ID), "voice_channel_id": str(VC_ID), "speaker_id": "__no_such_voice__"},
            cookies=cookies,
        )
        self.assertEqual(res.status, 400)
        res = await self.client.post("/api/webhooks", data=b"broken", cookies=cookies)
        self.assertEqual(res.status, 400)

        res = await self.client.post(
            "/api/webhooks",
            json={"guild_id": str(GUILD_ID), "voice_channel_id": str(VC_ID), "name": "地震"},
            cookies=cookies,
        )
        self.assertEqual(res.status, 200)
        data = await res.json()
        token = data["token"]
        wid = data["webhook"]["webhook_id"]
        self.assertTrue(token.startswith(WEBHOOK_TOKEN_PREFIX))
        self.assertTrue(data["webhook"]["url"].endswith(f"/api/webhook/{wid}"))
        self.assertEqual(data["webhook"]["voice_channel_name"], "雑談")

        # 一覧にはトークンを含めない
        res = await self.client.get(f"/api/webhooks?guild_id={GUILD_ID}", cookies=cookies)
        listing = await res.json()
        self.assertEqual([h["webhook_id"] for h in listing["webhooks"]], [wid])
        self.assertNotIn(token, str(listing))

        res = await self.client.put(
            f"/api/webhooks/{wid}",
            json={"guild_id": str(GUILD_ID), "voice_channel_id": str(VC_ID), "name": "改名"},
            cookies=cookies,
        )
        self.assertEqual((await res.json())["webhook"]["name"], "改名")

        res = await self.client.post(f"/api/webhooks/{wid}/rotate", json={"guild_id": str(GUILD_ID)}, cookies=cookies)
        new_token = (await res.json())["token"]
        self.assertIsNone(await self.db.verify_guild_webhook(wid, token))
        self.assertIsNotNone(await self.db.verify_guild_webhook(wid, new_token))

        res = await self.client.delete(f"/api/webhooks/{wid}?guild_id={GUILD_ID}", cookies=cookies)
        self.assertEqual(res.status, 200)
        res = await self.client.delete(f"/api/webhooks/{wid}?guild_id={GUILD_ID}", cookies=cookies)
        self.assertEqual(res.status, 404)

    @unittest_run_loop
    async def test_per_guild_limit(self):
        self._fake_guild()
        for i in range(WebServer.WEBHOOK_MAX_PER_GUILD):
            await self.db.create_guild_webhook(GUILD_ID, VC_ID, f"h{i}", "", 1)
        res = await self.client.post(
            "/api/webhooks", json={"guild_id": str(GUILD_ID), "voice_channel_id": str(VC_ID)}, cookies=self._cookie()
        )
        self.assertEqual(res.status, 400)


class TestEnqueueWebhookMessage(unittest.IsolatedAsyncioTestCase):
    def _make_cog(self):
        config = MagicMock()
        config.default_speaker = "nanami"
        config.default_pitch = "+0Hz"
        config.default_speed = 1.0
        config.max_text_length = 100
        config.gemini_api_key = ""
        config.gemini_model = "gemini-2.5-flash"
        config.voices = {"nanami": MagicMock(), "zunda": MagicMock()}
        db = MagicMock()
        db.get_guild_settings = AsyncMock(return_value={"default_speaker": "zunda", "speculative_timeout_seconds": 1.5})
        db.get_dictionary_words = AsyncMock(return_value=[("テスト", "てすと")])
        db.get_ng_words = AsyncMock(return_value=["秘密"])
        cog = VCHandlerCog(MagicMock(), config, db, MagicMock(), MagicMock())
        guild = MagicMock()
        guild.id = GUILD_ID
        guild.name = "G"
        vc = MagicMock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        guild.voice_client = vc
        state = cog.get_guild_state(GUILD_ID)
        self.dummy = asyncio.get_running_loop().create_future()
        state.play_task = self.dummy  # 再生ループを起動させない
        return cog, guild, state, vc

    async def asyncTearDown(self):
        if getattr(self, "dummy", None):
            self.dummy.cancel()

    async def test_not_connected(self):
        cog, guild, state, _ = self._make_cog()
        guild.voice_client = None
        self.assertEqual(await cog.enqueue_webhook_message(guild, "テスト"), "not_connected")
        self.assertTrue(state.queue.empty())

    async def test_queued_with_dictionary_and_default_speaker(self):
        cog, guild, state, _ = self._make_cog()
        result = await cog.enqueue_webhook_message(guild, "テスト", speaker_id="", source_name="速報")
        self.assertEqual(result, "queued")
        item = await state.queue.get()
        self.assertIn("てすと", item.text)
        self.assertEqual(item.speaker_id, "zunda")  # サーバー既定の話者
        self.assertEqual(item.user_name, "Webhook: 速報")
        self.assertEqual(item.user_id, 0)

    async def test_explicit_speaker_and_unknown_speaker_fallback(self):
        cog, guild, state, _ = self._make_cog()
        await cog.enqueue_webhook_message(guild, "あ", speaker_id="nanami")
        self.assertEqual((await state.queue.get()).speaker_id, "nanami")
        await cog.enqueue_webhook_message(guild, "あ", speaker_id="gone")
        self.assertEqual((await state.queue.get()).speaker_id, "zunda")

    async def test_nothing_to_speak_after_ng_words(self):
        cog, guild, state, _ = self._make_cog()
        cog.text_cleaner.clean = MagicMock(return_value="  ")
        self.assertEqual(await cog.enqueue_webhook_message(guild, "秘密"), "nothing_to_speak")
        self.assertTrue(state.queue.empty())

    async def test_priority_interrupts_and_goes_first(self):
        cog, guild, state, vc = self._make_cog()
        await cog.enqueue_webhook_message(guild, "いち")
        vc.is_playing.return_value = True
        await cog.enqueue_webhook_message(guild, "緊急", priority=True)
        vc.stop.assert_called_once()
        self.assertTrue(state.abort_current_event.is_set())
        self.assertIn("緊急", (await state.queue.get()).text)


if __name__ == "__main__":
    unittest.main()
