"""ボイスクローン音声データの暗号化ストレージ管理・完全削除ヘルパー。"""

from __future__ import annotations

import logging
import os
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, Union

from src.utils.voice_clone_crypto import (
    VoiceCloneCrypto,
    resolve_user_storage_dir,
    validate_user_relative_file,
)

logger = logging.getLogger(__name__)


def save_encrypted_audio_blob(
    crypto: VoiceCloneCrypto,
    data_dir: Union[str, Path],
    user_id: int,
    dek: bytes,
    purpose: str,
    filename: str,
    raw_bytes: bytes,
) -> str:
    """音声バイナリをユーザー DEK で暗号化し、`voice_clone/u{user_id}/` 配下へ原子的に保存する。

    戻り値: ユーザーディレクトリからの相対パス (DB 保存用)
    """
    target_path = validate_user_relative_file(data_dir, user_id, filename)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    encrypted = crypto.encrypt_user_blob(raw_bytes, dek, user_id, purpose=purpose)

    tmp_path = target_path.with_suffix(f"{target_path.suffix}.tmp.{uuid.uuid4().hex[:8]}")
    try:
        with open(tmp_path, "wb") as f:
            f.write(encrypted)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        tmp_path.replace(target_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return filename


def load_encrypted_audio_blob(
    crypto: VoiceCloneCrypto,
    data_dir: Union[str, Path],
    user_id: int,
    dek: bytes,
    purpose: str,
    rel_path: str,
) -> bytes:
    """暗号化保存された音声バイナリを読み込み・復号する。"""
    target_path = validate_user_relative_file(data_dir, user_id, rel_path)
    encrypted = target_path.read_bytes()
    return crypto.decrypt_user_blob(encrypted, dek, user_id, purpose=purpose)


async def set_laugh_enabled(db: Any, data_dir: Union[str, Path], user_id: int, enabled: bool) -> int:
    """笑い声機能を切り替える。OFF のときは収集済みの笑い声も削除し、削除件数を返す。"""
    uid = int(user_id)
    await db.update_voice_clone_profile_state(uid, laugh_enabled=bool(enabled))
    removed = 0
    if not enabled:
        for row in await db.list_voice_clone_samples(uid):
            if str(row.get("source_type") or "") != "laugh":
                continue
            await db.delete_voice_clone_sample(uid, int(row["id"]))
            try:
                validate_user_relative_file(data_dir, uid, str(row["rel_path"])).unlink(missing_ok=True)
            except Exception as e:
                logger.warning(f"[VoiceClone] Failed to delete laugh sample file for user {uid}: {e}")
            removed += 1
    return removed


async def purge_user_voice_clone_all(
    db: Any,
    cache_manager: Any,
    data_dir: Union[str, Path],
    user_id: int,
    fallback_speaker: str = "nanami",
) -> Dict[str, Any]:
    """ユーザーのボイスクローン関連データを DB・暗号化ファイル・専用キャッシュから冪等に完全削除する。

    手順順序:
    1. DB 側で DEK を先に破棄し、epoch をインクリメントして話者設定を既定話者へリセット (暗号学的消去＋競合遮断)
    2. `data/voice_clone/u{user_id}` を物理削除
    3. `cache_voice_clone/u{user_id}` を物理削除
    """
    uid = int(user_id)
    db_result: Dict[str, Any] = {}
    if db is not None and hasattr(db, "revoke_and_purge_voice_clone_db"):
        db_result = await db.revoke_and_purge_voice_clone_db(uid, fallback_speaker=fallback_speaker)

    removed_storage = False
    try:
        user_dir = resolve_user_storage_dir(data_dir, uid)
        if user_dir.exists():
            shutil.rmtree(user_dir, ignore_errors=False)
            removed_storage = True
    except Exception as e:
        logger.warning(f"[VoiceClone] Failed to purge storage dir for user {uid}: {e}")

    removed_cache_files = 0
    if cache_manager is not None and hasattr(cache_manager, "purge_clone_user"):
        try:
            removed_cache_files = await cache_manager.purge_clone_user(uid)
        except Exception as e:
            logger.warning(f"[VoiceClone] Failed to purge clone cache for user {uid}: {e}")

    logger.info(
        f"🧹 [VoiceClone] Purged all data for user {uid}: "
        f"epoch={db_result.get('epoch')}, storage_removed={removed_storage}, cache_removed={removed_cache_files}"
    )
    return {
        "user_id": uid,
        "db": db_result,
        "storage_removed": removed_storage,
        "cache_removed": removed_cache_files,
    }
