import asyncio
import json
import unittest
from unittest.mock import MagicMock

import aiohttp

from src.config import AppConfig
from src.stt.dispatcher import SpeechDispatcher
from src.stt.hayamimi_client import HayamimiSession
from src.stt.log_preview import log_preview
from src.utils.gemini_tutor import DEFAULT_MODEL, FALLBACK_MODEL, GeminiTutorClient

SPOKEN = "明日の夜九時に駅前の店へ集合です"
_OK = {"candidates": [{"content": {"parts": [{"text": '{"reading": "ヨミ"}'}]}}]}


class _Response:
    def __init__(self, status):
        self.status = status

    async def __aenter__(self):
        if isinstance(self.status, Exception):
            raise self.status
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return _OK

    async def text(self):
        return "error"


class TestGeminiFallback(unittest.IsolatedAsyncioTestCase):
    async def _models_called(self, *statuses, model=""):
        client = GeminiTutorClient("dummy", model)
        session = MagicMock(closed=False)
        session.post.side_effect = [_Response(s) for s in statuses]
        client._session = session
        result = await client.infer_unknown_word("ttsbot")
        for call in session.post.call_args_list:
            self.assertNotIn("dummy", call.args[0])
        return result, [c.args[0].split("/models/")[1].split(":")[0] for c in session.post.call_args_list]

    def test_default_model(self):
        self.assertEqual(AppConfig().gemini_model, DEFAULT_MODEL)
        for name in ("", None, "gemini-2.5-flash", "models/gemini-2.5-flash", DEFAULT_MODEL):
            self.assertEqual(GeminiTutorClient("k", name).model, DEFAULT_MODEL)
        self.assertEqual(GeminiTutorClient("k", "gemini-3.5-flash").model, "gemini-3.5-flash")

    async def test_first_model_is_enough(self):
        result, models = await self._models_called(200)
        self.assertEqual((result["reading"], models), ("ヨミ", [DEFAULT_MODEL]))

    async def test_falls_back_when_model_is_unavailable(self):
        for failure in (429, 404, 500, 503, asyncio.TimeoutError()):
            with self.subTest(failure=failure):
                result, models = await self._models_called(failure, 200)
                self.assertEqual((result["reading"], models), ("ヨミ", [DEFAULT_MODEL, FALLBACK_MODEL]))

    async def test_gives_up_after_fallback_and_on_bad_request(self):
        self.assertEqual(await self._models_called(429, 429), (None, [DEFAULT_MODEL, FALLBACK_MODEL]))
        self.assertEqual(await self._models_called(400), (None, [DEFAULT_MODEL]))
        self.assertEqual(await self._models_called(429, model=FALLBACK_MODEL), (None, [FALLBACK_MODEL]))


class TestSttLogPreview(unittest.IsolatedAsyncioTestCase):
    def test_preview(self):
        self.assertEqual(log_preview(SPOKEN), "明日の夜… (16文字)")
        self.assertEqual(log_preview("はい"), "はい (2文字)")
        self.assertEqual(log_preview(None), " (0文字)")

    async def test_transcripts_and_translations_are_shortened_in_logs(self):
        received = []
        dispatcher = SpeechDispatcher(bot=MagicMock(), text_channel_id=None)
        dispatcher.set_transcript_hook(lambda uid, text, ts: received.append(text))
        session = HayamimiSession(user_id=1, user_name="U", gateway_url="ws://example.com/ws/stream",
                                  on_transcript=dispatcher.on_transcript)
        messages = [json.dumps({"type": t, "text": SPOKEN, "lang": "ja", "seq": 1, "is_final": True})
                    for t in ("transcript", "translation")] + [SPOKEN]
        frames = [MagicMock(type=aiohttp.WSMsgType.TEXT, data=m) for m in messages]
        frames.append(MagicMock(type=aiohttp.WSMsgType.CLOSED))
        session._ws = MagicMock(closed=False)

        async def _receive():
            await asyncio.sleep(0)
            return frames.pop(0)

        session._ws.receive = _receive
        with self.assertLogs("src.stt", "DEBUG") as logs:
            await session._recv_loop()
            await asyncio.sleep(0.01)
        shown = [line for line in logs.output if "明日の夜" in line]
        self.assertEqual(len(shown), 4, logs.output)
        self.assertFalse([line for line in logs.output if "九時" in line])
        self.assertEqual(received, [SPOKEN])
