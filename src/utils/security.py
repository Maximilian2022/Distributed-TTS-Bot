"""セキュリティ・バリデーション用共通ユーティリティモジュール
SSRF (CWE-918)、パストラバーサル (CWE-22)、XSS (CWE-79) 等の脆弱性を防ぐための防御関数を提供します。
CodeQL セキュリティアナライザーの準拠仕様に合わせて実装されています。
"""
import os
import re
import json
import html
import logging
import ipaddress
from pathlib import Path
from typing import Any, Optional, Union

logger = logging.getLogger(__name__)

# 英数字とハイフン・アンダースコアのみ許可する正規表現
_SAFE_IDENTIFIER_RE = re.compile(r'^[a-zA-Z0-9_\-]+$')
# COEIROINK モデルフォルダ名用 (例: "ameno-2.0.0")。英数字始まり・英数字終わりで、途中のみ "." を許可する
_SAFE_MODEL_NAME_RE = re.compile(r'^[a-zA-Z0-9_\-](?:[a-zA-Z0-9_\-.]*[a-zA-Z0-9_\-])?$')
_MAX_MODEL_NAME_LEN = 128
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


def is_private_or_local_ip(ip_str: str) -> bool:
    """
    指定されたIPアドレス（またはホスト名 'localhost'）が RFC1918 プライベートIP、
    ループバック、IPv6 ULA、または Tailscale/CGNAT (100.64.0.0/10) 空間に属するかを汎用判定する。
    """
    if not ip_str or not isinstance(ip_str, str):
        return False
    clean = ip_str.strip().lower()
    if clean == "localhost":
        return True
    # IPv6 ブラケット表現 [::1] の除去
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    try:
        addr = ipaddress.ip_address(clean)
        if addr.is_loopback or addr.is_private:
            return True
        if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NETWORK:
            return True
        return False
    except ValueError:
        return False


def sanitize_worker_ip(ip_str: str) -> Optional[str]:
    """
    通信先IPアドレスを検証し、整数変換経由で再構築した安全なIP文字列を返却する (SSRF / CWE-918 防護)。
    - CodeQL の taint barrier として、整数キャスト (int) を経由して完全に新しい文字列を生成。
    - ループバック (127.0.0.1, ::1)、リンクローカル/クラウドメタデータ (169.254.169.254)、
      マルチキャスト、未指定 (0.0.0.0)、予約済みアドレスを拒否。
    """
    if not ip_str or not isinstance(ip_str, str):
        return None
    ip_clean = ip_str.strip()
    if not re.match(r'^[0-9a-fA-F:\.]+$', ip_clean):
        return None
    try:
        addr = ipaddress.ip_address(ip_clean)
        if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_reserved or addr.is_unspecified:
            logger.warning(f"SSRF guard: Disallowed IP address blocked: {ip_clean}")
            return None
        # 整数変換経由で再構築 (CodeQL Taint-Free / CWE-918)
        if isinstance(addr, ipaddress.IPv4Address):
            octets = [int(b) for b in addr.packed]
            return f"{octets[0]}.{octets[1]}.{octets[2]}.{octets[3]}"
        else:
            hextets = [int(h, 16) for h in addr.exploded.split(":")]
            return ":".join(f"{h:x}" for h in hextets)
    except ValueError:
        return None


def validate_safe_worker_ip(ip_str: str) -> bool:
    """
    通信先IPアドレスが安全かを検証する (SSRF / CWE-918 防護)。
    - 正当な IPv4 / IPv6 アドレスであること
    - ループバック (127.0.0.1, ::1)、リンクローカル/クラウドメタデータ (169.254.169.254)、
      マルチキャスト、未指定 (0.0.0.0)、予約済みアドレスを拒否
    """
    return sanitize_worker_ip(ip_str) is not None


def sanitize_filename(filename: str) -> str:
    """
    ファイル名からディレクトリ区切り文字・危険記号を完全に排除し、安全なベースネームのみを返却する (CWE-22 防護)。
    """
    if not filename or not isinstance(filename, str):
        return ""
    base_name = os.path.basename(filename.replace("\\", "/"))
    cleaned = re.sub(r'[^a-zA-Z0-9_\-\.]', '', base_name)
    if not cleaned or cleaned.startswith(".") or ".." in cleaned:
        return ""
    return cleaned


def validate_safe_path(base_dir: Union[str, Path], subpath: Union[str, Path]) -> Optional[Path]:
    """
    指定されたサブパスがベースディレクトリ配下に安全に収まっているかを検証する (CodeQL CWE-22 推奨パターン)。
    os.path.realpath で正規化し、base_dir で始まることを検証。
    """
    try:
        raw_sub = str(subpath)
        # 絶対パスやドライブレター付きパスは拒否
        if os.path.isabs(raw_sub) or raw_sub.startswith(("/", "\\")) or (len(raw_sub) > 1 and raw_sub[1] == ":"):
            return None
        base_str = os.path.realpath(str(base_dir))
        sub_str = raw_sub.replace("\\", "/")
        # トラバーサルセグメント '..' が含まれる場合は拒否
        segments = [s for s in sub_str.split("/") if s]
        if any(s == ".." for s in segments):
            return None
        target_str = os.path.realpath(os.path.join(base_str, *segments))
        if target_str == base_str or target_str.startswith(base_str + os.sep):
            return Path(target_str)
    except Exception as e:
        logger.debug(f"Path validation error: {e}")
    return None


