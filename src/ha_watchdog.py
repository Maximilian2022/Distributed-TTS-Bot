#!/usr/bin/env python3
# ==============================================================================
# TTSBot HA Watchdog & DB Synchronizer (Slave/Standby Daemon)
# ==============================================================================
# Master-Slave Active-Standby 高可用性オーケストレータ
# - 平常時: Master の死活監視 & /api/ha/db_snapshot からの暗号化DB自動プル同期
# - 障害時: Master 無応答検知で Slave を自律 Active 昇格 (Failover)
# - 復帰時: Master 復旧検知で Slave を自律 Standby 降格 (Preempt Demote)
# ==============================================================================

import os
import sys
import time
import gzip
import json
import logging
import asyncio
import hashlib
import tempfile
import io
import tarfile
import urllib.parse
import urllib.request
import urllib.error
import threading
import py_compile
import shutil
import socket
import uuid
import random
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple, List, Dict, Any
import sqlite3
try:
    from src.utils.security import decrypt_credential
except ImportError:
    decrypt_credential = lambda c, k=None: c
try:
    from src.utils.system_info import get_host_system_info
except ImportError:
    get_host_system_info = lambda: {}
from src.config import load_cache_limits
from src.utils import runtime_image
from src.utils.disk_guard import min_free_reserve_bytes

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] [HA-Watchdog] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout
)
logger = logging.getLogger("HAWatchdog")


SLAVE_IMAGE_UPDATER_ROLE = "slave-image-updater"


class DockerSocketClient:
    """Unix Socket (/var/run/docker.sock) 経由で Docker Engine API を直接制御する軽量クライアント"""

    def __init__(self, socket_path: str = "/var/run/docker.sock"):
        self.socket_path = socket_path

    def is_available(self) -> bool:
        return os.path.exists(self.socket_path)

    @staticmethod
    def _dechunk(data: bytes) -> bytes:
        """HTTP chunked transfer encoding のボディを展開"""
        if not data:
            return b""
        result = bytearray()
        offset = 0
        total_len = len(data)
        while offset < total_len:
            crlf = data.find(b"\r\n", offset)
            if crlf == -1:
                break
            size_str = data[offset:crlf].split(b";")[0].strip()
            try:
                chunk_size = int(size_str, 16)
            except ValueError:
                # チャンクサイズ行でない場合は chunked でないとみなして全体を返す
                return data
            if chunk_size == 0:
                break
            offset = crlf + 2
            if offset + chunk_size > total_len:
                result.extend(data[offset:])
                break
            result.extend(data[offset:offset + chunk_size])
            offset += chunk_size + 2
        return bytes(result) if result else data

    def _send_request(self, method: str, path: str, body: Optional[bytes] = None, timeout: float = 10.0) -> Tuple[int, bytes]:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect(self.socket_path)
            # HTTP/1.0 を指定して chunked encoding を抑止
            req = f"{method} {path} HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n"
            if body:
                req += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
                sock.sendall(req.encode("utf-8") + body)
            else:
                req += "\r\n"
                sock.sendall(req.encode("utf-8"))

            res_data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                res_data += chunk

            header_part, _, body_part = res_data.partition(b"\r\n\r\n")
            lines = header_part.split(b"\r\n")
            status_code = 500
            is_chunked = False
            if lines:
                parts = lines[0].split(b" ")
                if len(parts) >= 2 and parts[1].isdigit():
                    status_code = int(parts[1])
                for line in lines[1:]:
                    if b"transfer-encoding" in line.lower() and b"chunked" in line.lower():
                        is_chunked = True

            if is_chunked or (body_part and body_part[:1].isalnum() and b"\r\n" in body_part[:16]):
                body_part = self._dechunk(body_part)

            return status_code, body_part
        except Exception as e:
            logger.debug(f"[Docker Socket] Request {method} {path} failed: {e}")
            return 500, b""
        finally:
            try:
                sock.close()
            except Exception:
                pass

    def find_containers_by_prefix(self, prefix: str) -> list:
        status, body = self._send_request("GET", "/containers/json?all=1")
        if status != 200:
            return []
        try:
            containers = json.loads(body.decode("utf-8"))
            results = []
            for c in containers:
                names = [n.lstrip("/") for n in c.get("Names", [])]
                if any(n.startswith(prefix) for n in names):
                    results.append(c)
            return results
        except Exception:
            return []

    def find_app_containers(self) -> list:
        """フェイルオーバー昇格対象の本体 (app) コンテナを確実に特定 (watchdog/tunnel等の補助コンテナは除外)"""
        status, body = self._send_request("GET", "/containers/json?all=1")
        if status != 200:
            logger.warning(f"⚠️ [Docker Socket] GET /containers/json failed with HTTP {status}")
            return []
        try:
            containers = json.loads(body.decode("utf-8"))
            results = []
            for c in containers:
                # イメージ更新ヘルパーは app ではない (誤って app と判定すると、フェイルバック処理が更新中のヘルパーを停止してしまう)
                if (c.get("Labels") or {}).get("ttsbot.role") == SLAVE_IMAGE_UPDATER_ROLE:
                    continue
                names = [n.lstrip("/") for n in c.get("Names", [])]
                for n in names:
                    # ttsbot-app, app, ttsbot-slave-app 等にマッチし、自身(watchdog)やtunnel等は除外
                    if ("app" in n.lower() or "ttsbot" in n.lower()) and not any(ex in n.lower() for ex in ("watchdog", "tunnel", "nginx", "proxy", "agent", "worker", "updater")):
                        results.append(c)
                        break
            return results
        except Exception as e:
            logger.error(f"❌ [Docker Socket] Failed to parse app container list JSON: {e} (body snippet: {body[:150]!r})")
            return []

    def find_tunnel_containers(self) -> list:
        """フェイルオーバー昇格・降格対象の Cloudflare Tunnel コンテナを特定 (ttsbot 専用 tunnel のみに厳密マッチ、他サービス除外)"""
        status, body = self._send_request("GET", "/containers/json?all=1")
        if status != 200:
            logger.warning(f"⚠️ [Docker Socket] GET /containers/json for tunnel failed with HTTP {status}")
            return []
        try:
            containers = json.loads(body.decode("utf-8"))
            results = []
            for c in containers:
                names = [n.lstrip("/") for n in c.get("Names", [])]
                for n in names:
                    n_low = n.lower()
                    # ttsbot の tunnel コンテナのみに厳密マッチ (mmo_cf_tunnel 等の他サービスは完全除外)
                    is_tts_tunnel = ("ttsbot" in n_low and "tunnel" in n_low) or n_low in ("tunnel", "ttsbot-tunnel", "ttsbot-slave-tunnel")
                    if is_tts_tunnel and not any(ex in n_low for ex in ("watchdog", "nginx", "proxy", "agent", "worker")):
                        results.append(c)
                        break
            return results
        except Exception as e:
            logger.error(f"❌ [Docker Socket] Failed to parse tunnel container list JSON: {e} (body snippet: {body[:150]!r})")
            return []

    @staticmethod
    def is_container_running(container: dict) -> bool:
        """Docker /containers/json の要素が稼働中 (running) か判定"""
        if not isinstance(container, dict):
            return False
        state = str(container.get("State", "") or "").strip().lower()
        if state:
            return state == "running"
        status = str(container.get("Status", "") or "").strip().lower()
        return status.startswith("up ")

    def get_running_active_containers(self) -> Tuple[list, list]:
        """稼働中のフェイルオーバー対象 app / tunnel コンテナ一覧を返す"""
        if not self.is_available():
            return [], []
        running_apps = [c for c in self.find_app_containers() if self.is_container_running(c)]
        running_tunnels = [c for c in self.find_tunnel_containers() if self.is_container_running(c)]
        return running_apps, running_tunnels

    def has_running_active_containers(self) -> bool:
        """フェイルオーバー対象の app または ttsbot 専用 tunnel コンテナが1つでも稼働中か"""
        running_apps, running_tunnels = self.get_running_active_containers()
        return bool(running_apps or running_tunnels)

    def inspect_container(self, container_ref: str) -> Optional[Dict[str, Any]]:
        status, body = self._send_request("GET", f"/containers/{urllib.parse.quote(container_ref, safe='')}/json")
        if status != 200:
            return None
        try:
            return json.loads(body.decode("utf-8"))
        except Exception:
            return None

    def ensure_image(self, image: str, timeout: float = 300.0) -> bool:
        """イメージがローカルに無ければ pull する"""
        status, _ = self._send_request("GET", f"/images/{urllib.parse.quote(image, safe='/:@')}/json")
        if status == 200:
            return True
        name, _, tag = image.rpartition(":") if ":" in image.split("/")[-1] else (image, "", "latest")
        query = urllib.parse.urlencode({"fromImage": name, "tag": tag})
        status, _ = self._send_request("POST", f"/images/create?{query}", timeout=timeout)
        return status == 200

    def create_and_start_container(self, name: str, payload: Dict[str, Any]) -> Optional[str]:
        status, body = self._send_request(
            "POST", f"/containers/create?name={urllib.parse.quote(name, safe='')}", body=json.dumps(payload).encode("utf-8")
        )
        if status != 201:
            logger.warning(f"⚠️ [Docker Socket] Failed to create container {name} (HTTP {status}): {body.decode('utf-8', errors='ignore').strip()}")
            return None
        try:
            cid = json.loads(body.decode("utf-8")).get("Id", "")
        except Exception:
            return None
        if cid and self.start_container(cid):
            return cid
        self._send_request("DELETE", f"/containers/{cid}?force=1")
        return None

    def start_container(self, container_id: str) -> bool:
        status, body = self._send_request("POST", f"/containers/{container_id}/start")
        if status in (204, 304):
            return True
        logger.warning(f"⚠️ [Docker Socket] Failed to start container {container_id[:12]} (HTTP {status}): {body.decode('utf-8', errors='ignore').strip()}")
        return False

    def stop_container(self, container_id: str, timeout_sec: int = 5) -> bool:
        status, body = self._send_request("POST", f"/containers/{container_id}/stop?t={timeout_sec}")
        if status in (204, 304):
            return True
        logger.warning(f"⚠️ [Docker Socket] Failed to stop container {container_id[:12]} (HTTP {status}): {body.decode('utf-8', errors='ignore').strip()}")
        return False

    def remove_container(self, container_id: str, force: bool = True) -> bool:
        """コンテナを削除"""
        force_param = "true" if force else "false"
        status, body = self._send_request("DELETE", f"/containers/{container_id}?force={force_param}")
        return status in (200, 204, 404)

    def ensure_tunnel_container(self, token: str) -> Optional[str]:
        """
        Cloudflare Tunnel コンテナのトークン設定を確認し、最新トークンで起動可能なコンテナIDを返却。
        トークンが未設定または不一致の場合は最新トークンで自動再作成。
        """
        if not token:
            return None

        # app コンテナのネットワークモードを取得
        app_network = "ttsbot_default"
        app_containers = self.find_app_containers()
        if app_containers:
            app_info = self.inspect_container(app_containers[0].get("Id", ""))
            if app_info:
                host_cfg = app_info.get("HostConfig", {})
                net_mode = host_cfg.get("NetworkMode", "")
                if net_mode and net_mode not in ("default", "bridge"):
                    app_network = net_mode
                else:
                    networks = app_info.get("NetworkSettings", {}).get("Networks", {})
                    if networks:
                        app_network = list(networks.keys())[0]

        # 既存 tunnel コンテナの確認
        tunnel_containers = self.find_tunnel_containers()
        for c in tunnel_containers:
            c_id = c.get("Id", "")
            c_info = self.inspect_container(c_id)
            if c_info:
                env_list = c_info.get("Config", {}).get("Env", [])
                tok_in_container = ""
                for env_item in env_list:
                    if env_item.startswith("TUNNEL_TOKEN="):
                        tok_in_container = env_item[len("TUNNEL_TOKEN="):]
                        break
                if tok_in_container == token:
                    # トークンが一致していれば既存コンテナをそのまま利用
                    return c_id
                else:
                    logger.info(f"🔄 [Docker Socket] Tunnel token changed or missing in {c_id[:12]}. Removing and recreating...")
                    self.remove_container(c_id, force=True)

        # 新規作成
        create_payload = json.dumps({
            "Image": "cloudflare/cloudflared:latest",
            "Cmd": ["tunnel", "--no-autoupdate", "run"],
            "Env": [
                f"TUNNEL_TOKEN={token}",
                "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt"
            ],
            "HostConfig": {
                "RestartPolicy": {"Name": "unless-stopped"},
                "NetworkMode": app_network
            }
        }).encode("utf-8")

        status, body = self._send_request("POST", "/containers/create?name=ttsbot-slave-tunnel", body=create_payload)
        if status in (200, 201):
            try:
                res_obj = json.loads(body.decode("utf-8"))
                new_id = res_obj.get("Id", "")
                logger.info(f"✓ [Docker Socket] Created new tunnel container: {new_id[:12]}")
                return new_id
            except Exception:
                pass
        logger.warning(f"⚠️ [Docker Socket] Failed to create tunnel container (HTTP {status}): {body.decode('utf-8', errors='ignore')}")
        return None


