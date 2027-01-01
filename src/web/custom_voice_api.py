"""カスタム音声 (管理者登録の音声ファイルの声) の WebUI 用 API。`WebServer` に混ぜて使う。"""

from __future__ import annotations

import logging
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aiohttp import web

from src.tts.emotion import CURRENT_MOOD, TENSION_LABELS, normalize_tension, resolve_mood
from src.tts.manager import get_audio_with_meta
from src.tts.node_pool import background_synthesis
from src.tts.voice_clone_client import VOICE_CLONE_STARTING_MESSAGE
from src.utils import custom_voice as cv
from src.utils import denoise
from src.utils.voice_clone_crypto import CLONE_PROVIDER, make_clone_speaker_id

logger = logging.getLogger(__name__)

PREVIEW_TEXT = "こんにちは！これはテスト読み上げです。"
_NO_STORE = {"Cache-Control": "no-store"}
_RE_PROGRESS_ID = re.compile(r"[A-Za-z0-9-]{8,64}")

# 取り込み中の進み具合: (利用者 ID, 画面が決めた番号) → 表示する内容。取り込みが終わると消す
_import_progress: Dict[Tuple[int, str], Dict[str, Any]] = {}


def _error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status, headers=_NO_STORE)


class CustomVoiceApiMixin:
    """登録・試聴・掲載・削除はサーバー管理者だけ、機能全体の ON/OFF は Bot 管理者だけが行える。"""

    def _register_custom_voice_routes(self, router: Any) -> None:
        router.add_get("/api/custom_voices", self.api_list_custom_voices)
        router.add_post("/api/custom_voices", self.api_upload_custom_voice)
        router.add_post("/api/custom_voices/youtube", self.api_import_custom_voice_youtube)
        router.add_get("/api/custom_voices/youtube/progress", self.api_custom_voice_youtube_progress)
        router.add_put("/api/custom_voices/{voice_id}", self.api_update_custom_voice)
        router.add_delete("/api/custom_voices/{voice_id}", self.api_delete_custom_voice)
        router.add_post("/api/custom_voices/{voice_id}/preview", self.api_preview_custom_voice)
        router.add_post("/api/custom_voices/{voice_id}/copy", self.api_copy_custom_voice)
        router.add_get("/api/admin/custom_voice/config", self.api_admin_get_custom_voice_config)
        router.add_post("/api/admin/custom_voice/config", self.api_admin_set_custom_voice_config)

    # --- 共通処理 ---

    async def _is_member_of_guild(self, user_id: int, guild_id: Any) -> bool:
        guild = self.bot.get_guild(int(guild_id)) if self.bot and guild_id else None
        return guild is not None and await self._get_or_fetch_member(guild, int(user_id)) is not None

    async def _custom_voice_choices(self, user_id: int, guild_id: Any) -> List[Dict[str, Any]]:
        """話者リストに載せる項目。サーバーのメンバーにだけ見せる。"""
        try:
            gid = int(guild_id or 0)
        except (TypeError, ValueError):
            return []
        if gid <= 0 or not self._get_vc_crypto().is_enabled() or not await self._is_member_of_guild(user_id, gid):
            return []
        return [
            {
                "id": make_clone_speaker_id(int(v["id"])),
                "name": f"{v['name']} (カスタム・合成音声)",
                "gender": "custom",
                "description": "このサーバーの管理者が登録したカスタム音声（合成音声）",
                "provider": CLONE_PROVIDER,
                "azure_voice": "",
                "google_voice": "",
                "style_id": None,
                "is_clone": True,
                "is_custom": True,
            }
            for v in await self.db.list_usable_custom_voices(gid)
        ]

    async def _require_custom_voice_admin(
        self, request: web.Request, guild_id: Optional[str] = None
    ) -> Tuple[Any, int]:
        guild, perms = await self._get_guild_and_perms(request, guild_id or request.query.get("guild_id"))
        if not perms["is_admin"]:
            raise web.HTTPForbidden(
                text='{"error": "カスタム音声を操作できるのはサーバー管理者だけです。"}', content_type="application/json"
            )
        return guild, int(self._require_auth(request).get("user_id") or 0)

    async def _custom_voice_in_guild(self, request: web.Request, guild: Any) -> Optional[Dict[str, Any]]:
        raw = request.match_info.get("voice_id", "")
        voice = await self.db.get_custom_voice(int(raw)) if raw.isascii() and raw.isdigit() and len(raw) < 19 else None
        return voice if voice and int(voice["guild_id"]) == int(guild.id) else None

    def _custom_voice_json(self, guild: Any, v: Dict[str, Any]) -> Dict[str, Any]:
        creator = guild.get_member(int(v["created_by"])) if v["created_by"] else None
        return {
            "id": str(v["id"]),
            "name": v["name"],
            "listed": bool(v["listed"]),
            "duration_sec": v["duration_sec"],
            "source_type": v["source_type"],
            "source_ref": v["source_ref"],
            "created_by": str(v["created_by"]),
            "created_by_name": creator.display_name if creator else "",
            "created_at": v["created_at"],
            "tension": normalize_tension(v.get("tension")),
        }

    async def _check_new_custom_voice(self, guild: Any, name: Any, rights_confirmed: bool) -> str:
        """重い処理の前に、登録できる状態かを確かめて整えた名前を返す。"""
        if not self._get_vc_crypto().is_enabled():
            raise cv.CustomVoiceError("ボイスクローンの暗号化キーが未設定です。Bot 管理者に連絡してください。")
        if not await cv.is_enabled(self.db):
            raise cv.CustomVoiceError("カスタム音声は OFF になっています。Bot 管理者に連絡してください。")
        if not rights_confirmed:
            raise cv.CustomVoiceError("声の本人の許可、または利用権があることの確認が必要です。")
        clean = cv.normalize_voice_name(name)
        voices = await self.db.list_custom_voices(guild.id)
        if len(voices) >= cv.MAX_VOICES_PER_GUILD:
            raise cv.CustomVoiceError(f"登録できるのは1サーバー{cv.MAX_VOICES_PER_GUILD}件までです。")
        if any(v["name"] == clean for v in voices):
            raise cv.CustomVoiceError("同じ名前のカスタム音声があります。別の名前にしてください。")
        return clean

    async def _save_new_custom_voice(
        self, guild: Any, user_id: int, name: str, wav: bytes, duration: float, source_type: str, source_ref: str
    ) -> web.Response:
        try:
            voice = await cv.register_custom_voice(
                self.db, self._get_vc_crypto(), self._get_vc_data_dir(),
                guild_id=guild.id, name=name, reference_wav=wav, duration_sec=duration,
                created_by=user_id, source_type=source_type, source_ref=source_ref,
            )
        except cv.CustomVoiceError:
            raise
        except ValueError:
            raise cv.CustomVoiceError("登録できませんでした。同じ名前があるか、登録数の上限に達しています。") from None
        logger.info(f"[CustomVoice] Registered voice {voice['id']} in guild {guild.id} by user {user_id} ({source_type})")
        return web.json_response({
            "success": True,
            "voice": self._custom_voice_json(guild, voice),
            "short": duration < cv.RECOMMENDED_SPEECH_SEC,
        })

    # --- サーバー管理者向け ---

    async def api_list_custom_voices(self, request: web.Request) -> web.Response:
        guild, _uid = await self._require_custom_voice_admin(request)
        enabled = await cv.is_enabled(self.db) and self._get_vc_crypto().is_enabled()
        return web.json_response({
            "enabled": enabled,
            "youtube_enabled": enabled and await cv.is_youtube_enabled(self.db),
            "denoise_available": denoise.available(),
            "max_voices": cv.MAX_VOICES_PER_GUILD,
            "tension_options": [{"id": k, "label": v} for k, v in TENSION_LABELS.items()],
            "voices": [self._custom_voice_json(guild, v) for v in await self.db.list_custom_voices(guild.id)],
        }, headers=_NO_STORE)

    async def api_upload_custom_voice(self, request: web.Request) -> web.Response:
        guild, uid = await self._require_custom_voice_admin(request)
        if not request.content_type.startswith("multipart/"):
            return _error("音声ファイルを選んでください。")
        fields: Dict[str, str] = {}
        filename = ""
        with tempfile.TemporaryDirectory(prefix="custom_voice_") as tmp:
            path = Path(tmp) / "input"
            try:
                name = ""
                reader = await request.multipart()
                while (part := await reader.next()) is not None:
                    if part.name in ("name", "rights_confirmed", "remove_noise"):
                        fields[part.name] = (await part.read_chunk(1024)).decode("utf-8", "replace")
                    elif part.name == "file" and not filename:
                        # 本文を受け取る前に確認し、不要な受信と変換を避ける
                        name = await self._check_new_custom_voice(
                            guild, fields.get("name"), fields.get("rights_confirmed") == "1"
                        )
                        filename = Path(part.filename or "audio").name[:100]
                        size = 0
                        with open(path, "wb") as f:
                            while chunk := await part.read_chunk(256 * 1024):
                                size += len(chunk)
                                if size > cv.MAX_UPLOAD_BYTES:
                                    raise cv.CustomVoiceError(
                                        f"ファイルは{cv.MAX_UPLOAD_BYTES // 1024 // 1024}MB以内にしてください。"
                                    )
                                f.write(chunk)
                if not filename:
                    raise cv.CustomVoiceError("音声ファイルを選んでください。")
                wav, duration = await cv.reference_from_file(path, remove_noise=fields.get("remove_noise") == "1")
                return await self._save_new_custom_voice(guild, uid, name, wav, duration, "upload", filename)
            except cv.CustomVoiceError as e:
                return _error(str(e))

    async def api_import_custom_voice_youtube(self, request: web.Request) -> web.Response:
        guild, uid = await self._require_custom_voice_admin(request)
        data = await self._json_object(request)
        progress_id = str(data.get("progress_id") or "")
        key = (uid, progress_id) if _RE_PROGRESS_ID.fullmatch(progress_id) else None

        def _report(stage: str, percent: Optional[int], attempt: int) -> None:
            if key:
                _import_progress[key] = {"stage": stage, "percent": percent, "attempt": attempt}

        try:
            name = await self._check_new_custom_voice(guild, data.get("name"), data.get("rights_confirmed") is True)
            if not await cv.is_youtube_enabled(self.db):
                raise cv.CustomVoiceError("YouTube からの取り込みは OFF になっています。Bot 管理者に連絡してください。")
            clip = cv.parse_youtube_clip(data.get("url"), data.get("start"), data.get("end"))
            wav, duration = await cv.reference_from_youtube(clip, _report, remove_noise=data.get("remove_noise") is True)
            return await self._save_new_custom_voice(guild, uid, name, wav, duration, "youtube", clip.source_ref)
        except cv.CustomVoiceError as e:
            return _error(str(e))
        finally:
            if key:
                _import_progress.pop(key, None)

    async def api_custom_voice_youtube_progress(self, request: web.Request) -> web.Response:
        """自分が始めた取り込みの進み具合。始まる前と終わった後は空を返す。"""
        uid = int(self._require_auth(request).get("user_id") or 0)
        return web.json_response(_import_progress.get((uid, request.query.get("id", "")), {}), headers=_NO_STORE)

    async def api_update_custom_voice(self, request: web.Request) -> web.Response:
        guild, uid = await self._require_custom_voice_admin(request)
        voice = await self._custom_voice_in_guild(request, guild)
        if voice is None:
            return _error("カスタム音声が見つかりません。", 404)
        data = await self._json_object(request)
        vid = int(voice["id"])
        tension, listed = data.get("tension"), data.get("listed")
        if tension is not None and (not isinstance(tension, str) or tension not in TENSION_LABELS):
            return _error("テンションの指定が正しくありません。")
        if listed is not None and not isinstance(listed, bool):
            return _error("掲載の指定が正しくありません。")
        reset_users = 0
        try:
            if "name" in data and not await self.db.rename_custom_voice(vid, cv.normalize_voice_name(data["name"])):
                raise cv.CustomVoiceError("同じ名前のカスタム音声があります。別の名前にしてください。")
        except cv.CustomVoiceError as e:
            return _error(str(e))
        if tension is not None:
            await self.db.update_voice_clone_profile_state(vid, tension=tension)
        if listed is not None and listed != bool(voice["listed"]):
            reset_users = await self.db.set_custom_voice_listed(
                vid, listed, fallback_speaker=self.config.default_speaker or "nanami"
            )
            logger.info(f"[CustomVoice] Voice {vid} listed={listed} in guild {guild.id} by user {uid}")
        updated = await self.db.get_custom_voice(vid)
        if updated is None:
            return _error("カスタム音声が見つかりません。", 404)
        return web.json_response(
            {"success": True, "voice": self._custom_voice_json(guild, updated), "reset_users": reset_users}
        )

    async def api_copy_custom_voice(self, request: web.Request) -> web.Response:
        """コピー元とコピー先の両方で、サーバー管理者であることを確かめる。"""
        guild, uid = await self._require_custom_voice_admin(request)
        voice = await self._custom_voice_in_guild(request, guild)
        if voice is None:
            return _error("カスタム音声が見つかりません。", 404)
        data = await self._json_object(request)
        # 不正な ID を渡すと権限確認が別のサーバーを選ぶことがあるため、先に形を確かめる
        target_id = str(data.get("target_guild_id") or "")
        if not (target_id.isascii() and target_id.isdigit() and int(target_id) > 0):
            return _error("コピー先のサーバーを選んでください。")
        if int(target_id) == int(guild.id):
            return _error("コピー先には別のサーバーを選んでください。")
        target, _uid = await self._require_custom_voice_admin(request, target_id)
        try:
            name = await self._check_new_custom_voice(
                target, data.get("name") or voice["name"], data.get("rights_confirmed") is True
            )
            copied = await cv.copy_custom_voice(
                self.db, self._get_vc_crypto(), self._get_vc_data_dir(), voice,
                guild_id=target.id, name=name, created_by=uid,
            )
        except cv.CustomVoiceError as e:
            return _error(str(e))
        except ValueError:
            return _error("コピーできませんでした。同じ名前があるか、登録数の上限に達しています。")
        logger.info(
            f"[CustomVoice] Copied voice {voice['id']} in guild {guild.id} to {copied['id']} in guild {target.id} by user {uid}"
        )
        return web.json_response({"success": True, "voice": self._custom_voice_json(target, copied)})

    async def api_delete_custom_voice(self, request: web.Request) -> web.Response:
        guild, uid = await self._require_custom_voice_admin(request)
        voice = await self._custom_voice_in_guild(request, guild)
        if voice is None:
            return _error("カスタム音声が見つかりません。", 404)
        await cv.delete_custom_voice(
            self.db, self.cache_manager, self._get_vc_data_dir(), int(voice["id"]),
            self.config.default_speaker or "nanami",
        )
        logger.info(f"[CustomVoice] Deleted voice {voice['id']} in guild {guild.id} by user {uid}")
        return web.json_response({"success": True})

    async def api_preview_custom_voice(self, request: web.Request) -> web.Response:
        """掲載前でも管理者が試聴できるよう、声の ID 自身を利用者として合成する。"""
        guild, _uid = await self._require_custom_voice_admin(request)
        voice = await self._custom_voice_in_guild(request, guild)
        if voice is None:
            return _error("カスタム音声が見つかりません。", 404)
        if not self._get_vc_crypto().is_enabled() or not await cv.is_enabled(self.db):
            return _error("カスタム音声は OFF になっています。")
        vid = int(voice["id"])
        token = CURRENT_MOOD.set(resolve_mood(voice, PREVIEW_TEXT))
        try:
            with background_synthesis():
                path, meta = await get_audio_with_meta(
                    self.tts_manager, user_id=vid, speaker_id=make_clone_speaker_id(vid), pitch="0%", speed=1.0, text=PREVIEW_TEXT
                )
            if meta.get("is_fallback") and self._is_voice_clone_starting():
                return _error(VOICE_CLONE_STARTING_MESSAGE, 503)
            return web.Response(
                body=Path(path).read_bytes(),
                content_type="audio/wav",
                headers={"X-TTS-Fallback": "1" if meta.get("is_fallback") else "0", **_NO_STORE},
            )
        except Exception as e:
            logger.error(f"[CustomVoice] Preview failed for voice {vid}: {e}", exc_info=True)
            return _error("試聴用の音声を作れませんでした。", 500)
        finally:
            CURRENT_MOOD.reset(token)

    # --- Bot 管理者向け ---

    async def _custom_voice_config_json(self) -> Dict[str, Any]:
        return {
            "enabled": await cv.is_enabled(self.db),
            "youtube_enabled": (await self.db.get_credential(cv.CRED_YOUTUBE_ENABLED)) == "1",
            "youtube_available": cv.youtube_import_available(),
        }

    async def api_admin_get_custom_voice_config(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        return web.json_response(await self._custom_voice_config_json(), headers=_NO_STORE)

    async def api_admin_set_custom_voice_config(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        data = await self._json_object(request)
        for field, key in (("enabled", cv.CRED_ENABLED), ("youtube_enabled", cv.CRED_YOUTUBE_ENABLED)):
            if isinstance(data.get(field), bool):
                await self.db.set_credential(key, "1" if data[field] else "0")
        return web.json_response({"success": True, **await self._custom_voice_config_json()})

    @staticmethod
    async def _json_object(request: web.Request) -> Dict[str, Any]:
        try:
            data = await request.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}
