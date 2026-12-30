"""ボイスクローン認可一元化モジュール (Phase 2: U2 折衷ポリシー対応)。

設計原則:
- 認可判定は**必ずキャッシュを通さない DB の値**で行う。
- 本人利用は `status == 'active'` + `wrapped_dek` + `epoch` 一致で許可。
- 他者利用（共有）はサーバー単位のみ:
  - owner の `active` + `wrapped_dek` + `share_consent_version` 必須
  - `guild_allowlist`: ギルド `voice_clone_allowlist_enabled=True`（既定 ON・管理者禁止可）
  - `guild_all`: ギルド `voice_clone_guild_all_enabled=True`（既定 OFF・管理者許可必須）
- 管理者登録のカスタム音声は、登録したサーバーの中で、公開中かつ機能 ON のときだけ許可。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from src.utils.voice_clone_crypto import is_clone_speaker_id, is_custom_voice_id, parse_clone_owner_id


@dataclass(frozen=True)
class CloneGrant:
    owner_id: int
    requester_id: int
    guild_id: Optional[int]
    epoch: int
    share_epoch: int
    is_owner: bool
    cloud_inference_allowed: bool
    is_custom: bool = False


async def authorize_clone_use(
    db: Any,
    speaker_id: Any,
    requester_id: Any,
    guild_id: Optional[Any] = None,
    expected_epoch: Optional[int] = None,
    expected_share_epoch: Optional[int] = None,
) -> Optional[CloneGrant]:
    """`clone:<owner_id>` に対する利用権限をキャッシュ非経由 DB 値で厳密検証する。"""
    if db is None or not is_clone_speaker_id(speaker_id):
        return None
    owner_id = parse_clone_owner_id(speaker_id)
    if owner_id is None:
        return None
    if requester_id is None or isinstance(requester_id, bool):
        return None
    try:
        req_uid = int(requester_id)
    except (TypeError, ValueError):
        return None
    if req_uid <= 0:
        return None

    gid: Optional[int] = None
    if guild_id is not None and not isinstance(guild_id, bool):
        try:
            g_val = int(guild_id)
            gid = g_val if g_val > 0 else None
        except (TypeError, ValueError):
            gid = None

    # キャッシュ非経由の最新認証レコード取得
    if hasattr(db, "get_voice_clone_auth_record"):
        rec = await db.get_voice_clone_auth_record(owner_id)
    elif hasattr(db, "is_voice_clone_active_for_epoch"):
        ok, ep = await db.is_voice_clone_active_for_epoch(owner_id, expected_epoch=expected_epoch)
        if not ok:
            return None
        if req_uid != owner_id:
            return None
        return CloneGrant(
            owner_id=owner_id,
            requester_id=req_uid,
            guild_id=gid,
            epoch=int(ep),
            share_epoch=1,
            is_owner=True,
            cloud_inference_allowed=False,
        )
    else:
        return None

    if not rec:
        return None
    if str(rec.get("status") or "") != "active" or not rec.get("wrapped_dek"):
        return None

    cur_epoch = int(rec.get("epoch") or 0)
    cur_share_epoch = int(rec.get("share_epoch") or 1)
    if expected_epoch is not None and cur_epoch != int(expected_epoch):
        return None

    # クラウド推論は、Bot 管理者の全体設定と声の持ち主の同意の両方がそろったときだけ使う
    cloud_ok = bool(rec.get("cloud_inference_allowed", 0)) and await db.is_voice_clone_cloud_enabled()

    # 本人利用
    if req_uid == owner_id:
        return CloneGrant(
            owner_id=owner_id,
            requester_id=req_uid,
            guild_id=gid,
            epoch=cur_epoch,
            share_epoch=cur_share_epoch,
            is_owner=True,
            cloud_inference_allowed=cloud_ok,
        )

    # 他者利用（サーバー単位限定・追加同意必須・share_epoch 一致必須）
    if gid is None:
        return None
    if not str(rec.get("share_consent_version") or "").strip():
        return None
    if expected_share_epoch is not None and cur_share_epoch != int(expected_share_epoch):
        return None
    if not hasattr(db, "check_voice_clone_share_grant"):
        return None

    allowed = await db.check_voice_clone_share_grant(owner_id, gid, req_uid)
    if not allowed:
        return None

    return CloneGrant(
        owner_id=owner_id,
        requester_id=req_uid,
        guild_id=gid,
        epoch=cur_epoch,
        share_epoch=cur_share_epoch,
        is_owner=False,
        cloud_inference_allowed=cloud_ok,
        is_custom=is_custom_voice_id(owner_id),
    )
