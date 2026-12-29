"""Hayamimi Live (madpiero/hayamimi-cloud) Master 本機デプロイヤー & 共通バリデータ。

- Master コンテナ内に docker CLI が無いため、`/var/run/docker.sock` を aiohttp UnixConnector で直接操作する。
- `tunnel` (cloudflared) は含めず、`hayamimi-cloud` 単体コンテナ (`ttsworker-hayamimi`) のみを独立管理する。
- 既存モデルボリューム (`ttsbot-hayamimi_data`, `ttsbot-hayamimi_models`) は停止時も保持する。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import socket
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import aiohttp

logger = logging.getLogger(__name__)

HAYAMIMI_DEFAULT_IMAGE = "madpiero/hayamimi-cloud:latest"
HAYAMIMI_CONTAINER_NAME = "ttsworker-hayamimi"
HAYAMIMI_DEFAULT_PORT = 8833
HAYAMIMI_MIN_AGENT_VERSION = "3.15.21"
HAYAMIMI_DATA_VOLUME = "ttsbot-hayamimi_data"
HAYAMIMI_MODELS_VOLUME = "ttsbot-hayamimi_models"
DOCKER_SOCKET_PATH = "/var/run/docker.sock"

_RE_IMAGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}$")
_RE_CTRL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def validate_hayamimi_image_ref(image_ref: Optional[str]) -> str:
    """Docker イメージ参照文字列を厳密検証（インジェクション・パストラバーサル防止）。"""
    raw = str(image_ref or "").strip()
    if not raw:
        return HAYAMIMI_DEFAULT_IMAGE
    if ".." in raw or not _RE_IMAGE_REF.match(raw):
        raise ValueError("不正な Docker イメージ名です。")
    return raw


def parse_image_repo_tag(image_ref: str) -> Tuple[str, str]:
    """`repo:tag` または `repo@sha256:...` を安全に `(fromImage, tag)` へ分解する。"""
    clean = validate_hayamimi_image_ref(image_ref)
    if "@sha256:" in clean:
        repo, digest = clean.split("@", 1)
        return repo, f"@{digest}"
    last_slash = clean.rfind("/")
    last_colon = clean.rfind(":")
    if last_colon > last_slash:
        return clean[:last_colon], clean[last_colon + 1:] or "latest"
    return clean, "latest"


def _sanitize_docker_logs(raw_bytes: bytes, max_lines: int = 30) -> List[str]:
    text = raw_bytes.decode("utf-8", errors="replace")
    lines: List[str] = []
    for line in text.splitlines():
        if len(line) >= 8 and ord(line[0]) in (0, 1, 2):
            line = line[8:]
        cleaned = _RE_CTRL_CHARS.sub("", line).strip("\r")
        if cleaned.strip():
            lines.append(cleaned)
    return lines[-max_lines:]


class HayamimiLocalDeployer:
    """Master 本機の Docker Socket を通じて `ttsworker-hayamimi` を管理するクラス。"""

    def __init__(self, socket_path: str = DOCKER_SOCKET_PATH) -> None:
        self.socket_path = socket_path
        self._deploy_lock = asyncio.Lock()
        self._deploy_task: Optional[asyncio.Task] = None
        self._deploy_state: Dict[str, Any] = {
            "state": "idle",
            "message": "",
            "error": "",
            "image_ref": HAYAMIMI_DEFAULT_IMAGE,
            "port": HAYAMIMI_DEFAULT_PORT,
            "started_at": 0.0,
            "finished_at": 0.0,
            "logs": [],
        }

    def is_docker_available(self) -> bool:
        return os.path.exists(self.socket_path)

    def _log(self, msg: str, state: Optional[str] = None, error: Optional[str] = None) -> None:
        ts = time.strftime("%H:%M:%S")
        logs = self._deploy_state.setdefault("logs", [])
        logs.append(f"[{ts}] {msg}")
        if len(logs) > 60:
            del logs[:-60]
        self._deploy_state["message"] = msg
        if state is not None:
            self._deploy_state["state"] = state
        if error is not None:
            self._deploy_state["error"] = error

    async def _docker_request(
        self,
        method: str,
        path: str,
        json_body: Optional[Dict[str, Any]] = None,
        timeout_sec: float = 30.0,
    ) -> Tuple[int, bytes]:
        connector = aiohttp.UnixConnector(path=self.socket_path)
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as sess:
            async with sess.request(method, f"http://localhost{path}", json=json_body) as resp:
                data = await resp.read()
                return resp.status, data

    async def probe_http_ready(self, host: str, port: int = HAYAMIMI_DEFAULT_PORT, timeout: float = 2.5) -> Dict[str, Any]:
        """`/login` へ GET し、Hayamimi Gateway が HTTP 応答可能か確認する。"""
        url = f"http://{host}:{int(port)}/login"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as sess:
                async with sess.get(url, allow_redirects=False) as resp:
                    if resp.status < 500:
                        return {"ready": True, "http_status": resp.status, "status": "ok"}
                    return {"ready": False, "http_status": resp.status, "status": f"http_{resp.status}"}
        except Exception:
            return {"ready": False, "status": "starting"}

    def resolve_master_ws_url(self, port: int = HAYAMIMI_DEFAULT_PORT, same_network: bool = True) -> str:
        """Master から Hayamimi コンテナへ接続するための WebSocket URL を返す。"""
        p = int(port or HAYAMIMI_DEFAULT_PORT)
        if same_network:
            return f"ws://{HAYAMIMI_CONTAINER_NAME}:{p}/ws/stream"
        host_ip = str(os.getenv("LOCAL_HOST_IP") or "").strip() or "127.0.0.1"
        return f"ws://{host_ip}:{p}/ws/stream"

    async def _detect_master_network(self) -> Optional[str]:
        """Master コンテナ自身が接続している Docker ネットワーク名を検出する。"""
        candidates = []
        hn = socket.gethostname().strip()
        if hn:
            candidates.append(hn)
        candidates.extend(["ttsbot-app-1", "ttsbot_app_1", "ttsbot-app"])
        for cname in candidates:
            try:
                status, raw = await self._docker_request("GET", f"/containers/{quote(cname, safe='')}/json", timeout_sec=5.0)
                if status != 200:
                    continue
                info = json.loads(raw.decode("utf-8", errors="replace"))
                nets = (info.get("NetworkSettings") or {}).get("Networks") or {}
                for net_name in nets.keys():
                    if net_name and net_name != "host" and net_name != "none":
                        return str(net_name)
            except Exception:
                continue
        return None

    async def _inspect_container(self) -> Optional[Dict[str, Any]]:
        if not self.is_docker_available():
            return None
        try:
            status, raw = await self._docker_request("GET", f"/containers/{HAYAMIMI_CONTAINER_NAME}/json", timeout_sec=5.0)
            if status == 200:
                return json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            pass
        return None

    async def get_status(self, include_logs: bool = False) -> Dict[str, Any]:
        info = await self._inspect_container()
        running = bool(info and ((info.get("State") or {}).get("Running") is True))
        image = str((info or {}).get("Config", {}).get("Image") or self._deploy_state.get("image_ref") or HAYAMIMI_DEFAULT_IMAGE)
        port = int(self._deploy_state.get("port") or HAYAMIMI_DEFAULT_PORT)
        if info:
            pb = ((info.get("HostConfig") or {}).get("PortBindings") or {}).get("8833/tcp") or []
            if pb and isinstance(pb[0], dict) and str(pb[0].get("HostPort") or "").isdigit():
                port = int(pb[0]["HostPort"])

        health: Dict[str, Any] = {"ready": False, "status": "stopped" if not running else "starting"}
        if running:
            probe = await self.probe_http_ready(HAYAMIMI_CONTAINER_NAME, port=port, timeout=2.0)
            if not probe.get("ready"):
                fallback_host = str(os.getenv("LOCAL_HOST_IP") or "").strip() or "127.0.0.1"
                probe = await self.probe_http_ready(fallback_host, port=port, timeout=2.0)
            health = probe

        dep_state = str(self._deploy_state.get("state") or "idle")
        tail_logs: List[str] = []
        if (include_logs or dep_state in ("pulling", "starting", "error")) and info is not None:
            try:
                l_status, l_raw = await self._docker_request(
                    "GET",
                    f"/containers/{HAYAMIMI_CONTAINER_NAME}/logs?stdout=true&stderr=true&tail=30",
                    timeout_sec=5.0,
                )
                if l_status == 200:
                    tail_logs = _sanitize_docker_logs(l_raw, max_lines=30)
            except Exception:
                pass

        same_net = bool(await self._detect_master_network())
        return {
            "node_id": "master_local",
            "docker_available": self.is_docker_available(),
            "running": running,
            "image": image,
            "port": port,
            "container_name": HAYAMIMI_CONTAINER_NAME,
            "suggested_ws_url": self.resolve_master_ws_url(port=port, same_network=same_net),
            "health": health,
            "deploy": dict(self._deploy_state),
            "container_logs": tail_logs,
        }

    async def start_deploy(
        self,
        image_ref: Optional[str] = None,
        port: int = HAYAMIMI_DEFAULT_PORT,
        on_ready_callback: Optional[Callable[[str], Any]] = None,
    ) -> Dict[str, Any]:
        if not self.is_docker_available():
            return {
                "success": False,
                "error": "Master コンテナに Docker Socket (/var/run/docker.sock) がマウントされていません。",
                "status_code": 503,
            }
        clean_image = validate_hayamimi_image_ref(image_ref)
        clean_port = max(1024, min(65535, int(port or HAYAMIMI_DEFAULT_PORT)))
        if self._deploy_lock.locked():
            return {
                "success": False,
                "error": "Hayamimi Live のデプロイが既に実行中です。",
                "status_code": 409,
            }

        self._deploy_state = {
            "state": "pulling",
            "message": "デプロイを開始しました...",
            "error": "",
            "image_ref": clean_image,
            "port": clean_port,
            "started_at": time.time(),
            "finished_at": 0.0,
            "logs": [],
        }
        self._deploy_task = asyncio.create_task(
            self._deploy_impl(clean_image, clean_port, on_ready_callback=on_ready_callback),
            name="hayamimi_local_deploy",
        )
        return {
            "success": True,
            "state": "pulling",
            "message": "Master 本機で Hayamimi Live のデプロイを開始しました。",
            "image_ref": clean_image,
            "port": clean_port,
        }

    async def _deploy_impl(
        self,
        image_ref: str,
        port: int,
        on_ready_callback: Optional[Callable[[str], Any]] = None,
    ) -> None:
        async with self._deploy_lock:
            try:
                repo, tag = parse_image_repo_tag(image_ref)
                self._log(f"Docker Hub からイメージを取得中 ({image_ref})...", state="pulling")
                if tag.startswith("@"):
                    pull_path = f"/images/create?fromImage={quote(repo + tag, safe='')}"
                else:
                    pull_path = f"/images/create?fromImage={quote(repo, safe='')}&tag={quote(tag, safe='')}"
                p_status, p_raw = await self._docker_request("POST", pull_path, timeout_sec=900.0)
                p_text = p_raw.decode("utf-8", errors="replace")
                if p_status >= 400 or '"error":' in p_text:
                    err_detail = p_text[-300:].strip()
                    raise RuntimeError(f"イメージ取得失敗 (HTTP {p_status}): {err_detail}")

                self._log("イメージ取得完了。既存コンテナを安全に置き換えています...", state="starting")
                await self._docker_request("DELETE", f"/containers/{HAYAMIMI_CONTAINER_NAME}?force=true", timeout_sec=30.0)

                net_name = await self._detect_master_network()
                create_body: Dict[str, Any] = {
                    "Image": image_ref,
                    "Env": [
                        "HAYAMIMI_DATA_DIR=/app/data",
                        "HAYAMIMI_MODELS_DIR=/app/models",
                        "HAYAMIMI_PORT=8833",
                        f"SESSION_SECRET_KEY={secrets.token_hex(32)}",
                    ],
                    "ExposedPorts": {"8833/tcp": {}},
                    "HostConfig": {
                        "Binds": [
                            f"{HAYAMIMI_DATA_VOLUME}:/app/data",
                            f"{HAYAMIMI_MODELS_VOLUME}:/app/models",
                        ],
                        "PortBindings": {
                            "8833/tcp": [{"HostIp": "0.0.0.0", "HostPort": str(port)}],
                        },
                        "Memory": 3500 * 1024 * 1024,
                        "MemoryReservation": 1000 * 1024 * 1024,
                        "RestartPolicy": {"Name": "unless-stopped"},
                    },
                }
                if net_name:
                    create_body["NetworkingConfig"] = {"EndpointsConfig": {net_name: {}}}

                c_status, c_raw = await self._docker_request(
                    "POST",
                    f"/containers/create?name={HAYAMIMI_CONTAINER_NAME}",
                    json_body=create_body,
                    timeout_sec=30.0,
                )
                if c_status not in (200, 201):
                    raise RuntimeError(f"コンテナ作成失敗 (HTTP {c_status}): {c_raw.decode('utf-8', errors='replace')[:240]}")
                cid = json.loads(c_raw.decode("utf-8")).get("Id") or HAYAMIMI_CONTAINER_NAME

                s_status, s_raw = await self._docker_request("POST", f"/containers/{cid}/start", timeout_sec=30.0)
                if s_status not in (200, 204, 304):
                    raise RuntimeError(f"コンテナ起動失敗 (HTTP {s_status}): {s_raw.decode('utf-8', errors='replace')[:240]}")

                probe_host = HAYAMIMI_CONTAINER_NAME if net_name else (str(os.getenv("LOCAL_HOST_IP") or "").strip() or "127.0.0.1")
                ws_url = self.resolve_master_ws_url(port=port, same_network=bool(net_name))
                self._log(f"コンテナ起動完了。初回モデル準備＆応答待機中 ({probe_host}:{port}, 最大300秒)...", state="starting")

                ready = False
                for _ in range(100):
                    await asyncio.sleep(3.0)
                    info = await self._inspect_container()
                    if not info or not ((info.get("State") or {}).get("Running") is True):
                        raise RuntimeError("Hayamimi コンテナが起動直後に停止しました。ログを確認してください。")
                    probe = await self.probe_http_ready(probe_host, port=port, timeout=2.0)
                    if probe.get("ready"):
                        ready = True
                        break

                if not ready:
                    self._deploy_state["finished_at"] = time.time()
                    self._log("起動待機がタイムアウトしました（初回モデル取得中の可能性があります）。", state="starting_slow")
                    return

                self._deploy_state["finished_at"] = time.time()
                self._log("Hayamimi Live の起動・疎通確認が完了しました！", state="running", error="")
                if on_ready_callback is not None:
                    res = on_ready_callback(ws_url)
                    if asyncio.iscoroutine(res):
                        await res
            except Exception as e:
                self._deploy_state["finished_at"] = time.time()
                err_msg = str(e)[:300]
                self._log(f"エラー: {err_msg}", state="error", error=err_msg)
                logger.error(f"[HayamimiDeploy] Local deploy failed: {err_msg}")

    async def stop(self) -> Dict[str, Any]:
        if not self.is_docker_available():
            return {"success": False, "error": "Docker Socket が利用できません。"}
        if self._deploy_lock.locked():
            return {"success": False, "error": "デプロイ処理中のため停止できません。"}
        await self._docker_request("POST", f"/containers/{HAYAMIMI_CONTAINER_NAME}/stop?t=10", timeout_sec=20.0)
        d_status, _ = await self._docker_request("DELETE", f"/containers/{HAYAMIMI_CONTAINER_NAME}?force=true", timeout_sec=20.0)
        if d_status in (200, 204, 404):
            self._log("Hayamimi Live コンテナを停止・削除しました（モデルキャッシュは保持）。", state="stopped", error="")
            return {"success": True, "state": "stopped"}
        return {"success": False, "error": f"停止削除に失敗しました (HTTP {d_status})"}
