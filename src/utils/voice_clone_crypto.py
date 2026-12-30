"""ボイスクローン TTS 用の名前空間判定・パス境界検証・暗号化ユーティリティ。

セキュリティ原則:
- KEK (Key Encryption Key) は環境変数 `VOICE_CLONE_DATA_KEY` のみから導出する。
- DB 保存・ハードコード固定文字列フォールバックは一切行わない。
- 未設定または強度不足 (< 32文字) の場合は `is_enabled() == False` として安全側に無効化する。
- ユーザーごとに独立した 256-bit DEK を生成・ラップし、削除時は DEK を破棄する (暗号学的消去)。
- 音声バイナリおよび ECAPA 話者埋め込みはすべて AES-256-GCM + AAD (`purpose:v1:user_id`) で保護する。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
from pathlib import Path
from typing import Any, List, Optional, Sequence, Union

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

CLONE_SPEAKER_PREFIX = "clone:"
CLONE_PROVIDER = "voice_clone"
CLONE_STORAGE_DIRNAME = "voice_clone"

_DEK_WRAP_PREFIX = "vcdek:v1:"
_EMBEDDING_PREFIX = "vcemb:v1:"
_TRANSCRIPT_PREFIX = "vctxt:v1:"
_BLOB_MAGIC = b"VCBLOB01"
_NONCE_LEN = 12
_KEY_LEN = 32
_KEK_SALT = b"ttsbot-voice-clone-kek-v1"
_KEK_INFO = b"voice-clone-kek"

# カスタム音声に割り当てる仮想の所有者 ID 帯。Discord の ID は作成時刻から作られ、
# この範囲はサービス開始前 (2015-01-01 の最初の 1 時間) に当たるため、実在ユーザーと重ならない。
_CUSTOM_VOICE_ID_MIN = 9_000_000_000_000
_CUSTOM_VOICE_ID_MAX = 10_000_000_000_000

_RE_CLONE_OWNER = re.compile(r"^clone:([1-9][0-9]{0,20})$")
_RE_HEX_64 = re.compile(r"^[0-9a-fA-F]{64}$")
_RE_PURPOSE = re.compile(r"^[a-z0-9_]{1,40}$")
_RE_SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")


class VoiceCloneCryptoError(Exception):
    """ボイスクローン暗号化・復号・鍵管理エラー。"""


def is_clone_speaker_id(speaker_id: Any) -> bool:
    """話者 ID がボイスクローン名前空間 (`clone:`) に属するか判定する。"""
    if not isinstance(speaker_id, str):
        return False
    return speaker_id.strip().lower().startswith(CLONE_SPEAKER_PREFIX)


def parse_clone_owner_id(speaker_id: Any) -> Optional[int]:
    """`clone:<正の整数>` から所有者 user_id を厳密に抽出する。不正形式は None。"""
    if not isinstance(speaker_id, str):
        return None
    m = _RE_CLONE_OWNER.match(speaker_id)
    if not m:
        return None
    try:
        uid = int(m.group(1))
        return uid if uid > 0 else None
    except ValueError:
        return None


def make_clone_speaker_id(user_id: int) -> str:
    """正の整数 user_id から正規のクローン話者 ID を生成する。"""
    uid = _require_positive_user_id(user_id)
    return f"{CLONE_SPEAKER_PREFIX}{uid}"


def is_custom_voice_id(owner_id: Any) -> bool:
    """所有者 ID が、管理者登録のカスタム音声に割り当てた仮想 ID か判定する。"""
    if isinstance(owner_id, bool):
        return False
    try:
        return _CUSTOM_VOICE_ID_MIN <= int(owner_id) < _CUSTOM_VOICE_ID_MAX
    except (TypeError, ValueError):
        return False


def new_custom_voice_id() -> int:
    """推測・再利用されないよう乱数で仮想 ID を発行する。"""
    return _CUSTOM_VOICE_ID_MIN + secrets.randbelow(_CUSTOM_VOICE_ID_MAX - _CUSTOM_VOICE_ID_MIN)


def is_clone_owner(speaker_id: Any, user_id: Any) -> bool:
    """`speaker_id` が厳密に `user_id` 本人のクローン話者であるか判定する。"""
    owner_id = parse_clone_owner_id(speaker_id)
    if owner_id is None:
        return False
    if isinstance(user_id, bool):
        return False
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    return uid > 0 and owner_id == uid


def derive_voice_clone_node_secret(master_secret: str, node_id: str) -> str:
    """マスタ専用シークレットと node_id から Worker ノード別の推論認証鍵を HMAC-SHA256 導出する。"""
    ms = str(master_secret or "").strip()
    nid = str(node_id or "").strip()
    if not ms or not nid:
        return ""
    msg = f"vc-node-secret:v1:{nid}".encode("utf-8")
    return hmac.new(ms.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _require_positive_user_id(user_id: Any) -> int:
    if isinstance(user_id, bool):
        raise ValueError("Invalid user_id")
    try:
        uid = int(user_id)
    except (TypeError, ValueError) as e:
        raise ValueError("Invalid user_id") from e
    if uid <= 0:
        raise ValueError("user_id must be a positive integer")
    return uid


def _require_purpose(purpose: str) -> str:
    if not isinstance(purpose, str) or not _RE_PURPOSE.match(purpose):
        raise VoiceCloneCryptoError("Invalid encryption purpose")
    return purpose


def _derive_kek(raw: str) -> Optional[bytes]:
    """`VOICE_CLONE_DATA_KEY` から 32 バイト KEK を導出する。空・短鍵は None。"""
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None

    # 64桁 hex (ちょうど 32 bytes)
    if _RE_HEX_64.match(val):
        try:
            key = bytes.fromhex(val)
            if len(key) == _KEY_LEN:
                return key
        except ValueError:
            return None

    # 標準/URL-safe Base64 がちょうど 32 bytes を表す場合
    if len(val) >= 43:
        for decoder in (base64.urlsafe_b64decode, base64.b64decode):
            try:
                padded = val + "=" * ((4 - len(val) % 4) % 4)
                decoded = decoder(padded.encode("ascii"))
                if len(decoded) == _KEY_LEN:
                    return decoded
            except (binascii.Error, ValueError, UnicodeEncodeError):
                continue

    # 32文字以上のパスフレーズ文字列から HKDF-SHA256 導出
    if len(val) < 32:
        return None

    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_LEN,
        salt=_KEK_SALT,
        info=_KEK_INFO,
    )
    return hkdf.derive(val.encode("utf-8"))


def resolve_kek_file_path(data_dir: Optional[Union[str, Path]] = None) -> Path:
    """ローカル専用 KEK ファイルの保存先を解決 (DB 非保存・HA 非同期・0600)。"""
    override = os.getenv(VoiceCloneCrypto.ENV_KEY_FILE_NAME, "").strip()
    if override:
        return Path(override)
    if data_dir is not None:
        return Path(data_dir) / CLONE_STORAGE_DIRNAME / VoiceCloneCrypto.KEK_FILENAME
    db_env = os.getenv("TTSBOT_LOCAL_DB_PATH", "").strip()
    if db_env:
        return Path(db_env).parent / CLONE_STORAGE_DIRNAME / VoiceCloneCrypto.KEK_FILENAME
    return Path("data") / CLONE_STORAGE_DIRNAME / VoiceCloneCrypto.KEK_FILENAME


def _iter_local_kek_candidates(data_dir: Optional[Union[str, Path]] = None) -> List[Path]:
    cands: List[Path] = []
    override = os.getenv(VoiceCloneCrypto.ENV_KEY_FILE_NAME, "").strip()
    if override:
        cands.append(Path(override))
    if data_dir is not None:
        cands.append(Path(data_dir) / CLONE_STORAGE_DIRNAME / VoiceCloneCrypto.KEK_FILENAME)
    db_env = os.getenv("TTSBOT_LOCAL_DB_PATH", "").strip()
    if db_env:
        cands.append(Path(db_env).parent / CLONE_STORAGE_DIRNAME / VoiceCloneCrypto.KEK_FILENAME)
    cands.append(Path("data") / CLONE_STORAGE_DIRNAME / VoiceCloneCrypto.KEK_FILENAME)
    cands.append(Path("/app/data") / CLONE_STORAGE_DIRNAME / VoiceCloneCrypto.KEK_FILENAME)
    seen = set()
    uniq: List[Path] = []
    for p in cands:
        key = str(p)
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def provision_local_kek(data_dir: Union[str, Path], overwrite: bool = False) -> Path:
    """ローカル専用 256-bit KEK を原子的生成し chmod 0600 で保存する (鍵文字列は返却・ログ出力しない)。"""
    target = resolve_kek_file_path(data_dir=data_dir)
    if target.exists() and not overwrite:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.tmp.{secrets.token_hex(4)}")
    key_hex = secrets.token_hex(32)
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(key_hex + "\n")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return target


def remove_local_kek(data_dir: Union[str, Path]) -> bool:
    """ローカル専用 KEK ファイルを安全削除する。"""
    target = resolve_kek_file_path(data_dir=data_dir)
    if not target.exists():
        return False
    target.unlink(missing_ok=True)
    return True


def resolve_user_storage_dir(base_data_dir: Union[str, Path], user_id: int) -> Path:
    """`{base_data_dir}/voice_clone/u{user_id}` を境界検証付きで解決する。"""
    uid = _require_positive_user_id(user_id)
    root = (Path(base_data_dir).resolve() / CLONE_STORAGE_DIRNAME).resolve()
    target = (root / f"u{uid}").resolve()
    root_prefix = str(root) + os.sep
    if not str(target).startswith(root_prefix):
        raise ValueError("Resolved user storage path escapes voice_clone root")
    return target


def validate_user_relative_file(
    base_data_dir: Union[str, Path],
    user_id: int,
    rel_path: str,
) -> Path:
    """ユーザー専用ストレージ内の相対パスを厳密に境界検証して絶対パスを返す。"""
    if not isinstance(rel_path, str) or not rel_path or "\\" in rel_path or "\x00" in rel_path:
        raise ValueError("Invalid relative file path")
    if rel_path.startswith("/") or ".." in rel_path.split("/"):
        raise ValueError("Path traversal detected")

    user_dir = resolve_user_storage_dir(base_data_dir, user_id)
    # 末尾要素のファイル名制約チェック
    parts = [p for p in rel_path.split("/") if p]
    if not parts or any(not _RE_SAFE_FILENAME.match(p) for p in parts):
        raise ValueError("Unsafe filename component")

    target = (user_dir / Path(*parts)).resolve()
    user_prefix = str(user_dir) + os.sep
    if not str(target).startswith(user_prefix):
        raise ValueError("Resolved file path escapes user storage directory")
    return target


class VoiceCloneCrypto:
    """KEK (`VOICE_CLONE_DATA_KEY` または HA 非同期ローカル鍵ファイル `0600`) とユーザー別 DEK による暗号化マネージャー。"""

    ENV_KEY_NAME = "VOICE_CLONE_DATA_KEY"
    ENV_KEY_FILE_NAME = "VOICE_CLONE_KEK_FILE"
    ENV_DISABLE_LOCAL_FILE = "VOICE_CLONE_DISABLE_LOCAL_KEY_FILE"
    KEK_FILENAME = ".master.kek"

    def __init__(self, master_key_raw: Optional[str] = None, data_dir: Optional[Union[str, Path]] = None):
        self.key_source: str = "none"
        if master_key_raw is not None:
            self._kek: Optional[bytes] = _derive_kek(master_key_raw)
            if self._kek is not None:
                self.key_source = "explicit"
            return

        env_raw = os.getenv(self.ENV_KEY_NAME, "")
        env_kek = _derive_kek(env_raw)
        if env_kek is not None:
            self._kek = env_kek
            self.key_source = "env"
            return

        if os.getenv(self.ENV_DISABLE_LOCAL_FILE, "").strip() == "1":
            self._kek = None
            return

        for candidate in _iter_local_kek_candidates(data_dir):
            try:
                if candidate.is_file():
                    raw_file = candidate.read_text(encoding="utf-8").strip()
                    file_kek = _derive_kek(raw_file)
                    if file_kek is not None:
                        self._kek = file_kek
                        self.key_source = "local_file"
                        return
            except OSError:
                continue

        self._kek = None

    def is_enabled(self) -> bool:
        """有効な `VOICE_CLONE_DATA_KEY` が供給されているか。"""
        return self._kek is not None

    def _require_kek(self) -> bytes:
        if self._kek is None:
            raise VoiceCloneCryptoError(
                "VOICE_CLONE_DATA_KEY is not configured or too short (minimum 32 characters)"
            )
        return self._kek

    @staticmethod
    def generate_user_dek() -> bytes:
        """ユーザー専用の 256-bit データ暗号鍵 (DEK) を生成する。"""
        return os.urandom(_KEY_LEN)

    def wrap_dek(self, dek: bytes, user_id: int) -> str:
        """ユーザー DEK を KEK + AES-256-GCM (AAD=user_id) でラップする。"""
        kek = self._require_kek()
        uid = _require_positive_user_id(user_id)
        if not isinstance(dek, (bytes, bytearray)) or len(dek) != _KEY_LEN:
            raise VoiceCloneCryptoError("DEK must be exactly 32 bytes")
        nonce = os.urandom(_NONCE_LEN)
        aad = f"dek:v1:{uid}".encode("ascii")
        ct = AESGCM(kek).encrypt(nonce, bytes(dek), aad)
        encoded = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
        return f"{_DEK_WRAP_PREFIX}{encoded}"

    def unwrap_dek(self, wrapped_dek: str, user_id: int) -> bytes:
        """ラップ済み DEK を検証・復号する。鍵不一致や別ユーザーIDは例外。"""
        kek = self._require_kek()
        uid = _require_positive_user_id(user_id)
        if not isinstance(wrapped_dek, str) or not wrapped_dek.startswith(_DEK_WRAP_PREFIX):
            raise VoiceCloneCryptoError("Invalid wrapped DEK format")
        try:
            raw = base64.urlsafe_b64decode(wrapped_dek[len(_DEK_WRAP_PREFIX):].encode("ascii"))
        except Exception as e:
            raise VoiceCloneCryptoError("Malformed wrapped DEK encoding") from e
        if len(raw) <= _NONCE_LEN + 16:
            raise VoiceCloneCryptoError("Malformed wrapped DEK length")
        nonce = raw[:_NONCE_LEN]
        ct = raw[_NONCE_LEN:]
        aad = f"dek:v1:{uid}".encode("ascii")
        try:
            dek = AESGCM(kek).decrypt(nonce, ct, aad)
        except Exception as e:
            raise VoiceCloneCryptoError("Failed to unwrap DEK") from e
        if len(dek) != _KEY_LEN:
            raise VoiceCloneCryptoError("Unwrapped DEK has unexpected length")
        return dek

    @staticmethod
    def encrypt_user_blob(plaintext: bytes, dek: bytes, user_id: int, purpose: str) -> bytes:
        """任意のバイナリ (参照音声・収集音声等) をユーザー DEK で暗号化する。"""
        uid = _require_positive_user_id(user_id)
        purp = _require_purpose(purpose)
        if not isinstance(dek, (bytes, bytearray)) or len(dek) != _KEY_LEN:
            raise VoiceCloneCryptoError("DEK must be exactly 32 bytes")
        if not isinstance(plaintext, (bytes, bytearray)):
            raise VoiceCloneCryptoError("Plaintext must be bytes")
        nonce = os.urandom(_NONCE_LEN)
        aad = f"{purp}:v1:{uid}".encode("ascii")
        ct = AESGCM(bytes(dek)).encrypt(nonce, bytes(plaintext), aad)
        return _BLOB_MAGIC + nonce + ct

    @staticmethod
    def decrypt_user_blob(blob: bytes, dek: bytes, user_id: int, purpose: str) -> bytes:
        """ユーザー DEK で暗号化されたバイナリを検証・復号する。"""
        uid = _require_positive_user_id(user_id)
        purp = _require_purpose(purpose)
        if not isinstance(dek, (bytes, bytearray)) or len(dek) != _KEY_LEN:
            raise VoiceCloneCryptoError("DEK must be exactly 32 bytes")
        min_len = len(_BLOB_MAGIC) + _NONCE_LEN + 16
        if not isinstance(blob, (bytes, bytearray)) or len(blob) <= min_len:
            raise VoiceCloneCryptoError("Malformed encrypted blob")
        data = bytes(blob)
        if not data.startswith(_BLOB_MAGIC):
            raise VoiceCloneCryptoError("Invalid encrypted blob header")
        nonce_start = len(_BLOB_MAGIC)
        nonce = data[nonce_start:nonce_start + _NONCE_LEN]
        ct = data[nonce_start + _NONCE_LEN:]
        aad = f"{purp}:v1:{uid}".encode("ascii")
        try:
            return AESGCM(bytes(dek)).decrypt(nonce, ct, aad)
        except Exception as e:
            raise VoiceCloneCryptoError("Failed to decrypt user blob") from e

    @classmethod
    def encrypt_embedding(cls, vec: Sequence[float], dek: bytes, user_id: int) -> str:
        """ECAPA 話者埋め込みベクトルを暗号化して Base64 文字列で返す。"""
        cleaned = [float(x) for x in vec]
        raw_json = json.dumps(cleaned, separators=(",", ":")).encode("utf-8")
        blob = cls.encrypt_user_blob(raw_json, dek, user_id, purpose="ecapa_embedding")
        return f"{_EMBEDDING_PREFIX}{base64.urlsafe_b64encode(blob).decode('ascii')}"

    @classmethod
    def decrypt_embedding(cls, enc_str: str, dek: bytes, user_id: int) -> List[float]:
        """暗号化された ECAPA 話者埋め込みベクトルを復号する。"""
        if not isinstance(enc_str, str) or not enc_str.startswith(_EMBEDDING_PREFIX):
            raise VoiceCloneCryptoError("Invalid encrypted embedding format")
        try:
            blob = base64.urlsafe_b64decode(enc_str[len(_EMBEDDING_PREFIX):].encode("ascii"))
        except Exception as e:
            raise VoiceCloneCryptoError("Malformed encrypted embedding encoding") from e
        raw_json = cls.decrypt_user_blob(blob, dek, user_id, purpose="ecapa_embedding")
        try:
            data = json.loads(raw_json.decode("utf-8"))
        except Exception as e:
            raise VoiceCloneCryptoError("Malformed decrypted embedding JSON") from e
        if not isinstance(data, list):
            raise VoiceCloneCryptoError("Decrypted embedding must be a list")
        return [float(x) for x in data]

    @classmethod
    def encrypt_transcript(cls, text: str, dek: bytes, user_id: int) -> str:
        """Hayamimi 確定字幕を DEK で暗号化して Base64 文字列で返す (空文字は空文字)。"""
        cleaned = str(text or "").strip()[:300]
        if not cleaned:
            return ""
        raw_bytes = cleaned.encode("utf-8")
        blob = cls.encrypt_user_blob(raw_bytes, dek, user_id, purpose="sample_transcript")
        return f"{_TRANSCRIPT_PREFIX}{base64.urlsafe_b64encode(blob).decode('ascii')}"

    @classmethod
    def decrypt_transcript(cls, enc_str: str, dek: bytes, user_id: int) -> str:
        """暗号化された Hayamimi 確定字幕を復号する (失敗・不正形式時は空文字)。"""
        if not isinstance(enc_str, str) or not enc_str.startswith(_TRANSCRIPT_PREFIX):
            return ""
        try:
            blob = base64.urlsafe_b64decode(enc_str[len(_TRANSCRIPT_PREFIX):].encode("ascii"))
            raw_bytes = cls.decrypt_user_blob(blob, dek, user_id, purpose="sample_transcript")
            return raw_bytes.decode("utf-8").strip()
        except Exception:
            return ""