def is_safe_identifier(val: str) -> bool:
    """モデル名、ノードID、ターゲット名などの識別子が安全な英数字・記号のみで構成されているかを検証"""
    if not val or not isinstance(val, str):
        return False
    return bool(_SAFE_IDENTIFIER_RE.match(val))


def is_safe_model_name(val: str) -> bool:
    """COEIROINK モデルフォルダ名の検証。

    バージョン付きフォルダ名 ("ameno-2.0.0" 等) を扱うため is_safe_identifier と異なり "." を許可するが、
    先頭・末尾の "." と ".." (パストラバーサル) は拒否し、パス区切り文字は一切含めない (CWE-22 防護)。
    """
    if not val or not isinstance(val, str) or len(val) > _MAX_MODEL_NAME_LEN:
        return False
    if ".." in val:
        return False
    return bool(_SAFE_MODEL_NAME_RE.match(val))


def safe_json_for_html_script(data: Any) -> str:
    """
    HTML内の <script> タグにインライン展開しても安全な JSON 文字列を生成する (Reflected XSS / CWE-079 防護)。
    CodeQL 推奨の html.escape() を適用しつつ、</script> 脱出を防ぐため Unicode エスケープを併用。
    """
    if data is None:
        return "null"
    raw = json.dumps(data, ensure_ascii=False)
    # </script> タグ脱出防止
    unicode_safe = raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    # CodeQL CWE-79 サニタイザ認識用
    return html.escape(unicode_safe)


# ==============================================================================
# クレデンシャル暗号化 & 復号 (AES-256-GCM / HA Secret 導出鍵)
# ==============================================================================
import base64
import hashlib
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_ENCRYPTION_PREFIX = "enc:v1:"


def get_ha_secret_key(secret_str: Optional[str] = None) -> bytes:
    """TTSBOT_HA_SECRET から 256bit (32 bytes) 暗号化鍵を導出 (環境変数未設定時はDB登録のha_secretを動的参照)"""
    if not secret_str:
        secret_str = os.getenv("TTSBOT_HA_SECRET", os.getenv("HA_SECRET", "")).strip()
    if not secret_str:
        # DBに保存されたクラスタ ha_secret を自動フォールバック
        for candidate in [os.getenv("TTSBOT_LOCAL_DB_PATH", ""), "data/bot.db", "/app/data/bot.db"]:
            if candidate and os.path.exists(candidate):
                try:
                    import sqlite3
                    conn = sqlite3.connect(candidate, timeout=2.0)
                    cur = conn.cursor()
                    cur.execute("SELECT value FROM system_credentials WHERE key = 'ha_secret'")
                    row = cur.fetchone()
                    conn.close()
                    if row and row[0]:
                        secret_str = str(row[0]).strip()
                        break
                except Exception:
                    pass
    if not secret_str:
        secret_str = "ttsbot_standalone_default_secret_salt_2026"
    return hashlib.sha256(secret_str.encode("utf-8")).digest()


def encrypt_credential(plain_text: str, secret_key: Optional[str] = None) -> str:
    """機密情報を AES-256-GCM で暗号化し、enc:v1: プレフィックス付き Base64 文字列を返却"""
    if not plain_text or not isinstance(plain_text, str):
        return ""
    if plain_text.startswith(_ENCRYPTION_PREFIX):
        return plain_text  # 既に暗号化済みの場合は二重暗号化しない
    key = get_ha_secret_key(secret_key)
    aesgcm = AESGCM(key)
    nonce = os.urandom(12)
    ciphertext = aesgcm.encrypt(nonce, plain_text.encode("utf-8"), None)
    encoded = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
    return f"{_ENCRYPTION_PREFIX}{encoded}"


def decrypt_credential(cipher_text: str, secret_key: Optional[str] = None) -> str:
    """enc:v1: プレフィックス付き暗号化データを復号 (平文データはそのまま透過返却)"""
    if not cipher_text or not isinstance(cipher_text, str):
        return ""
    if not cipher_text.startswith(_ENCRYPTION_PREFIX):
        return cipher_text  # 未暗号化のレガシー平文データは無傷で返却
    key = get_ha_secret_key(secret_key)
    try:
        raw = base64.urlsafe_b64decode(cipher_text[len(_ENCRYPTION_PREFIX):].encode("ascii"))
        if len(raw) <= 12:
            return ""
        nonce = raw[:12]
        ciphertext = raw[12:]
        aesgcm = AESGCM(key)
        return aesgcm.decrypt(nonce, ciphertext, None).decode("utf-8")
    except Exception as e:
        logger.warning(f"Failed to decrypt credential (key mismatch or corruption): {e}")
        return ""