import platform

class HAWatchdog:
    """Master-Slave HA 監視・同期・調停マネージャー (複数台カスケード Priority 制御対応)"""

    ALLOWED_STATE_FILES = frozenset({
        "custom_common_reading.json",
        "custom_english_kana.json",
        "tier_routing.json",
        "cluster_workers.json",
        "voices_cache.json",
        "mycoeiroink_cache.json",
    })

    def __init__(self):
        self.master_url = os.getenv("TTSBOT_MASTER_URL", "").strip().rstrip("/")
        if not self.master_url:
            self.master_url = os.getenv("TTSBOT_PRIMARY_HEALTH_URL", "").strip().rstrip("/")
            if self.master_url.endswith("/health"):
                self.master_url = self.master_url[:-7]

        self.ha_secret = os.getenv("TTSBOT_HA_SECRET", os.getenv("HA_SECRET", "")).strip()
        self.owner_name = os.getenv("TTSBOT_HA_OWNER", os.getenv("HA_OWNER", "")).strip()
        # 起動時 LAN 判定で最優先に試す Master の LAN URL (任意、カンマ区切り)
        self.master_lan_urls = [u.strip().rstrip("/") for u in os.getenv("TTSBOT_MASTER_LAN_URL", "").split(",") if u.strip()]
        self.check_interval = float(os.getenv("TTSBOT_CHECK_INTERVAL", "5.0"))
        self.base_fail_threshold = int(os.getenv("TTSBOT_FAIL_THRESHOLD", "18"))  # 基本: 18回 (約90秒: Cloudflare Tunnel再確立遅延30〜45秒を確実に吸収)
        self.priority = int(os.getenv("TTSBOT_HA_PRIORITY", "1"))  # 優先度 (1=最速昇格、2=待機昇格)
        # 待機時間を十分確保 (Priority 1: 90秒, Priority 2: 3分, Priority 3: 5分)
        # Cloudflare Tunnel の切り替えや先行ノードの起動完了を待つため
        self.fail_threshold = self._calc_fail_threshold(self.priority)
        self.sync_interval = float(os.getenv("TTSBOT_SYNC_INTERVAL", "60.0"))  # 1分周期でDB同期
        self.db_path = Path(os.getenv("TTSBOT_LOCAL_DB_PATH", "/app/data/bot.db"))
        self.docker = DockerSocketClient(os.getenv("TTSBOT_DOCKER_SOCKET", "/var/run/docker.sock"))

        # システム情報・ホスト実体検出
        try:
            self.host_info = get_host_system_info()
        except Exception:
            self.host_info = {}

        self.hostname = self.host_info.get("hostname") or socket.gethostname()
        self.container_hostname = self.host_info.get("container_hostname") or socket.gethostname()
        self.node_id = self._init_node_id()

        # クラスタトポロジー (他ノード情報) の保持
        self.cluster_nodes_file = self.db_path.parent / "ha_cluster_nodes.json"
        self.cluster_nodes: List[Dict[str, Any]] = self._load_cluster_nodes()

        # システムスペックの自動検出 (Master での Priority 自動提案・表示用)
        self.cpu_cores = os.cpu_count() or 1
        self.memory_gb = self._detect_memory_gb()
        self.os_name = self.host_info.get("os_name", platform.system())
        self.docker_version = self.host_info.get("docker_version", "N/A")

        self.local_ips = self.host_info.get("local_ips", [])
        self.local_ip = next((ip for ip in self.local_ips if not ip.startswith("172.")), self.local_ips[0] if self.local_ips else "")

        # ローカル直接接続 (Active Handshake) 検証状態 & キャッシュ永続化
        self.master_cache_file = self.db_path.parent / "ha_master_cache.json"
        master_cache = self._load_master_cache()
        self.cached_master_local_ips: List[str] = master_cache.get("master_local_ips", [])
        self.cached_master_port: int = master_cache.get("master_port", 8088)
        self.master_instance_id: Optional[str] = master_cache.get("master_instance_id")
        self.direct_master_url: str = master_cache.get("direct_master_url", "")
        self.is_direct_verified: bool = bool(self.direct_master_url)
        self.last_direct_check_time = 0.0

        self.tunnel_token = os.getenv("CLOUDFLARE_TUNNEL_TOKEN", os.getenv("TUNNEL_TOKEN", "")).strip()
        self.has_tunnel = bool(self.tunnel_token)
        # ローカル暗号化DBに保存された認証情報を動的取得 (Zero-Config Standby)
        self.refresh_credentials_from_db()

        self.current_state = "standby"  # "standby" or "active"
        self.fail_count = 0
        self.last_sync_time = 0.0
        self.last_db_hash: Optional[str] = None
        self.last_state_files_etag: Optional[str] = None
        self.last_remote_state_files_hash: Optional[str] = None
        self.code_hash_file = self.db_path.parent / "ha_code_hash.txt"
        self.code_update_time_file = self.db_path.parent / "ha_code_update_time.txt"
        self.current_code_hash: Optional[str] = self._load_code_hash()
        self.last_code_update_time = self._load_last_code_update_time()
        # Master のコードが変化し続けている間 (本番ホストでの編集中など) は取得せず、同じハッシュが一定時間続いてから取得する。
        # 編集途中のコードが配られて Slave が繰り返し再起動するのを防ぐ。明示的な強制更新 (force_update) は待たない
        self.code_sync_settle_seconds = max(0.0, float(os.getenv("TTSBOT_CODE_SYNC_SETTLE_SECONDS", "120")))
        self._pending_code_hash: Optional[str] = None
        self._pending_code_hash_since = 0.0
        # Docker イメージ (Python 本体・ライブラリ) の自動追従: Master とランタイム指紋が違えば、待機中に最新イメージへ作り直す
        self.runtime_fingerprint = runtime_image.read_runtime_fingerprint()
        self.python_version = runtime_image.python_version_str()
        self.auto_image_update = os.getenv("TTSBOT_AUTO_IMAGE_UPDATE", "1").strip().lower() not in ("0", "false", "no", "off")
        self.image_update_settle_seconds = max(0.0, float(os.getenv("TTSBOT_IMAGE_UPDATE_SETTLE_SECONDS", "300")))
        self.image_update_stagger_seconds = max(0.0, float(os.getenv("TTSBOT_IMAGE_UPDATE_STAGGER_SECONDS", "600")))
        self.image_update_retry_seconds = max(60.0, float(os.getenv("TTSBOT_IMAGE_UPDATE_RETRY_SECONDS", "1800")))
        self.image_update_helper_image = os.getenv("TTSBOT_IMAGE_UPDATE_HELPER", "docker:cli")
        self.image_update_attempt_file = self.db_path.parent / "ha_image_update_attempt.json"
        self.image_update_result_file = self.db_path.parent / runtime_image.IMAGE_UPDATE_RESULT_NAME
        self._pending_runtime_fp: Optional[str] = None
        self._pending_runtime_fp_since = 0.0
        self._image_update_thread: Optional[threading.Thread] = None
        self.image_update_status = ""
        self._report_last_image_update_result()
        self.last_cache_sync_time = 0.0
        self.last_cache_sync_date = ""
        self.last_cache_enforce_time = 0.0
        self.running = True

        logger.info(
            f"🆔 HA Watchdog initialized. Node ID: {self.node_id} (Host: {self.hostname} [{self.container_hostname}], "
            f"Spec: {self.cpu_cores} cores / {self.memory_gb} GB RAM / {self.os_name} (Docker: {self.docker_version}), "
            f"Local IP: {self.local_ip or 'None'}, "
            f"Priority: {self.priority}, Failover threshold: {self.fail_threshold} checks = {self.fail_threshold * self.check_interval:.0f}s, "
            f"Tunnel Failover: {'ENABLED' if self.has_tunnel else 'DISABLED'})"
        )

    def _get_db_credential(self, key: str) -> str:
        """暗号化されたローカル SQLite DB から指定キーの認証情報を復号取得"""
        if not self.db_path.exists():
            return ""
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            cur = conn.cursor()
            cur.execute("SELECT value FROM system_credentials WHERE key = ?", (key,))
            row = cur.fetchone()
            conn.close()
            if not row or not row[0]:
                return ""
            raw_val = str(row[0])
            return decrypt_credential(raw_val, self.ha_secret)
        except Exception as e:
            logger.debug(f"Failed to read credential '{key}' from local DB: {e}")
            return ""

    def refresh_credentials_from_db(self) -> None:
        """ローカル DB から Cloudflare Tunnel Token 等の最新認証情報を動的ロード (Zero-Config Standby)"""
        tok = self._get_db_credential("cloudflare_tunnel_token")
        if tok and tok != self.tunnel_token:
            self.tunnel_token = tok
            self.has_tunnel = True
            logger.info("🔑 [Zero-Config] Loaded cloudflare_tunnel_token dynamically from encrypted local DB.")
        elif tok and not self.has_tunnel:
            self.tunnel_token = tok
            self.has_tunnel = True

    def _calc_fail_threshold(self, priority: int) -> int:
        """
        Priority ごとのフェイルオーバー無応答回数 (5秒/回) を算出。
        - Priority 1: 18 回 = 90秒 (Master再起動時のCloudflare Tunnel復旧遅延30〜45秒を確実に吸収)
        - Priority 2: 36 回 = 180秒 (約3分: 先行ノードの起動・Cloudflare Tunnel 切り替え完了を十分待機)
        - Priority 3: 60 回 = 300秒 (約5分)
        - Priority N: 36 + (priority - 2) * 24 回 (約5分 + 2分刻み)
        """
        if priority <= 1:
            return self.base_fail_threshold
        elif priority == 2:
            return 36  # 3分 (180秒)
        else:
            return 36 + (priority - 2) * 24  # Priority 3 は 60回 = 5分 (300秒)

    def _load_cluster_nodes(self) -> List[Dict[str, Any]]:
        """他ノード情報をキャッシュから読込"""
        try:
            if self.cluster_nodes_file.exists():
                return json.loads(self.cluster_nodes_file.read_text(encoding="utf-8"))
        except Exception:
            pass
        return []

    def _save_cluster_nodes(self):
        """他ノード情報をキャッシュへ保存"""
        try:
            self.cluster_nodes_file.parent.mkdir(parents=True, exist_ok=True)
            self.cluster_nodes_file.write_text(json.dumps(self.cluster_nodes, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            logger.debug(f"Failed to save cluster nodes cache: {e}")

    def _load_master_cache(self) -> Dict[str, Any]:
        """前回の Master ローカルIP/ポート/instance_id キャッシュを読み込み (WAN障害時の即時直通確認用)"""
        try:
            if hasattr(self, "master_cache_file") and self.master_cache_file.exists():
                return json.loads(self.master_cache_file.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {}

    def _save_master_cache(self):
        """Master ローカル情報を永続キャッシュに保存"""
        try:
            if hasattr(self, "master_cache_file"):
                self.master_cache_file.parent.mkdir(parents=True, exist_ok=True)
                data = {
                    "master_local_ips": self.cached_master_local_ips,
                    "master_port": self.cached_master_port,
                    "master_instance_id": self.master_instance_id,
                    "direct_master_url": self.direct_master_url,
                    "updated_at": time.time(),
                }
                self.master_cache_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception as e:
            logger.debug(f"Failed to save master cache: {e}")

    def _load_code_hash(self) -> Optional[str]:
        """直前に展開されたコードハッシュをファイルから復元"""
        try:
            if hasattr(self, "code_hash_file") and self.code_hash_file.exists():
                val = self.code_hash_file.read_text(encoding="utf-8").strip()
                return val if val else None
        except Exception:
            pass
        return None

    def _save_code_hash(self, code_hash: str):
        """適用したコードハッシュをファイルに永続化"""
        try:
            if hasattr(self, "code_hash_file") and code_hash:
                self.code_hash_file.parent.mkdir(parents=True, exist_ok=True)
                self.code_hash_file.write_text(code_hash.strip(), encoding="utf-8")
        except Exception as e:
            logger.debug(f"Failed to save code hash: {e}")

    def _code_hash_settled(self, master_hash: str, now: float) -> bool:
        """Master のコードハッシュが code_sync_settle_seconds の間変化していなければ True (変化したら待ち時間をやり直す)"""
        if master_hash != self._pending_code_hash:
            self._pending_code_hash = master_hash
            self._pending_code_hash_since = now
            if self.code_sync_settle_seconds > 0:
                logger.info(
                    f"⏳ [HA Watchdog] Master のコード変更を検知しました ({master_hash[:10]})。"
                    f"{self.code_sync_settle_seconds:.0f}秒間変化が無いことを確認してから取得します。"
                )
        return (now - self._pending_code_hash_since) >= self.code_sync_settle_seconds

    # ------------------------------------------------------------------
    # Docker イメージ (Python ランタイム) の自動追従
    # ------------------------------------------------------------------
    def _report_last_image_update_result(self) -> None:
        """前回のイメージ更新ヘルパーの結果をログへ出す (作り直された直後の watchdog が読む)"""
        try:
            result = json.loads(self.image_update_result_file.read_text(encoding="utf-8"))
        except Exception:
            return
        status = str(result.get("status", ""))
        if not status or result.get("reported"):
            return
        if status == "ok" and result.get("fingerprint") != self.runtime_fingerprint:
            return  # 作り直される直前の旧 watchdog。結果は新しい watchdog が報告する
        self.image_update_status = status
        if status == "ok":
            logger.info(f"✨ [Image Update] 最新イメージへの更新が完了しました (Python {self.python_version}, 指紋 {self.runtime_fingerprint or '-'})。")
        elif status == "image_mismatch":
            logger.info(f"⏳ [Image Update] Docker Hub のイメージがまだ Master と同じ版になっていません ({result.get('detail', '')})。時間をおいて再試行します。")
        else:
            logger.warning(f"⚠️ [Image Update] イメージ更新に失敗しました: {status} ({result.get('detail', '')})")
        try:
            result["reported"] = True
            self.image_update_result_file.write_text(json.dumps(result), encoding="utf-8")
        except Exception:
            pass

    def _load_image_update_attempt(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.image_update_attempt_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _image_update_wait_seconds(self) -> float:
        """Master と指紋が食い違ってから更新を始めるまでの待ち時間 (Priority 順にずらし、全 Slave が同時に作り直されないようにする)"""
        return self.image_update_settle_seconds + max(0, int(self.priority) - 1) * self.image_update_stagger_seconds

    def _image_update_blocked_reason(self, data: Dict[str, Any], master_fp: str, now: float) -> Optional[str]:
        """イメージ更新を今は行わない理由 (None なら実行してよい)"""
        if not self.auto_image_update:
            return "disabled"
        if not master_fp or master_fp == self.runtime_fingerprint:
            return "up_to_date"
        if self.current_state != "standby" or data.get("is_updating") or data.get("updating"):
            return "not_standby"
        if self._image_update_thread and self._image_update_thread.is_alive():
            return "in_progress"
        if master_fp != self._pending_runtime_fp:
            self._pending_runtime_fp = master_fp
            self._pending_runtime_fp_since = now
            logger.info(
                f"🐳 [Image Update] Master のランタイム (Python {data.get('python_version') or '?'}) とこのノード (Python {self.python_version}) のイメージが異なります。"
                f"{self._image_update_wait_seconds():.0f}秒後に最新イメージへの更新を試みます。"
            )
        if (now - self._pending_runtime_fp_since) < self._image_update_wait_seconds():
            return "settling"
        last = self._load_image_update_attempt()
        if last.get("fingerprint") == master_fp and (now - float(last.get("ts", 0) or 0)) < self.image_update_retry_seconds:
            return "backoff"
        if self.is_slave_containers_running():
            return "app_running"
        return None

    def _maybe_update_runtime_image(self, data: Dict[str, Any], now: float) -> None:
        if self.image_update_status == "updating":
            self._report_last_image_update_result()  # ヘルパーが更新を見送った場合 (Docker Hub 側が未更新など) の結果を拾う
        master_fp = str(data.get("runtime_fingerprint") or "")
        if not master_fp:
            return  # 指紋を報告しない旧 Master
        if master_fp == self.runtime_fingerprint:
            self._pending_runtime_fp = None
            return
        if self._image_update_blocked_reason(data, master_fp, now) is not None:
            return
        try:
            self.image_update_attempt_file.write_text(json.dumps({"fingerprint": master_fp, "ts": now}), encoding="utf-8")
        except Exception as e:
            logger.warning(f"⚠️ [Image Update] 試行記録を保存できないため、イメージ更新を見送ります: {e}")
            return
        self._image_update_thread = threading.Thread(
            target=self._launch_image_update_helper, args=(master_fp,), name="ha-image-update", daemon=True
        )
        self._image_update_thread.start()

    def _launch_image_update_helper(self, master_fp: str) -> bool:
        """docker:cli ヘルパーコンテナを起動して、イメージの pull と app / watchdog コンテナの作り直しを任せる"""
        if not self.docker.is_available():
            self.image_update_status = "no_docker_socket"
            logger.warning("⚠️ [Image Update] Docker ソケットが無いため自動更新できません。手動で `docker compose pull` と作り直しを行ってください。")
            return False
        me = self.docker.inspect_container(runtime_image.own_container_ref()) or {}
        labels = (me.get("Config") or {}).get("Labels") or {}
        project = labels.get("com.docker.compose.project", "")
        work_dir = labels.get("com.docker.compose.project.working_dir", "")
        config_files = labels.get("com.docker.compose.project.config_files", "")
        image = os.getenv("TTSBOT_IMAGE") or (me.get("Config") or {}).get("Image", "")
        if not (project and config_files and image):
            self.image_update_status = "no_compose_labels"
            logger.warning("⚠️ [Image Update] このコンテナの Compose 情報を取得できないため自動更新できません。手動で更新してください。")
            return False
        if not runtime_image.is_posix_host_path(work_dir) or not all(
            runtime_image.is_posix_host_path(f.strip()) for f in config_files.split(",") if f.strip()
        ):
            self.image_update_status = "unsupported_host_path"
            logger.warning(f"⚠️ [Image Update] このホストのパス形式 ({work_dir}) には自動更新が未対応です。手動で `docker compose pull` と作り直しを行ってください。")
            return False
        if not self.docker.ensure_image(self.image_update_helper_image):
            self.image_update_status = "helper_pull_failed"
            logger.warning(f"⚠️ [Image Update] ヘルパーイメージ {self.image_update_helper_image} を取得できませんでした。時間をおいて再試行します。")
            return False
        script = runtime_image.build_slave_image_update_script(image, master_fp, project, work_dir, config_files)
        payload = {
            "Image": self.image_update_helper_image,
            "Cmd": ["sh", "-c", script],
            "WorkingDir": work_dir,
            "Labels": {"ttsbot.role": SLAVE_IMAGE_UPDATER_ROLE},
            "HostConfig": {
                "AutoRemove": True,
                # Binds と違い Mounts はホストに存在しないパスを自動作成せずエラーにする (Compose 情報がホスト外のパスを指す環境で空ディレクトリを作らない)
                "Mounts": [
                    {"Type": "bind", "Source": "/var/run/docker.sock", "Target": "/var/run/docker.sock"},
                    {"Type": "bind", "Source": work_dir, "Target": work_dir},
                ],
            },
        }
        cid = self.docker.create_and_start_container(f"ttsbot-slave-image-updater-{int(time.time())}", payload)
        if not cid:
            self.image_update_status = "helper_start_failed"
            return False
        self.image_update_status = "updating"
        logger.info(f"🐳 [Image Update] 最新イメージ ({image}) の取得と待機コンテナの作り直しを開始しました (helper {cid[:12]})。完了するとこの watchdog も再作成されます。")
        return True

    def _load_last_code_update_time(self) -> float:
        """直前にコード更新が行われた時刻を復元 (短時間での多重再起動ループ防止)"""
        try:
            if hasattr(self, "code_update_time_file") and self.code_update_time_file.exists():
                return float(self.code_update_time_file.read_text(encoding="utf-8").strip())
        except Exception:
            pass
        return 0.0

    def _save_last_code_update_time(self, ts: float):
        """直近のコード更新時刻を保存"""
        try:
            if hasattr(self, "code_update_time_file"):
                self.code_update_time_file.parent.mkdir(parents=True, exist_ok=True)
                self.code_update_time_file.write_text(str(ts), encoding="utf-8")
        except Exception as e:
            logger.debug(f"Failed to save code update time: {e}")

    def is_higher_priority_active(self) -> bool:
        """
        自分より優先度の高いノード (Priority 1 など) が Active 稼働しているかを直接相互確認。
        ※ NAT/FW 越しで直接疎通できない環境も多いため、200 OK 応答時のみ「生存」と判定し、
        タイムアウト等は相手ダウンと決めつけず安全にスルーします。
        """
        higher_nodes = [
            n for n in self.cluster_nodes
            if n.get("priority", 999) < self.priority and n.get("ip")
        ]
        if not higher_nodes:
            return False

        for node in higher_nodes:
            ip = node.get("ip")
            port = node.get("port", 8088)
            url = f"http://{ip}:{port}/health"
            try:
                # FW 越え不可を考慮して短時間 (2.0s) でタイムアウト
                req = urllib.request.Request(url, headers={"User-Agent": f"TTSBot-HA-PeerCheck/{self.node_id}"})
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        if data.get("status") == "ok":
                            logger.info(
                                f"🛡️ [Cluster Peer Check] Higher-priority peer '{node.get('hostname')}' "
                                f"({ip}:{port}, Priority {node.get('priority')}) is verified ACTIVE via LAN/Direct connection!"
                            )
                            return True
            except Exception:
                # FW の向こう側で直接アクセスできない環境では正常な挙動のため無視
                pass
        return False

    def _detect_memory_gb(self) -> float:
        """システム物理メモリ (GB) の検出"""
        try:
            if hasattr(os, "sysconf") and "SC_PAGE_SIZE" in os.sysconf_names and "SC_PHYS_PAGES" in os.sysconf_names:
                total_bytes = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
                return round(total_bytes / (1024 ** 3), 1)
        except Exception:
            pass
        try:
            meminfo = Path("/proc/meminfo")
            if meminfo.exists():
                for line in meminfo.read_text().splitlines():
                    if line.startswith("MemTotal:"):
                        kb = int(line.split()[1])
                        return round(kb / (1024 * 1024), 1)
        except Exception:
            pass
        return 0.0

    def _init_node_id(self) -> str:
        """永続的な Node ID を初期化または取得"""
        env_id = os.getenv("TTSBOT_HA_NODE_ID", "").strip()
        if env_id:
            return env_id
        try:
            id_file = self.db_path.parent / "ha_node_id"
            if id_file.exists():
                saved = id_file.read_text(encoding="utf-8").strip()
                if saved:
                    return saved
            clean_host = self.hostname.replace(" ", "_").replace(".", "_")
            new_id = f"slave_{clean_host}_{uuid.uuid4().hex[:8]}"
            id_file.parent.mkdir(parents=True, exist_ok=True)
            id_file.write_text(new_id, encoding="utf-8")
            return new_id
        except Exception:
            return f"slave_{self.hostname}_{uuid.uuid4().hex[:8]}"

    def _get_common_headers(self) -> dict:
        """Master 送信用の認証・ノード識別・スペック・Priority ヘッダー"""
        headers = {
            "User-Agent": f"TTSBot-HA-Watchdog/{self.node_id}",
            "X-HA-Node-ID": self.node_id,
            "X-HA-Hostname": self.hostname,
            "X-HA-Container-Hostname": self.container_hostname,
            "X-HA-Priority": str(self.priority),
            "X-HA-Cpu-Cores": str(self.cpu_cores),
            "X-HA-Memory-Gb": str(self.memory_gb),
            "X-HA-Os": self.os_name,
            "X-HA-Docker-Version": self.docker_version,
            "X-HA-Local-IP": self.local_ip,
            "X-HA-Direct-Verified": "true" if self.is_direct_verified else "false",
            "X-HA-Direct-Url": self.direct_master_url if self.is_direct_verified else "",
            "X-HA-Owner": self.owner_name,
            "X-HA-Python-Version": self.python_version,
            "X-HA-Runtime-Fingerprint": self.runtime_fingerprint,
            "X-HA-Image-Update-Status": self.image_update_status,
        }
        if self.ha_secret:
            headers["Authorization"] = f"Bearer {self.ha_secret}"
            headers["X-HA-Secret"] = self.ha_secret
        return headers

    def verify_master_local_direct(self, master_local_ips: List[str], master_port: int, expected_instance_id: str) -> bool:
        """
        ローカルIPを妄信せず、実際に Master のローカルIPに対して HA 認証付きで接続し、
        master_instance_id の暗号的完全一致を検証する（物理的別サブネット/別拠点の誤認を完全防止）。
        """
        if not master_local_ips or not expected_instance_id:
            self.is_direct_verified = False
            self.direct_master_url = ""
            return False

        now = time.time()
        # 成功時は5分(300秒)毎、未確認時は60秒毎に再検証
        cooldown = 300.0 if self.is_direct_verified else 60.0
        if (now - self.last_direct_check_time) < cooldown:
            return self.is_direct_verified

        self.last_direct_check_time = now

        for ip in master_local_ips:
            if not ip or ip.startswith("127."):
                continue
            candidate_url = f"http://{ip}:{master_port}"
            check_url = f"{candidate_url}/api/ha/status"
            headers = {
                "User-Agent": f"TTSBot-HA-Handshake/{self.node_id}",
                "X-HA-Node-ID": self.node_id,
                "X-HA-Handshake": "direct_verify",
            }
            if self.ha_secret:
                headers["Authorization"] = f"Bearer {self.ha_secret}"
                headers["X-HA-Secret"] = self.ha_secret

            try:
                req = urllib.request.Request(check_url, headers=headers)
                with urllib.request.urlopen(req, timeout=1.5) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        # 照合の根拠は HA シークレット認証 (200 応答) と role == master。
                        # 同じシークレットを持つのは同一クラスタのみ。instance_id は Master 再起動で変わり得るため
                        # 不一致でも受け入れてキャッシュを更新する (旧実装では WAN 断と重なると誤昇格し得た)
                        if data.get("role") == "master":
                            got_id = data.get("master_instance_id")
                            if got_id and got_id != expected_instance_id:
                                logger.info(
                                    f"🔄 [HA Direct Handshake] Master at {candidate_url} reports a new instance ID "
                                    f"({expected_instance_id} -> {got_id}). Accepting (HA secret verified)."
                                )
                                self.master_instance_id = got_id
                            if not self.is_direct_verified or self.direct_master_url != candidate_url:
                                logger.info(
                                    f"🟢 [HA Direct Handshake] Verified LAN Direct connection to Master at {candidate_url}! Direct sync enabled."
                                )
                            self.is_direct_verified = True
                            self.direct_master_url = candidate_url
                            self._save_master_cache()
                            return True
            except Exception as e:
                logger.debug(f"[HA Direct Handshake] Candidate {candidate_url} unreachable: {e}")

        if self.is_direct_verified:
            logger.warning("🟡 [HA Direct Handshake] Direct LAN connection to Master lost. Falling back to WAN URL.")
        self.is_direct_verified = False
        self.direct_master_url = ""
        return False

    def _startup_lan_candidates(self) -> List[str]:
        """起動時 LAN 判定の候補 URL (重複除去・順序維持)"""
        cands: List[str] = list(self.master_lan_urls)
        if self.direct_master_url:
            cands.append(self.direct_master_url.rstrip("/"))
        try:
            from urllib.parse import urlparse
            import ipaddress
            host = urlparse(self.master_url).hostname or ""
            if host and ipaddress.ip_address(host).is_private:
                cands.append(self.master_url.rstrip("/"))
        except ValueError:
            pass  # ホスト名 (ドメイン) は WAN として扱う
        except Exception:
            pass
        for ip in self.cached_master_local_ips:
            if ip and not ip.startswith("127."):
                cands.append(f"http://{ip}:{self.cached_master_port}")
        seen = set()
        return [c for c in cands if not (c in seen or seen.add(c))]

    def probe_master_route_at_startup(self) -> str:
        """
        起動時に Master への LAN 直通を判定する。LAN で HA 認証付き /api/ha/status が role=master を返せば LAN、
        どれも不可なら WAN。以後の死活確認・同期は既存の「LAN 優先 → WAN フォールバック」に乗る。
        """
        headers = self._get_common_headers()
        headers["X-HA-Handshake"] = "startup_probe"
        for base in self._startup_lan_candidates():
            try:
                req = urllib.request.Request(f"{base}/api/ha/status", headers=headers)
                with urllib.request.urlopen(req, timeout=1.5) as resp:
                    if resp.status != 200:
                        continue
                    data = json.loads(resp.read().decode("utf-8"))
                    if data.get("role") != "master":
                        continue
                    self.is_direct_verified = True
                    self.direct_master_url = base
                    self.last_direct_check_time = time.time()
                    if data.get("master_instance_id"):
                        self.master_instance_id = data["master_instance_id"]
                    self.cached_master_local_ips = data.get("master_local_ips", self.cached_master_local_ips) or self.cached_master_local_ips
                    self.cached_master_port = int(data.get("master_port", self.cached_master_port) or self.cached_master_port)
                    self._save_master_cache()
                    logger.info(f"🟢 [Startup] Master route: LAN ({base})")
                    return "lan"
            except urllib.error.HTTPError as e:
                if e.code == 410:
                    self._handle_revocation()
                logger.debug(f"[Startup] LAN candidate {base} rejected: HTTP {e.code}")
            except Exception as e:
                logger.debug(f"[Startup] LAN candidate {base} unreachable: {e}")
        self.is_direct_verified = False
        self.direct_master_url = ""
        logger.info(f"🌐 [Startup] Master route: WAN ({self.master_url}) — LAN direct connection not available")
        return "wan"

    def check_internet_connectivity(self) -> bool:
        """外向きインターネット接続 (Cloudflare/Discord) 疎通検証"""
        for host, port in [("discord.com", 443), ("1.1.1.1", 443), ("8.8.8.8", 53)]:
            try:
                s = socket.create_connection((host, port), timeout=3.0)
                s.close()
                return True
            except Exception:
                pass
        return False

    def is_master_healthy(self) -> bool:
        """Master の死活確認 & ハートビート送信 (410 Gone で自律停止) (WAN & LAN多段死活確認)"""
        if not self.master_url:
            return False

        # 試行候補URLリスト:
        # 1. WAN URL (self.master_url)
        # 2. LAN直通検証済URL (self.direct_master_url) があれば即座に追加
        candidate_urls = [self.master_url]
        if self.is_direct_verified and self.direct_master_url and self.direct_master_url not in candidate_urls:
            candidate_urls.append(self.direct_master_url)

        headers = self._get_common_headers()

        for base_url in candidate_urls:
            # まず /api/ha/status で認証付き死活確認 ＆ ハートビート送信
            status_url = f"{base_url}/api/ha/status"
            req = urllib.request.Request(status_url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        assigned_p = data.get("assigned_priority") or data.get("priority")
                        if assigned_p and isinstance(assigned_p, int) and assigned_p != self.priority:
                            logger.info(f"🔄 [Priority] Master assigned new Priority: {self.priority} -> {assigned_p}")
                            self.priority = assigned_p
                            self.fail_threshold = self._calc_fail_threshold(self.priority)
                            logger.info(f"⏱️ [Failover] New failover threshold: {self.fail_threshold} checks ({self.fail_threshold * self.check_interval:.0f}s)")

                        # Active Handshake: Master のローカルIPに対する暗号的・実体照合直接検証
                        target_instance_id = data.get("master_instance_id")
                        master_local_ips = data.get("master_local_ips", [])
                        master_port = data.get("master_port", 8088)
                        if target_instance_id and master_local_ips:
                            self.master_instance_id = target_instance_id
                            self.cached_master_local_ips = master_local_ips
                            self.cached_master_port = master_port
                            self.verify_master_local_direct(master_local_ips, master_port, target_instance_id)

                        # 他ノード (Peer Standbys) の最新情報をキャッシュ更新
                        peers = data.get("cluster_nodes", [])
                        if isinstance(peers, list):
                            self.cluster_nodes = peers
                            self._save_cluster_nodes()

                        # Master が計画アップデート中の場合、フェイルオーバー判定を一時猶予（fail_count をリセット）
                        if data.get("is_updating") or data.get("updating"):
                            logger.info("⏸️ [HA Watchdog] Master が計画アップデート中 (updating: true) です。フェイルオーバーを猶予待機します。")
                            self.fail_count = 0

                        # Master のコード更新検知 & 自律アップデート (60秒クールダウン & ハッシュ永続化で再起動無限ループ防止)
                        now_ts = time.time()
                        master_code_hash = data.get("code_hash")
                        force_update = data.get("force_update", False)
                        if (now_ts - self.last_code_update_time) < 60.0:
                            pass
                        elif master_code_hash and (self.current_code_hash is None or master_code_hash != self.current_code_hash or force_update):
                            if self.current_code_hash is not None or force_update:
                                if force_update or self._code_hash_settled(master_code_hash, now_ts):
                                    logger.info(f"🔄 [HA Watchdog] Master code update detected ({self.current_code_hash[:10] if self.current_code_hash else 'initial'} -> {master_code_hash[:10]}). Triggering auto-update...")
                                    self.sync_code_snapshot(master_code_hash)
                            else:
                                self.current_code_hash = master_code_hash
                                self._save_code_hash(master_code_hash)
                        elif master_code_hash and master_code_hash == self.current_code_hash:
                            # 編集が元に戻った場合などは待ち状態を解除する (次の変更で待ち時間を最初から数え直す)
                            self._pending_code_hash = None

                        self._maybe_update_runtime_image(data, now_ts)

                        # Master からの強制キャッシュ同期シグナル検知 (WebUI手動トリガー)
                        force_cache_sync = data.get("force_cache_sync", False)
                        if force_cache_sync:
                            logger.info("📦 [HA Watchdog] Force cache sync signal received from Master! Triggering instant cache sync...")
                            self.sync_frequent_cache_snapshot()

                        # data/*.json 運用状態ファイル (共通辞書・Tierルーティング・話者キャッシュ等) の差分同期
                        remote_sf_hash = data.get("state_files_hash")
                        if remote_sf_hash and remote_sf_hash != self.last_remote_state_files_hash:
                            if self.sync_state_files_snapshot():
                                self.last_remote_state_files_hash = remote_sf_hash

                        return data.get("is_active", True)
                    elif resp.status == 410:
                        self._handle_revocation()
                        return False
            except urllib.error.HTTPError as e:
                if e.code == 410:
                    self._handle_revocation()
                    return False
                logger.debug(f"Master HA status check HTTP {e.code} via {base_url}: {e.reason}")
            except Exception as e:
                logger.debug(f"Master HA status check failed via {base_url}: {e}")

            # フォールバック: 通常の /health
            health_url = f"{base_url}/health"
            req_health = urllib.request.Request(health_url, headers=headers)
            try:
                with urllib.request.urlopen(req_health, timeout=4.0) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        is_ok = data.get("status") == "ok"
                        bot_ready = data.get("bot", {}).get("is_ready", False)
                        return is_ok and bot_ready
                    elif resp.status == 410:
                        self._handle_revocation()
                        return False
            except urllib.error.HTTPError as e:
                if e.code == 410:
                    self._handle_revocation()
                    return False
                logger.debug(f"Master health check failed via {base_url}: {e}")
            except Exception as e:
                logger.debug(f"Master health check failed via {base_url}: {e}")

        # もし WAN経由が失敗したが、キャッシュされた master_local_ips がある場合、直通検証をオンデマンド試行
        if not self.is_direct_verified and self.cached_master_local_ips and self.master_instance_id:
            if self.verify_master_local_direct(self.cached_master_local_ips, self.cached_master_port, self.master_instance_id):
                logger.info("🟢 [HA Watchdog] Recovered direct connection to Master via cached LAN IPs!")
                return True

        return False

    def _handle_revocation(self):
        """Master からの登録解除・自律停止指令を受信した際の安全停止"""
        logger.critical("🛑 [HA Watchdog] Master から自律停止・登録解除指令 (HTTP 410 Gone / Revoked) を受信しました。")
        logger.critical("🛑 スプリットブレイン (多重昇格) 防止のため、Watchdog を直ちに安全停止します。")
        self.running = False
        sys.exit(0)

    def _get_cache_dirs(self) -> Tuple[Path, Path]:
        base_dir = self.db_path.parent.parent
        cloud_dir = base_dir / "cache"
        local_dir = base_dir / "cache_voicevox"
        cloud_dir.mkdir(parents=True, exist_ok=True)
        local_dir.mkdir(parents=True, exist_ok=True)
        return cloud_dir, local_dir

    def _enforce_local_cache_limits(self, emergency: bool = False) -> int:
        """
        Slave Standby 待機中であってもディスク空き容量枯渇を自律的に防止する LRU クリーンアップ。
        ホストディスク空き容量 (shutil.disk_usage) を常時監視し、安全マージンを下回る場合や
        config.yaml の設定上限を超過した場合に古い .wav を削除する。
        自前のエンジンで作り直せる Local を先に減らし、API の利用枠を使う Cloud は最後にする。
        """
        total_deleted = 0
        cloud_dir, local_dir = self._get_cache_dirs()
        limits = load_cache_limits()
        target_dirs = [("Local", local_dir, limits.voicevox_cache_max_size_bytes, limits.voicevox_cache_target_size_bytes),
                       ("Cloud", cloud_dir, limits.cache_max_size_bytes, limits.cache_target_size_bytes)]

        check_path = self.db_path.parent if self.db_path.parent.exists() else Path("/")
        try:
            usage = shutil.disk_usage(check_path)
            disk_total = usage.total
            disk_free = usage.free
        except Exception:
            disk_total, disk_free = 0, 0

        # 緊急時: 少なくとも1.5GBまたは総容量の8%の空きを強制確保
        min_reserve = max(1536 * 1024 * 1024, int(disk_total * 0.08)) if emergency else min_free_reserve_bytes(disk_total)

        for label, d_path, cfg_max, cfg_target in target_dirs:
            if not d_path.exists():
                continue
            try:
                entries: List[Tuple[Path, float, int]] = []
                cur_size = 0
                with os.scandir(d_path) as it:
                    for entry in it:
                        if entry.is_file(follow_symlinks=False) and entry.name.endswith(".wav"):
                            try:
                                st = entry.stat()
                                cur_size += st.st_size
                                entries.append((Path(entry.path), st.st_mtime, st.st_size))
                            except OSError:
                                pass

                # ディスク空き容量に基づく動的上限
                if disk_total > 0:
                    usable = max(64 * 1024 * 1024, cur_size + disk_free - min_reserve)
                    eff_max = min(cfg_max, usable)
                    ratio = cfg_target / float(cfg_max) if cfg_max > 0 else 0.85
                    eff_target = min(cfg_target, int(eff_max * ratio))
                else:
                    eff_max, eff_target = cfg_max, cfg_target

                if cur_size > eff_max or (emergency and disk_free < min_reserve):
                    logger.warning(
                        f"🧹 [HA Cache Guard] {label} cache ({cur_size / (1024**3):.2f}GB) exceeded effective limit "
                        f"({eff_max / (1024**3):.2f}GB). Pruning to {eff_target / (1024**3):.2f}GB (Free: {disk_free / (1024**3):.2f}GB)..."
                    )
                    entries.sort(key=lambda x: x[1])  # 古い順
                    for fpath, _mtime, fsize in entries:
                        if cur_size <= eff_target and disk_free >= min_reserve:
                            break
                        try:
                            fpath.unlink(missing_ok=True)
                            cur_size -= fsize
                            disk_free += fsize
                            total_deleted += 1
                        except OSError:
                            pass
            except Exception as e:
                logger.debug(f"[HA Cache Guard] Error checking {label} cache: {e}")

        return total_deleted

    def sync_db_snapshot(self) -> bool:
        """Master の /api/ha/db_snapshot から SQLite バックアップをプル同期 (LAN直通優先 & WAN自動フォールバック)"""
        if not self.master_url or not self.ha_secret:
            return False

        # 事前空き容量チェック: 1GB 未満なら先にキャッシュを緊急削減して DB 用領域を死守
        try:
            usage = shutil.disk_usage(self.db_path.parent if self.db_path.parent.exists() else Path("/"))
            if usage.free < 1024 * 1024 * 1024:
                logger.warning(f"⚠️ [HA DB Guard] Disk free space low ({usage.free / (1024**2):.1f}MB). Running emergency cache prune before DB sync.")
                self._enforce_local_cache_limits(emergency=True)
        except Exception:
            pass

        # LAN直通接続が検証済みならローカルURLを優先、未検証またはエラー時は外部マスターURLを使用
        primary_url = self.direct_master_url if (self.is_direct_verified and self.direct_master_url) else self.master_url
        candidate_urls = [primary_url]
        if primary_url != self.master_url:
            candidate_urls.append(self.master_url)

        headers = self._get_common_headers()
        if self.last_db_hash:
            headers["If-None-Match"] = f'"{self.last_db_hash}"'

        for base_url in candidate_urls:
            sync_url = f"{base_url}/api/ha/db_snapshot"
            req = urllib.request.Request(sync_url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    if resp.status == 304:
                        logger.debug(f"DB snapshot unchanged (304 Not Modified) via {base_url}.")
                        self.last_sync_time = time.time()
                        return True

                    if resp.status == 410:
                        self._handle_revocation()
                        return False

                    if resp.status != 200:
                        logger.warning(f"DB snapshot sync failed with HTTP {resp.status} via {base_url}")
                        continue

                    compressed = resp.read()
                    raw_bytes = gzip.decompress(compressed)

                    # SQLite3 有効性検証 (破損ファイルの誤上書き防止)
                    if not raw_bytes.startswith(b"SQLite format 3\x00"):
                        logger.error(f"❌ Corrupted DB payload received from {base_url} (header mismatch). Aborting sync.")
                        continue

                    sha256 = hashlib.sha256(raw_bytes).hexdigest()

                    # ハッシュが同じなら書き込みスキップ
                    if sha256 == self.last_db_hash and self.db_path.exists():
                        self.last_sync_time = time.time()
                        return True

                    # 一時ファイルへ保存しアトミック配置
                    self.db_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp_target = self.db_path.with_suffix(".db.sync_tmp")
                    tmp_target.write_bytes(raw_bytes)
                    tmp_target.replace(self.db_path)

                    # 単一整合性DBとして読み込ませるため古い WAL/SHM を掃除
                    wal_file = self.db_path.with_name(f"{self.db_path.name}-wal")
                    shm_file = self.db_path.with_name(f"{self.db_path.name}-shm")
                    if wal_file.exists():
                        wal_file.unlink(missing_ok=True)
                    if shm_file.exists():
                        shm_file.unlink(missing_ok=True)

                    self.last_db_hash = sha256
                    self.last_sync_time = time.time()
                    logger.info(f"✨ DB snapshot synchronized successfully via {base_url}! (Size: {len(raw_bytes)} bytes, Hash: {sha256[:10]}...)")
                    # 最新暗号化DBからトークン等を動的ロード (Zero-Config)
                    self.refresh_credentials_from_db()
                    return True
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    self.last_sync_time = time.time()
                    return True
                if e.code == 410:
                    self._handle_revocation()
                    return False
                logger.warning(f"DB sync HTTP error via {base_url}: {e.code} {e.reason}")
            except Exception as e:
                logger.warning(f"DB sync error via {base_url}: {e}")
                if base_url == self.direct_master_url and self.is_direct_verified:
                    logger.info("Direct LAN sync failed, will attempt WAN fallback.")
                    self.is_direct_verified = False

        return False

    def sync_state_files_snapshot(self) -> bool:
        """Master の /api/ha/state_files_snapshot から data/*.json 運用状態ファイルをアトミック同期"""
        if not self.master_url or not self.ha_secret:
            return False

        primary_url = self.direct_master_url if (self.is_direct_verified and self.direct_master_url) else self.master_url
        candidate_urls = [primary_url]
        if primary_url != self.master_url:
            candidate_urls.append(self.master_url)

        headers = self._get_common_headers()
        if self.last_state_files_etag:
            headers["If-None-Match"] = f'"{self.last_state_files_etag}"'

        data_dir = self.db_path.parent
        data_dir.mkdir(parents=True, exist_ok=True)

        for base_url in candidate_urls:
            sync_url = f"{base_url}/api/ha/state_files_snapshot"
            req = urllib.request.Request(sync_url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    if resp.status == 304:
                        return True
                    if resp.status == 410:
                        self._handle_revocation()
                        return False
                    if resp.status != 200:
                        continue

                    compressed = resp.read()
                    raw_bytes = gzip.decompress(compressed)
                    payload = json.loads(raw_bytes.decode("utf-8"))
                    files_map = payload.get("files") if isinstance(payload, dict) else None
                    if not isinstance(files_map, dict):
                        continue

                    updated_count = 0
                    for fname, content in files_map.items():
                        if fname not in self.ALLOWED_STATE_FILES or not isinstance(content, str):
                            continue
                        try:
                            json.loads(content)
                        except Exception:
                            continue
                        dest = data_dir / fname
                        if dest.is_file():
                            try:
                                if dest.read_text(encoding="utf-8") == content:
                                    continue
                            except Exception:
                                pass
                        tmp_f = data_dir / f".{fname}.ha_tmp"
                        tmp_f.write_text(content, encoding="utf-8")
                        tmp_f.replace(dest)
                        updated_count += 1

                    etag = (resp.headers.get("ETag") or resp.headers.get("X-State-Files-Hash") or "").strip('"')
                    if etag:
                        self.last_state_files_etag = etag
                    if updated_count > 0:
                        logger.info(f"✨ [HA Watchdog] Synchronized {updated_count} state JSON file(s) from Master ({base_url}).")
                    return True
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    return True
                if e.code == 410:
                    self._handle_revocation()
                    return False
                logger.debug(f"State files sync HTTP {e.code} via {base_url}: {e.reason}")
            except Exception as e:
                logger.debug(f"State files sync failed via {base_url}: {e}")

        return False

    def sync_frequent_cache_snapshot(self) -> bool:
        """
        Master の /api/ha/frequent_cache_snapshot から再利用実績のある音声キャッシュをストリーミング同期。
        256MB コンテナでも安全に動作するよう一時ファイル経由で展開し、ディスク空き容量を厳格管理。
        """
        if not self.master_url or not self.ha_secret:
            return False

        primary_url = self.direct_master_url if (self.is_direct_verified and self.direct_master_url) else self.master_url
        candidate_urls = [primary_url]
        if primary_url != self.master_url:
            candidate_urls.append(self.master_url)

        headers = self._get_common_headers()
        cloud_cache_dir, local_cache_dir = self._get_cache_dirs()

        # 現在の空き容量をヘッダーでMasterへ通知
        try:
            usage = shutil.disk_usage(cloud_cache_dir)
            headers["X-HA-Disk-Free-Bytes"] = str(usage.free)
        except Exception:
            pass

        for base_url in candidate_urls:
            sync_url = f"{base_url}/api/ha/frequent_cache_snapshot"
            req = urllib.request.Request(sync_url, headers=headers)
            tmp_archive_file = None
            try:
                with urllib.request.urlopen(req, timeout=45.0) as resp:
                    if resp.status == 410:
                        self._handle_revocation()
                        return False
                    if resp.status != 200:
                        continue

                    content_type = resp.headers.get("Content-Type", "")
                    if "gzip" not in content_type:
                        logger.debug("No frequent cache archive returned from Master.")
                        self.last_cache_sync_time = time.time()
                        return True

                    # 64KB チャンクで一時ファイルへストリーミング保存 (メモリ消費ゼロ & OOM防止)
                    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tf:
                        tmp_archive_file = tf.name
                        shutil.copyfileobj(resp, tf, length=64 * 1024)

                    extracted_count = 0
                    with tarfile.open(tmp_archive_file, mode="r:gz") as tar:
                        for member in tar.getmembers():
                            safe_name = Path(member.name).name
                            if not safe_name or ".." in safe_name:
                                continue

                            if member.name.startswith("cloud/"):
                                target_file = cloud_cache_dir / safe_name
                            elif member.name.startswith("local/"):
                                target_file = local_cache_dir / safe_name
                            else:
                                continue

                            f = tar.extractfile(member)
                            if f is not None:
                                target_file.write_bytes(f.read())
                                extracted_count += 1

                    self.last_cache_sync_time = time.time()
                    archive_sz = os.path.getsize(tmp_archive_file) if os.path.exists(tmp_archive_file) else 0
                    logger.info(f"✨ [HA Watchdog] Synced {extracted_count} frequent cache files ({archive_sz} bytes) via {base_url}!")

                    # 同期完了後に自律 LRU クリーンアップを実行
                    self._enforce_local_cache_limits()
                    return True
            except Exception as e:
                logger.warning(f"Frequent cache sync error via {base_url}: {e}")
            finally:
                if tmp_archive_file and os.path.exists(tmp_archive_file):
                    try:
                        os.unlink(tmp_archive_file)
                    except OSError:
                        pass

        return False

    def sync_code_snapshot(self, master_hash: str) -> bool:
        """Master の /api/ha/code_snapshot から最新ソースコードをプルして自律再起動"""
        if not self.master_url or not self.ha_secret:
            return False

        # 連続更新を防ぐためのクールダウン (60秒)
        now = time.time()
        if now - self.last_code_update_time < 60.0:
            return False

        primary_url = self.direct_master_url if (self.is_direct_verified and self.direct_master_url) else self.master_url
        candidate_urls = [primary_url]
        if primary_url != self.master_url:
            candidate_urls.append(self.master_url)

        headers = self._get_common_headers()
        if self.current_code_hash:
            headers["If-None-Match"] = f'"{self.current_code_hash}"'

        for base_url in candidate_urls:
            sync_url = f"{base_url}/api/ha/code_snapshot"
            req = urllib.request.Request(sync_url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=30.0) as resp:
                    if resp.status == 304:
                        self.current_code_hash = master_hash
                        return True

                    if resp.status == 410:
                        self._handle_revocation()
                        return False

                    if resp.status != 200:
                        logger.warning(f"Code snapshot sync failed with HTTP {resp.status} via {base_url}")
                        continue

                    compressed = resp.read()
                    code_hash = resp.headers.get("X-Code-Hash", master_hash)

                    # 解凍先ディレクトリの決定 (コンテナ内 /app/src またはローカル src)
                    custom_src = os.getenv("TTSBOT_SRC_DIR", "").strip()
                    if custom_src:
                        target_src = Path(custom_src)
                    else:
                        target_src = Path(__file__).resolve().parent
                        if target_src.name != "src":
                            target_src = target_src.parent / "src"

                    # 壊れたコードによるクラッシュループを防ぐため、まず一時ディレクトリへ安全展開
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        tmp_src = Path(tmp_dir) / "src"
                        tmp_src.mkdir(parents=True, exist_ok=True)
                        buf = io.BytesIO(compressed)
                        with tarfile.open(fileobj=buf, mode="r:gz") as tar:
                            for member in tar.getmembers():
                                parts = Path(member.name).parts
                                if parts and parts[0] == "src":
                                    rel_path = Path(*parts[1:])
                                else:
                                    rel_path = Path(member.name)
                                dest_path = tmp_src / rel_path
                                if ".." in dest_path.parts:
                                    continue
                                if member.isdir():
                                    dest_path.mkdir(parents=True, exist_ok=True)
                                elif member.isfile():
                                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                                    f = tar.extractfile(member)
                                    if f:
                                        dest_path.write_bytes(f.read())

                        # 展開された全Pythonファイルの構文正当性を検証 (Gate 2)
                        syntax_ok = True
                        for py_f in tmp_src.rglob("*.py"):
                            try:
                                py_compile.compile(str(py_f), doraise=True)
                            except py_compile.PyCompileError as pe:
                                logger.error(f"❌ [HA Watchdog] Downloaded code contains syntax error in {py_f.name}: {pe}. Aborting reload to prevent crash loop!")
                                syntax_ok = False
                                break

                        if not syntax_ok:
                            return False

                        # 構文検証合格: 本番ディレクトリへ配置 & Master から削除された旧ファイルを安全掃除
                        target_src.mkdir(parents=True, exist_ok=True)
                        new_rel_files = set()
                        for item in tmp_src.rglob("*"):
                            if item.is_file():
                                rel = item.relative_to(tmp_src)
                                new_rel_files.add(rel.as_posix())
                                dest = target_src / rel
                                dest.parent.mkdir(parents=True, exist_ok=True)
                                dest.write_bytes(item.read_bytes())

                        for old_item in list(target_src.rglob("*")):
                            if not old_item.is_file() or "__pycache__" in old_item.parts or old_item.suffix in (".pyc", ".pyo"):
                                continue
                            old_rel = old_item.relative_to(target_src).as_posix()
                            if old_rel not in new_rel_files and old_item.suffix in (".py", ".html", ".js", ".css"):
                                try:
                                    old_item.unlink(missing_ok=True)
                                except Exception:
                                    pass

                    self.current_code_hash = code_hash
                    self.last_code_update_time = now
                    self._save_code_hash(code_hash)
                    self._save_last_code_update_time(now)
                    logger.info(f"✨ [HA Watchdog] Source code verified and synchronized successfully via {base_url}! (Hash: {code_hash[:10]}...)")
                    logger.info("🔄 [HA Watchdog] Reloading watchdog process to apply latest code...")

                    # プロセス自律リロード (メモリ上書き再起動)
                    os.execv(sys.executable, [sys.executable] + sys.argv)
                    return True
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    self.current_code_hash = master_hash
                    self.last_code_update_time = now
                    self._save_code_hash(master_hash)
                    self._save_last_code_update_time(now)
                    logger.info("✓ [HA Watchdog] Source code is already up-to-date (304 Not Modified).")
                    return True
                if e.code == 410:
                    self._handle_revocation()
                    return False
                logger.error(f"Failed to synchronize code snapshot from Master via {base_url} (HTTP {e.code}): {e}")
            except Exception as e:
                logger.error(f"Failed to synchronize code snapshot from Master via {base_url}: {e}")
        return False

    @staticmethod
    def _compose_file_args() -> List[str]:
        """Slave 用 Compose ファイルが存在すれば -f を明示する"""
        for candidate in ("docker-compose.slave.yml", "/app/docker-compose.slave.yml"):
            if os.path.exists(candidate):
                return ["-f", candidate]
        return []

    def is_slave_containers_running(self) -> bool:
        """Docker Socket 上で Slave 側の app または ttsbot 専用 tunnel が稼働中か実測する"""
        try:
            return bool(self.docker.is_available() and self.docker.has_running_active_containers())
        except Exception as e:
            logger.debug(f"Failed to check running slave containers: {e}")
            return False

    async def _reconcile_initial_state(self) -> None:
        """起動直後（OS再起動・コンテナ再起動・os.execv リロード後）に実コンテナ状態から current_state を復元"""
        if self.is_slave_containers_running():
            if self.current_state != "active":
                logger.warning(
                    "🔍 [HA State Reconcile] Detected running Slave app/tunnel containers at startup! "
                    "Synchronizing state 'standby' -> 'active' so preempt failback or split-brain guard will act."
                )
            self.current_state = "active"

    async def promote_to_active(self):
        """Slave を ACTIVE に昇格 (Docker で app コンテナ、および設定時は tunnel コンテナを起動)"""
        logger.warning("🚨 [FAILOVER] Master outage detected! Promoting Slave to ACTIVE...")

        # 0. 昇格直前にローカル暗号化DBから最新認証情報 (Tunnel Token 等) を再確認
        self.refresh_credentials_from_db()

        promoted = False
        target_services = ["app"]
        if self.has_tunnel:
            target_services.append("tunnel")

        # 1. Docker CLI による起動 (--profile active で app および tunnel を一括起動)
        try:
            cmd_env = os.environ.copy()
            if self.tunnel_token:
                cmd_env["CLOUDFLARE_TUNNEL_TOKEN"] = self.tunnel_token
            compose_args = self._compose_file_args()
            proc = await asyncio.create_subprocess_exec(
                "docker", "compose", *compose_args, "--profile", "active", "up", "-d", *target_services,
                env=cmd_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode == 0:
                logger.info(f"✓ [Docker Compose] {target_services} container(s) started successfully.")
                promoted = True
            else:
                logger.warning(
                    f"⚠️ [Docker Compose] 'docker compose up' failed (exit code {proc.returncode}): "
                    f"{stderr.decode().strip() if stderr else 'unknown error'}. Falling back to Docker Socket API..."
                )
        except FileNotFoundError:
            logger.info("ℹ️ [Docker CLI] docker command not found inside container. Using Docker Socket API fallback...")
        except Exception as e:
            logger.debug(f"Docker compose CLI exec failed: {e}")

        # 2. Unix Socket による直接起動 (CLI が無い環境のフォールバック)
        if not promoted and self.docker.is_available():
            logger.info("🔧 Attempting container startup via Docker Socket API (/var/run/docker.sock)...")
            containers = self.docker.find_app_containers()
            if not containers:
                logger.warning("⚠️ [Docker Socket] No existing 'app' containers found matching filter! Ensure 'app' container was created.")
            started_app = False
            for c in containers:
                c_id = c.get("Id", "")
                if self.docker.start_container(c_id):
                    logger.info(f"✓ [Docker Socket] Started app container: {c_id[:12]}")
                    started_app = True

            if self.has_tunnel:
                tunnel_containers = self.docker.find_tunnel_containers()
                started_tunnel = False
                if tunnel_containers:
                    for c in tunnel_containers:
                        c_id = c.get("Id", "")
                        if self.tunnel_token:
                            c_info = self.docker.inspect_container(c_id)
                            if c_info is not None:
                                env_list = c_info.get("Config", {}).get("Env", []) or []
                                if f"TUNNEL_TOKEN={self.tunnel_token}" not in env_list:
                                    new_tid = self.docker.ensure_tunnel_container(self.tunnel_token)
                                    if new_tid:
                                        c_id = new_tid
                        if self.docker.start_container(c_id):
                            logger.info(f"✓ [Docker Socket] Started tunnel container: {c_id[:12]}")
                            started_tunnel = True
                elif self.tunnel_token:
                    # 既存コンテナが無く、トークンが存在する場合は動的作成して起動
                    t_id = self.docker.ensure_tunnel_container(self.tunnel_token)
                    if t_id and self.docker.start_container(t_id):
                        logger.info(f"✓ [Docker Socket] Created and started dynamic tunnel container: {t_id[:12]}")
                        started_tunnel = True
                if not started_tunnel and not tunnel_containers:
                    logger.warning("⚠️ [Docker Socket] No 'tunnel' container found or created!")

            if started_app:
                promoted = True

        if promoted:
            self.current_state = "active"
            logger.info(
                f"🎉 Slave is now ACTIVE! Discord Gateway and VC connections taken over "
                f"(Tunnel: {'ENABLED' if self.has_tunnel else 'DISABLED'})."
            )
        else:
            logger.error("❌ Failed to start app/tunnel containers during promotion! Will retry monitoring Master.")
            self.fail_count = 0

    async def demote_to_standby(self):
        """Slave を STANDBY に降格 (Master 復旧時の自動プリエンプト: app および稼働中 tunnel を確実停止)"""
        logger.info("✨ [PREEMPT] Master is healthy again (/health 200 OK)! Demoting Slave to STANDBY...")

        demoted = False
        target_services = ["app"]
        should_stop_tunnel = bool(self.has_tunnel)
        tunnel_containers: list = []
        if self.docker.is_available():
            tunnel_containers = self.docker.find_tunnel_containers()
            if any(self.docker.is_container_running(c) for c in tunnel_containers):
                should_stop_tunnel = True
        if should_stop_tunnel:
            target_services.append("tunnel")

        # 1. Docker CLI による停止
        try:
            compose_args = self._compose_file_args()
            proc = await asyncio.create_subprocess_exec(
                "docker", "compose", *compose_args, "--profile", "active", "stop", *target_services,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode == 0:
                logger.info(f"✓ [Docker Compose] {target_services} container(s) stopped successfully.")
                demoted = True
        except FileNotFoundError:
            logger.info("ℹ️ [Docker CLI] docker command not found inside container. Using Docker Socket API fallback...")
        except Exception as e:
            logger.debug(f"Docker compose CLI stop failed: {e}")

        # 2. Unix Socket による直接停止 (CLI 不在時、または CLI 後に未停止コンテナが残存するケースの念押し)
        if self.docker.is_available() and (not demoted or self.docker.has_running_active_containers()):
            containers = list(self.docker.find_app_containers())
            if not tunnel_containers:
                tunnel_containers = self.docker.find_tunnel_containers()
            if should_stop_tunnel or any(self.docker.is_container_running(c) for c in tunnel_containers):
                containers.extend(tunnel_containers)
            for c in containers:
                c_id = c.get("Id", "")
                if c_id and self.docker.stop_container(c_id, timeout_sec=5):
                    logger.info(f"✓ [Docker Socket] Stopped container: {c_id[:12]}")
                    demoted = True

        self.current_state = "standby"
        self.fail_count = 0
        logger.info("💤 Slave is now in STANDBY mode. Monitoring Master...")

    async def run_loop(self):
        """メイン監視・同期ループ"""
        logger.info("======================================================")
        logger.info("  TTSBot Slave (Standby) Watchdog Started")
        logger.info(f"  Master URL     : {self.master_url or '(Not set)'}")
        logger.info(f"  Check Interval : {self.check_interval}s")
        logger.info(f"  Fail Threshold : {self.fail_threshold} consecutive fails")
        logger.info(f"  Sync Interval  : {self.sync_interval}s")
        logger.info(f"  Local DB       : {self.db_path}")
        logger.info("======================================================")

        if not self.master_url:
            logger.error("FATAL: TTSBOT_MASTER_URL is not set. Please specify Master URL.")
            return

        # 起動直後（OS再起動 / コンテナ再起動 / os.execv 自律リロード後）の実コンテナ状態を復元
        await self._reconcile_initial_state()

        # 起動時に LAN 直通を判定 (LAN で繋がれば LAN、無理なら WAN)
        self.probe_master_route_at_startup()

        # 初回起動時に即座に初回DBプル＆運用状態JSONプルを試行
        logger.info("Initiating first DB & state files snapshot synchronization from Master...")
        self.sync_db_snapshot()
        self.sync_state_files_snapshot()

        while self.running:
            try:
                loop = asyncio.get_running_loop()
                is_healthy = await loop.run_in_executor(None, self.is_master_healthy)

                if is_healthy:
                    self.fail_count = 0

                    # Master が健全なのに Slave が Active（または実コンテナが稼働中）の場合は即座に降格 (Preempt Demote to Master)
                    slave_running = await loop.run_in_executor(None, self.is_slave_containers_running)
                    if self.current_state == "active" or slave_running:
                        if slave_running and self.current_state != "active":
                            logger.warning(
                                "🛑 [PREEMPT] Detected running Slave app/tunnel containers despite Master being healthy! Triggering failback demotion..."
                            )
                        await self.demote_to_standby()

                    # 定期 DB 同期
                    now = time.time()
                    if now - self.last_sync_time >= self.sync_interval:
                        await loop.run_in_executor(None, self.sync_db_snapshot)

                    # 定期キャッシュ容量ガード (1時間ごと): Standby 待機中でも Slave ディスク容量を自律保全
                    if now - getattr(self, "last_cache_enforce_time", 0.0) >= 3600.0:
                        self.last_cache_enforce_time = now
                        await loop.run_in_executor(None, self._enforce_local_cache_limits)

                    # 早朝 (JST 05:00 〜 05:30) の日次キャッシュ自動同期 (1日1回)
                    jst_now = datetime.now(timezone(timedelta(hours=9)))
                    today_str = jst_now.strftime("%Y-%m-%d")
                    if jst_now.hour == 5 and jst_now.minute <= 30:
                        if getattr(self, "last_cache_sync_date", "") != today_str:
                            logger.info(f"🌅 [HA Watchdog] Early morning daily cache sync triggered (JST {jst_now.strftime('%H:%M:%S')})...")
                            cache_ok = await loop.run_in_executor(None, self.sync_frequent_cache_snapshot)
                            if cache_ok:
                                self.last_cache_sync_date = today_str

                else:
                    self.fail_count += 1
                    logger.warning(
                        f"⚠️ Master health check failed ({self.fail_count}/{self.fail_threshold})"
                    )

                    # 【多重昇格調停フェイルセーフ】
                    # 万が一、自身が Active の状態で、より優先度の高い上位ノード (Priority 1 など) も Active になっている場合、
                    # 劣後ノード (Priority 2) である自身を直ちに Standby へ自動降格 (Preempt Demote) してスプリットブレインを解消
                    if self.current_state == "active" and self.priority > 1:
                        is_higher_active = await loop.run_in_executor(None, self.is_higher_priority_active)
                        if is_higher_active:
                            logger.warning(
                                f"🛑 [Split-Brain Resolver] Higher-priority peer is ACTIVE! "
                                f"Demoting this node (Priority {self.priority}) to STANDBY immediately to resolve conflict."
                            )
                            await self.demote_to_standby()
                            continue

                    # 閾値到達 & 現在 Standby ならば昇格判定
                    if self.fail_count >= self.fail_threshold and self.current_state == "standby":
                        # 0. 【LAN直通 Last-ditch 検証】WAN障害 (Cloudflare Tunnel瞬断/502 Bad Gateway) による誤昇格の完全防止
                        if self.is_direct_verified and self.direct_master_url:
                            logger.info(f"🔍 [Split-Brain Guard] Pre-promotion check: Verifying if Master is alive via LAN ({self.direct_master_url})...")
                            is_master_lan_ok = await loop.run_in_executor(None, self.is_master_healthy)
                            if is_master_lan_ok:
                                logger.warning(
                                    f"🛡️ [Split-Brain Guard] Master is responding via LAN direct connection ({self.direct_master_url})! "
                                    "The outage is restricted to WAN/Tunnel. Suppressing promotion to prevent split-brain."
                                )
                                self.fail_count = 0
                                continue

                        # 1. 外向きインターネット疎通の確認
                        has_net = await loop.run_in_executor(None, self.check_internet_connectivity)
                        if not has_net:
                            logger.error(
                                "🚫 Outbound internet connectivity check failed on Slave. "
                                "Suppressing promotion to avoid false failover during local network outage."
                            )
                            continue

                        # 2. Priority > 1 (第2待機系以降) の場合、昇格直前に上位ノード (Priority 1) や Master を直接相互検証
                        if self.priority > 1:
                            logger.info(
                                f"🔍 [Priority {self.priority} Standby] Pre-promotion verification: "
                                "Checking if higher-priority peer (Priority 1) or Master is active..."
                            )
                            is_master_ok = await loop.run_in_executor(None, self.is_master_healthy)
                            is_higher_ok = await loop.run_in_executor(None, self.is_higher_priority_active)
                            if is_master_ok or is_higher_ok:
                                logger.info(
                                    "🛡️ [Split-Brain Guard] Active peer/Master detected! "
                                    "Suppressing promotion to keep this node in standby."
                                )
                                self.fail_count = 0
                                continue

                        await self.promote_to_active()

            except Exception as e:
                logger.error(f"Unexpected error in Watchdog loop: {e}", exc_info=True)

            # ジッター (0.1〜0.8s の揺らぎ) を付与して複数ノードのチェックタイミング同期・衝突を分散
            jitter = random.uniform(0.1, 0.8)
            await asyncio.sleep(self.check_interval + jitter)


def main():
    watchdog = HAWatchdog()
    try:
        asyncio.run(watchdog.run_loop())
    except KeyboardInterrupt:
        logger.info("HA Watchdog received shutdown signal. Exiting.")


if __name__ == "__main__":
    main()
