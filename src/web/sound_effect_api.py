"""効果音ワードの WebUI 用 API。`WebServer` に混ぜて使う。"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from aiohttp import web

from src.utils import sound_effects as sfx
from src.utils import sound_library
from src.utils.sound_effects import SoundEffectError
from src.utils.sound_library import SoundLibrary

logger = logging.getLogger(__name__)

_NO_STORE = {"Cache-Control": "no-store"}
# 変換が読み上げの処理を圧迫しないよう、同時に 1 件だけ動かす
_upload_lock = asyncio.Lock()


def _error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status, headers=_NO_STORE)


class SoundEffectApiMixin:
    """一覧と試聴はサーバーのメンバー、登録・変更・削除は NG ワードと同じく管理者と管理ロールが行える。"""

    def _register_sound_effect_routes(self, router: Any) -> None:
        router.add_get("/api/sound_effects", self.api_list_sound_effects)
        router.add_post("/api/sound_effects", self.api_upload_sound_effect)
        router.add_get("/api/sound_effects/library", self.api_sound_library)
        router.add_get("/api/sound_effects/library/audio", self.api_sound_library_audio)
        router.add_post("/api/sound_effects/library", self.api_add_library_sound)
        router.add_post("/api/sound_effects/library/recommended", self.api_add_recommended_sounds)
        router.add_put("/api/sound_effects/{effect_id}", self.api_update_sound_effect)
        router.add_delete("/api/sound_effects/{effect_id}", self.api_delete_sound_effect)
        router.add_get("/api/sound_effects/{effect_id}/audio", self.api_sound_effect_audio)

    async def _sound_effect_guild(self, request: web.Request, edit: bool = True) -> Tuple[Any, bool]:
        guild, perms = await self._get_guild_and_perms(request, request.query.get("guild_id"))
        can_edit = bool(perms["is_admin"] or perms["has_role"])
        if edit and not can_edit:
            raise web.HTTPForbidden(
                text='{"error": "効果音を変更できるのはサーバー管理者と管理ロールだけです。"}', content_type="application/json"
            )
        return guild, can_edit

    async def _find_sound_effect(self, request: web.Request, guild: Any) -> Optional[Dict[str, Any]]:
        raw = request.match_info.get("effect_id", "")
        return next((e for e in await self.db.list_sound_effects(guild.id) if str(e["id"]) == raw), None)

    async def _sound_effect_settings(
        self, guild: Any, data: Dict[str, Any], current: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """入力を検証し、保存できる形にそろえる。省略した項目は今の値を使う。"""
        current = current or {"id": 0, "words": [], "match_mode": sfx.MATCH_ANYWHERE, "volume": 100}
        mode = data.get("match_mode", current["match_mode"])
        if mode not in sfx.MATCH_MODES:
            raise SoundEffectError("鳴らす条件の指定が正しくありません。")
        try:
            volume = int(data.get("volume", current["volume"]))
        except (TypeError, ValueError, OverflowError):
            raise SoundEffectError("音量の指定が正しくありません。") from None
        words = sfx.normalize_words(data.get("words", current["words"]), mode)
        others = [e for e in await self.db.list_sound_effects(guild.id) if e["id"] != current["id"]]
        conflict = sfx.find_word_conflict(words, others)
        if conflict:
            raise SoundEffectError(f"「{conflict}」は、ほかの効果音に登録されています。")
        return {"words": words, "match_mode": mode, "volume": max(sfx.MIN_VOLUME, min(volume, sfx.MAX_VOLUME))}

    def _sound_effect_json(self, e: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(e["id"]),
            "words": e["words"],
            "match_mode": e["match_mode"],
            "volume": e["volume"],
            "enabled": bool(e["enabled"]),
            "duration_sec": round(e["duration_ms"] / 1000, 1),
            "available": sfx.effect_path(sfx.data_dir_of(self.config), e["id"]).is_file(),
        }

    async def api_list_sound_effects(self, request: web.Request) -> web.Response:
        guild, can_edit = await self._sound_effect_guild(request, edit=False)
        return web.json_response({
            "can_edit": can_edit,
            "max_effects": sfx.MAX_EFFECTS_PER_GUILD,
            "effects": [self._sound_effect_json(e) for e in await self.db.list_sound_effects(guild.id)],
        }, headers=_NO_STORE)

    async def api_upload_sound_effect(self, request: web.Request) -> web.Response:
        guild, _ = await self._sound_effect_guild(request)
        if not request.content_type.startswith("multipart/"):
            return _error("音声ファイルを選んでください。")
        fields: Dict[str, Any] = {}
        settings: Optional[Dict[str, Any]] = None
        with tempfile.TemporaryDirectory(prefix="sound_effect_") as tmp:
            path = Path(tmp) / "input"
            try:
                reader = await request.multipart()
                while (part := await reader.next()) is not None:
                    if part.name in ("words", "match_mode", "volume"):
                        fields[part.name] = (await part.read_chunk(4096)).decode("utf-8", "replace")
                    elif part.name == "file" and settings is None:
                        # 本文を受け取る前に確認し、不要な受信と変換を避ける
                        if len(await self.db.list_sound_effects(guild.id)) >= sfx.MAX_EFFECTS_PER_GUILD:
                            raise SoundEffectError(f"登録できるのは1サーバー{sfx.MAX_EFFECTS_PER_GUILD}件までです。")
                        settings = await self._sound_effect_settings(guild, fields)
                        size = 0
                        with open(path, "wb") as f:
                            while chunk := await part.read_chunk(256 * 1024):
                                size += len(chunk)
                                if size > sfx.MAX_UPLOAD_BYTES:
                                    raise SoundEffectError(
                                        f"ファイルは{sfx.MAX_UPLOAD_BYTES // 1024 // 1024}MB以内にしてください。"
                                    )
                                f.write(chunk)
                if settings is None:
                    raise SoundEffectError("音声ファイルを選んでください。")
                async with _upload_lock:
                    wav, duration_ms = await sfx.effect_from_file(path)
                    # 変換を待つ間に、同じ言葉が登録されていないか確かめる
                    settings = await self._sound_effect_settings(guild, settings)
                    effect_id = await self._save_sound_effect(request, guild, settings, wav, duration_ms)
            except SoundEffectError as e:
                return _error(str(e))
        logger.info(f"[SoundEffect] Registered effect {effect_id} in guild {guild.id} ({duration_ms}ms)")
        return web.json_response({"success": True, "id": str(effect_id)})

    async def _save_sound_effect(
        self, request: web.Request, guild: Any, settings: Dict[str, Any], wav: bytes, duration_ms: int
    ) -> int:
        return await sfx.store_effect(
            self.db, sfx.data_dir_of(self.config), guild.id, settings, wav, duration_ms, self._sound_effect_user(request)
        )

    def _sound_effect_user(self, request: web.Request) -> int:
        return int(self._require_auth(request).get("user_id") or 0)

    # --- 効果音ライブラリ ---

    def _get_sound_library(self) -> SoundLibrary:
        library = getattr(self, "_sound_library", None)
        if library is None:
            library = self._sound_library = SoundLibrary(sfx.data_dir_of(self.config))
        return library

    async def api_sound_library(self, request: web.Request) -> web.Response:
        await self._sound_effect_guild(request)
        try:
            sounds = await self._get_sound_library().listing()
        except SoundEffectError as e:
            return _error(str(e), 502)
        return web.json_response({
            "name": sound_library.NAME,
            "license": sound_library.LICENSE,
            "url": sound_library.PAGE_URL,
            "categories": sound_library.CATEGORIES,
            "sounds": sounds,
        }, headers=_NO_STORE)

    async def api_sound_library_audio(self, request: web.Request) -> web.Response:
        """登録したときと同じ音で試聴できるよう、変換後の音声を返す。"""
        await self._sound_effect_guild(request)
        try:
            async with _upload_lock:
                wav, _ = await self._get_sound_library().wav(request.query.get("sound_id"))
        except SoundEffectError as e:
            return _error(str(e))
        return web.Response(body=wav, content_type="audio/wav", headers=_NO_STORE)

    async def api_add_library_sound(self, request: web.Request) -> web.Response:
        guild, _ = await self._sound_effect_guild(request)
        data = await self._json_object(request)
        try:
            settings = await self._sound_effect_settings(guild, data)
            async with _upload_lock:
                wav, duration_ms = await self._get_sound_library().wav(data.get("sound_id"))
                settings = await self._sound_effect_settings(guild, settings)
                effect_id = await self._save_sound_effect(request, guild, settings, wav, duration_ms)
        except SoundEffectError as e:
            return _error(str(e))
        logger.info(f"[SoundEffect] Registered library sound as effect {effect_id} in guild {guild.id}")
        return web.json_response({"success": True, "id": str(effect_id)})

    async def api_add_recommended_sounds(self, request: web.Request) -> web.Response:
        guild, _ = await self._sound_effect_guild(request)
        try:
            async with _upload_lock:
                result = await sound_library.add_recommended(
                    self._get_sound_library(), self.db, sfx.data_dir_of(self.config), guild.id,
                    self._sound_effect_user(request),
                )
        except SoundEffectError as e:
            return _error(str(e), 502)
        logger.info(f"[SoundEffect] Added recommended sounds in guild {guild.id}: {result}")
        return web.json_response({"success": True, **result})

    async def api_update_sound_effect(self, request: web.Request) -> web.Response:
        guild, _ = await self._sound_effect_guild(request)
        effect = await self._find_sound_effect(request, guild)
        if effect is None:
            return _error("効果音が見つかりません。", 404)
        data = await self._json_object(request)
        enabled = data.get("enabled", bool(effect["enabled"]))
        if not isinstance(enabled, bool):
            return _error("有効・無効の指定が正しくありません。")
        try:
            settings = await self._sound_effect_settings(guild, data, effect)
        except SoundEffectError as e:
            return _error(str(e))
        await self.db.update_sound_effect(int(effect["id"]), enabled=enabled, **settings)
        return web.json_response({"success": True})

    async def api_delete_sound_effect(self, request: web.Request) -> web.Response:
        guild, _ = await self._sound_effect_guild(request)
        effect = await self._find_sound_effect(request, guild)
        if effect is None:
            return _error("効果音が見つかりません。", 404)
        await sfx.delete_effect(self.db, sfx.data_dir_of(self.config), int(effect["id"]))
        logger.info(f"[SoundEffect] Deleted effect {effect['id']} in guild {guild.id}")
        return web.json_response({"success": True})

    async def api_sound_effect_audio(self, request: web.Request) -> web.Response:
        guild, _ = await self._sound_effect_guild(request, edit=False)
        effect = await self._find_sound_effect(request, guild)
        path = sfx.effect_path(sfx.data_dir_of(self.config), effect["id"]) if effect else None
        if path is None or not path.is_file():
            return _error("効果音が見つかりません。", 404)
        return web.Response(body=path.read_bytes(), content_type="audio/wav", headers=_NO_STORE)
