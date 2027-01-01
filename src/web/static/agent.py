#!/usr/bin/env python3
"""
TTSBot Compute Worker 自律管理エージェント (tts-worker-agent) v2
- Master (ttsbot) への自動登録 & 定期ハートビート
- Docker ソケット経由でのエンジン起動・停止 リモート制御
- アイドル15分で自動コンテナ停止・メモリOS返却 (共用マシンのリソース完全保護)
- rsyncd 内蔵によるモデル自動同期 (パスワード・SSH設定不要のLAN直接同期)
- 起動時ハードウェアスペック自動検出 (GPU/CPU/RAM) → Master に通知し max_concurrent/priority を動的最適化
- 自己アップデート: Master から /update エンドポイント経由で docker compose pull & restart を自律実行
"""

import os
import sys
import time
import socket
import asyncio
import logging
import platform
import subprocess
import shutil
import base64
import tarfile
import hashlib
import hmac
import re
import http.client
import json
import collections
import urllib.parse
import ipaddress
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, Tuple, List, Union
from pathlib import Path
import aiohttp
from aiohttp import web

def sanitize_filename(name: str) -> str:
    """ディレクトリトラバーサルを防ぐファイル名サニタイズ (CWE-22対策)"""
    if not name:
        return ""
    name = os.path.basename(name.replace("\\", "/"))
    return re.sub(r'[^a-zA-Z0-9_\-\.]', '_', name)

def is_safe_identifier(name: str) -> bool:
    """モデル名やコンテナ名などの安全な識別子チェック"""
    if not name or len(name) > 128:
        return False
    return bool(re.match(r'^[a-zA-Z0-9_\-\.]+$', name)) and ".." not in name

def validate_safe_path(base_dir: Union[str, Path], subpath: Union[str, Path]) -> Optional[Path]:
    """
    指定されたサブパスがベースディレクトリ配下に安全に収まっているかを検証する (CodeQL CWE-22 推奨パターン)。
    os.path.realpath で正規化し、base_dir 配下であることを検証。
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
    except Exception:
        pass
    return None

# タイムゾーンをJST (UTC+9) に統一
os.environ["TZ"] = "Asia/Tokyo"
if hasattr(time, "tzset"):
    try:
        time.tzset()
    except Exception:
        pass

JST = timezone(timedelta(hours=9))

def jst_converter(*args):
    """ロギング用JSTコンバータ (環境・OS問わず確実にJST出力)"""
    return datetime.now(JST).timetuple()

logging.Formatter.converter = jst_converter

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(name)s]: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("worker-agent")

# 直近ログのインメモリリングバッファ (Web APIで取得可能)
_LOG_BUFFER = collections.deque(maxlen=300)

class BufferLogHandler(logging.Handler):
    def emit(self, record):
        try:
            _LOG_BUFFER.append(self.format(record))
        except Exception:
            pass

_buf_handler = BufferLogHandler()
_buf_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] [%(name)s]: %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
logger.addHandler(_buf_handler)

# Multi-Master URL候補リスト (カンマ区切り対応。未指定時は localhost:8088)
_raw_master_urls = os.getenv("MASTER_URLS", os.getenv("MASTER_URL", "http://localhost:8088"))
MASTER_CANDIDATE_URLS: List[str] = [u.strip().rstrip("/") for u in _raw_master_urls.split(",") if u.strip()]
if not MASTER_CANDIDATE_URLS:
    MASTER_CANDIDATE_URLS = ["http://localhost:8088"]
# 安全網: WAN URL しか指定されていない場合でもローカルループバックを末尾候補に保持
for _fb in ["http://127.0.0.1:8088", "http://localhost:8088"]:
    if _fb not in MASTER_CANDIDATE_URLS:
        MASTER_CANDIDATE_URLS.append(_fb)

_current_master_idx: int = 0


def is_private_or_local_url(url: str) -> bool:
    """指定された URL がプライベート IP またはローカルループバックかを判定"""
    if not url:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        hostname = (parsed.hostname or "").lower()
        if not hostname:
            return False
        if hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
            return True
        if hostname.endswith(".local"):
            return True
        ip = ipaddress.ip_address(hostname)
        return ip.is_private or ip.is_loopback
    except Exception:
        return False


def get_master_url() -> str:
    """現在アクティブに接続している Master URL を取得"""
    global _current_master_idx
    return MASTER_CANDIDATE_URLS[_current_master_idx % len(MASTER_CANDIDATE_URLS)]


def worker_token_headers() -> Dict[str, str]:
    """Master の Worker 向け API に付ける認証ヘッダー (共有 Worker トークン未設定なら空)"""
    return {"X-Worker-Token": WORKER_TOKEN} if WORKER_TOKEN else {}


async def probe_and_promote_local_master(candidate_urls: Optional[List[str]] = None) -> bool:
    """
    ローカル (127.0.0.1 / localhost / 同一LAN) の Master に接続可能かをプローブし、
    疎通可能であれば MASTER_CANDIDATE_URLS の最優先 (インデックス0) に昇格させる。
    """
    global MASTER_CANDIDATE_URLS, _current_master_idx
    to_probe = candidate_urls or ["http://127.0.0.1:8088", "http://localhost:8088"]
    headers = {"X-Worker-Token": WORKER_TOKEN} if WORKER_TOKEN else {}
    for raw_url in to_probe:
        if not raw_url:
            continue
        url_clean = raw_url.strip().rstrip("/")
        if not is_private_or_local_url(url_clean):
            continue
        # 現在すでにこの URL を最優先で使用しているならスキップ
        if _current_master_idx == 0 and MASTER_CANDIDATE_URLS and MASTER_CANDIDATE_URLS[0] == url_clean:
            return True
        try:
            timeout = aiohttp.ClientTimeout(total=2.0)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(f"{url_clean}/health", headers=headers) as resp:
                    if resp.status == 200:
                        # 疎通成功！この URL を最優先に昇格
                        if url_clean in MASTER_CANDIDATE_URLS:
                            MASTER_CANDIDATE_URLS.remove(url_clean)
                        MASTER_CANDIDATE_URLS.insert(0, url_clean)
                        _current_master_idx = 0
                        logger.info(f"🚀 [Multi-Master] ローカル/LAN Master ({url_clean}) への直接通信に成功したため最優先に採用します")
                        return True
        except Exception:
            pass
    return False


def switch_to_next_master() -> str:
    """切断時に次の Master 候補へ切り替え"""
    global _current_master_idx
    if len(MASTER_CANDIDATE_URLS) > 1:
        _current_master_idx = (_current_master_idx + 1) % len(MASTER_CANDIDATE_URLS)
        new_url = get_master_url()
        logger.info(f"🔄 [Multi-Master] 切断検知: 別の Master URL へ切り替えます ➔ {new_url}")
        return new_url
    return get_master_url()


def is_using_primary_master() -> bool:
    """第1優先 (Primary) Master を使用中かどうか"""
    global _current_master_idx
    return _current_master_idx == 0


def try_switch_to_primary_master() -> str:
    """第1優先 Master への自動復帰 (Preempt 追従)"""
    global _current_master_idx
    if _current_master_idx != 0:
        _current_master_idx = 0
        logger.info(f"✨ [Multi-Master] 第1優先 Master (Primary) へ復帰を試みます ➔ {get_master_url()}")
    return get_master_url()

AGENT_PORT = int(os.getenv("AGENT_PORT", "50030"))
RSYNC_PORT = int(os.getenv("RSYNC_PORT", "8730"))
IDLE_TIMEOUT_SECONDS = int(os.getenv("IDLE_TIMEOUT_SECONDS", "900"))  # 15分
NODE_ID = os.getenv("NODE_ID", f"worker_{socket.gethostname()}")

# CLI引数と環境変数のパース (WAN/NAT越え WebSocket 対応)
_cli_master_ws = None
_cli_secret = None
for i, arg in enumerate(sys.argv):
    if arg == "--master-ws" and i + 1 < len(sys.argv):
        _cli_master_ws = sys.argv[i + 1]
    elif arg == "--secret" and i + 1 < len(sys.argv):
        _cli_secret = sys.argv[i + 1]

MASTER_WS_URL = (_cli_master_ws or os.getenv("MASTER_WS_URL", "")).strip()
WORKER_TOKEN = (_cli_secret or os.getenv("WORKER_SHARED_SECRET", os.getenv("WORKER_SECRET", ""))).strip()

def resolve_work_dir() -> str:
    """ホストの作業ディレクトリ（Composeファイルやdockerディレクトリが存在する場所）を特定"""
    if os.path.isdir("/work"):
        return "/work"
    env_dir = os.getenv("WORK_DIR")
    if env_dir and os.path.isdir(env_dir):
        return env_dir
    if os.path.exists("/app/docker-compose.worker.yml"):
        return "/app"
    default_dir = os.path.expanduser("~/ttsbot-worker")
    if os.path.isdir(default_dir):
        return default_dir
    return os.path.abspath(".")


AGENT_DATA_MOUNT_ROOT = "/"


def resolve_agent_data_dir(work_dir: str, name: str) -> str:
    """Agent が読み書きする作業ディレクトリ配下のデータディレクトリ (coeiroink_models / coeiroink_ram) の実体。
    Windows で別ドライブへのジャンクションにしていると、/work 越しにはコンテナ内で辿れない
    シンボリックリンクに見えるため、Agent 専用マウント (/<name>) があればそちらを使う。
    """
    path = os.path.join(work_dir, name)
    mount = os.path.join(AGENT_DATA_MOUNT_ROOT, name)
    if os.path.islink(path) and not os.path.exists(path) and os.path.isdir(mount):
        return mount
    return path

WORK_DIR = resolve_work_dir()
WORKER_COMPOSE_FILE = os.getenv("WORKER_COMPOSE_FILE", os.path.join(WORK_DIR, "docker-compose.worker.yml"))
AGENT_COMPOSE_FILE = os.getenv("AGENT_COMPOSE_FILE", os.path.join(WORK_DIR, "docker-compose.agent.yml"))
# Agent 自身のファイルパス (自己アップデート時に上書き)
AGENT_SCRIPT_PATH = os.getenv("AGENT_SCRIPT_PATH", os.path.abspath(__file__))
# 自動バージョンチェック間隔 (分)
AUTO_UPDATE_CHECK_INTERVAL = int(os.getenv("AUTO_UPDATE_CHECK_INTERVAL", "60"))
# エージェントバージョン (単一管理元: src.version.AGENT_VERSION を参照、単体実行時はフォールバック)
try:
    from src.version import AGENT_VERSION
except ImportError:
    AGENT_VERSION = "3.15.25"

VOICE_CLONE_CONTAINER_NAME = "ttsworker-voice-clone"
VOICE_CLONE_PORT = 50041
VOICE_CLONE_ALLOWED_BUNDLE_FILES = ("Dockerfile", "requirements.txt", "server.py", "docker-compose.yml")
VOICE_CLONE_EXTRA_BUNDLE_FILES = ("VERSION", "docker-compose.build.yml", "docker-compose.cpu.yml", ".dockerignore")

HAYAMIMI_CONTAINER_NAME = "ttsworker-hayamimi"
HAYAMIMI_PORT = 8833
HAYAMIMI_DEFAULT_IMAGE = "madpiero/hayamimi-cloud:latest"
# Agent コンテナの目標 Python ランタイム。これより古い Python で動いている場合は
# docker-compose.agent.yml のイメージを書き換えてコンテナを再作成する。
# 注意: 本ファイルは自己更新時に「旧ランタイム」で実行されるため、目標バージョン専用の構文・API は使わないこと。
AGENT_TARGET_PYTHON = (3, 15)
AGENT_PYTHON_IMAGE = f"python:{AGENT_TARGET_PYTHON[0]}.{AGENT_TARGET_PYTHON[1]}-slim"
# ランタイム更新 (コンテナ再作成) が失敗した場合に、Master へ再要求するまでの待機時間 (秒)。
# 再作成できない環境のノードが繰り返しドレインされ続けるのを防ぐ
PYTHON_UPGRADE_RETRY_SECONDS = 6 * 3600
# ハートビート経由の自動更新: 同一ノードでの再試行間隔 (秒) と、Master ドレイン後の推論排出待ち (秒)
AUTO_UPDATE_COOLDOWN_SECONDS = 900
AUTO_UPDATE_DRAIN_GRACE_SECONDS = 15
# この Agent プロセスの起動時刻 (Master が再起動完了を判定するために /health で返す)
AGENT_STARTED_AT = time.time()


def version_is_newer(remote: str, local: str) -> bool:
    """"3.12.0" 形式のバージョン比較 (remote > local)"""
    try:
        return [int(x) for x in str(remote).split(".")] > [int(x) for x in str(local).split(".")]
    except Exception:
        return False


def python_is_outdated() -> bool:
    """この Agent プロセスの Python が目標ランタイムより古いか"""
    return tuple(sys.version_info[:2]) < AGENT_TARGET_PYTHON


def _python_upgrade_marker_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(AGENT_SCRIPT_PATH)), ".python_upgrade_attempt")


def mark_python_upgrade_attempt() -> None:
    """ランタイム更新 (コンテナ再作成) を試行した時刻を記録する (失敗時の再要求抑止用)"""
    try:
        with open(_python_upgrade_marker_path(), "w", encoding="utf-8") as f:
            f.write(f"{time.time():.0f}\n")
    except Exception as e:
        logger.debug(f"Python upgrade marker write skipped: {e}")


def python_upgrade_pending() -> bool:
    """
    Master にランタイム更新 (Python イメージ更新を伴うコンテナ再作成) を要求すべきか。
    - Python が目標より古い
    - Docker を操作できる (コンテナ再作成が可能)
    - 直近の試行から PYTHON_UPGRADE_RETRY_SECONDS 以上経過している (再作成が失敗して旧 Python で戻ってきた場合の連続要求を抑止)
    """
    if not python_is_outdated():
        return False
    if not (shutil.which("docker") or docker_api.is_available()):
        return False
    try:
        with open(_python_upgrade_marker_path(), "r", encoding="utf-8") as f:
            last = float(f.read().strip() or 0)
    except Exception:
        last = 0.0
    return time.time() - last >= PYTHON_UPGRADE_RETRY_SECONDS


def python_runtime_info() -> Dict[str, Any]:
    """Master へ報告する Python ランタイム情報"""
    return {
        "python_version": f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}",
        "python_upgrade_pending": python_upgrade_pending(),
    }


def rewrite_agent_python_image(content: str) -> str:
    """compose 内の python イメージ指定のうち、目標より古いものだけを AGENT_PYTHON_IMAGE に書き換える
    (目標より新しい・利用者が独自に指定したタグは維持する)"""
    def _repl(m: "re.Match[str]") -> str:
        try:
            ver = (int(m.group(1)), int(m.group(2)))
        except Exception:
            return m.group(0)
        if ver < AGENT_TARGET_PYTHON:
            return f"image: {AGENT_PYTHON_IMAGE}"
        return m.group(0)

    return re.sub(r'image:\s*["\']?python:(\d+)\.(\d+)[0-9.]*(?:-slim)?["\']?', _repl, content)


def read_local_manifest_version() -> str:
    """適用済みマニフェストバージョン (WORK_DIR/.manifest_version) を取得"""
    try:
        with open(os.path.join(resolve_work_dir(), ".manifest_version"), "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


LEGACY_GPU_NAME_PATTERNS = (
    "GTX 10", "GTX 9", "GTX 8", "GTX 7",
    "P100", "P40", "P4", "TITAN X", "TITAN V",
    "QUADRO P", "QUADRO M", "TESLA P", "TESLA V", "TESLA K", "TESLA M", "GT 10",
)

MODERN_GPU_NAME_PATTERNS = (
    "RTX ", "RTX-", "L4", "L40",
    "A10", "A30", "A40", "A100",
    "H100", "H200", "B100", "B200",
    "T4", "GTX 16",
)


def _parse_numeric_version(val: str) -> Tuple[int, ...]:
    """'7.5' や '570.86.15' のようなバージョン文字列を整数タプルへ変換 (不正値は空タプル)"""
    raw = str(val or "").strip()
    if not raw:
        return ()
    m = re.match(r"^(\d+(?:\.\d+)*)", raw)
    if not m:
        return ()
    try:
        return tuple(int(x) for x in m.group(1).split("."))
    except ValueError:
        return ()


def select_coeiroink_gpu_edition(
    ci_meta: dict,
    *,
    gpu_compute_cap: str = "",
    gpu_driver_version: str = "",
    gpu_name: str = "",
) -> Tuple[str, str, str, str]:
    """GPU 世代 (compute_cap) とホスト NVIDIA ドライバ版数から COEIROINK GPU エディションを選定する

    戻り値: (edition_label, base_image, zip_url, ci_dir)
      - edition_label: "modern" (CUDA 12.8 / v.2.15.1) または "legacy" (CUDA 11.8 / v.2025.4.1)
    """
    modern = (
        "modern",
        ci_meta.get("base_image_gpu", "nvidia/cuda:12.8.0-cudnn-runtime-ubuntu24.04"),
        ci_meta.get("url_gpu", ""),
        ci_meta.get("dir_gpu", "COEIROINK_LINUX_GPU_v.2.15.1"),
    )
    if not ci_meta.get("url_gpu_legacy"):
        return modern

    legacy = (
        "legacy",
        ci_meta.get("base_image_gpu_legacy", "nvidia/cuda:11.8.0-base-ubuntu22.04"),
        ci_meta.get("url_gpu_legacy", ""),
        ci_meta.get("dir_gpu_legacy", "COEIROINK_LINUX_GPU_v.2025.4.1"),
    )

    min_cc = _parse_numeric_version(str(ci_meta.get("min_compute_cap_gpu") or "7.5"))
    min_drv = _parse_numeric_version(str(ci_meta.get("min_driver_gpu") or "570.0"))
    cc = _parse_numeric_version(gpu_compute_cap)
    drv = _parse_numeric_version(gpu_driver_version)
    gname = (gpu_name or "").upper()

    if cc and min_cc and cc < min_cc:
        return legacy
    if drv and min_drv and drv < min_drv:
        return legacy
    if not cc:
        if any(pat in gname for pat in LEGACY_GPU_NAME_PATTERNS):
            return legacy
        if gname and not any(pat in gname for pat in MODERN_GPU_NAME_PATTERNS):
            return legacy
    return modern


def render_worker_stack(
    manifest: dict,
    has_gpu: bool,
    *,
    thread_num: int,
    alloc_cpus: int,
    ram_vv: int,
    ram_sv: int,
    ram_ci: int,
    gpu_compute_cap: str = "",
    gpu_driver_version: str = "",
    gpu_name: str = "",
) -> dict:
    """マニフェストから各エンジンの Dockerfile / Compose を描画する (ファイル書き込みはしない)

    GPU ノードでは 3 エンジンとも GPU 版 (NVIDIA デバイス予約 + GPU ビルド) になること。
    VOICEVOX は以前 command 上書きで GPU 指定が消え、GPU 版イメージのまま CPU 合成になっていた。
    """
    engines = manifest.get("engines", {})
    sv_meta = engines.get("sharevox", {})
    if has_gpu:
        sv_dockerfile = sv_meta.get("dockerfile_gpu", "")
    else:
        sv_dockerfile = sv_meta.get("dockerfile_cpu", "").format(THREAD_NUM=thread_num)

    ci_meta = engines.get("coeiroink", {})
    if has_gpu:
        ci_edition, ci_base, ci_url, ci_folder = select_coeiroink_gpu_edition(
            ci_meta,
            gpu_compute_cap=gpu_compute_cap,
            gpu_driver_version=gpu_driver_version,
            gpu_name=gpu_name,
        )
        ci_dockerfile = ci_meta.get("dockerfile_template", "").format(
            BASE_IMAGE=ci_base,
            COEIROINK_ZIP_URL=ci_url,
            COEIROINK_DIR=ci_folder,
        )
    else:
        ci_edition = "cpu"
        ci_folder = ci_meta.get("dir_cpu", "COEIROINK_LINUX_CPU_v.2.15.1")
        ci_dockerfile = ci_meta.get("dockerfile_template", "").format(
            BASE_IMAGE=ci_meta.get("base_image_cpu", "ubuntu:24.04"),
            COEIROINK_ZIP_URL=ci_meta.get("url_cpu", ""),
            COEIROINK_DIR=ci_folder,
        )

    if has_gpu:
        vv_image = engines.get("voicevox", {}).get("image_gpu", "voicevox/voicevox_engine:nvidia-0.26.2")
        vv_deploy = (
            "    deploy:\n"
            "      resources:\n"
            "        reservations:\n"
            "          devices:\n"
            "            - driver: nvidia\n"
            "              count: all\n"
            "              capabilities: [gpu]\n"
            f"        limits:\n"
            f"          memory: {ram_vv}G"
        )
        sv_deploy = (
            "    deploy:\n"
            "      resources:\n"
            "        reservations:\n"
            "          devices:\n"
            "            - driver: nvidia\n"
            "              count: all\n"
            "              capabilities: [gpu]\n"
            f"        limits:\n"
            f"          memory: {ram_sv}G"
        )
        ci_deploy = (
            "    deploy:\n"
            "      resources:\n"
            "        reservations:\n"
            "          devices:\n"
            "            - driver: nvidia\n"
            "              count: all\n"
            "              capabilities: [gpu]\n"
            f"        limits:\n"
            f"          memory: {ram_ci}G"
        )
    else:
        vv_image = engines.get("voicevox", {}).get("image_cpu", "voicevox/voicevox_engine:cpu-0.26.2")
        vv_deploy = (
            "    deploy:\n"
            "      resources:\n"
            "        limits:\n"
            f"          cpus: \"{alloc_cpus}.0\"\n"
            f"          memory: {ram_vv}G"
        )
        sv_deploy = (
            "    deploy:\n"
            "      resources:\n"
            "        limits:\n"
            f"          cpus: \"{alloc_cpus}.0\"\n"
            f"          memory: {ram_sv}G"
        )
        ci_deploy = (
            "    deploy:\n"
            "      resources:\n"
            "        limits:\n"
            f"          cpus: \"{alloc_cpus}.0\"\n"
            f"          memory: {ram_ci}G"
        )

    compose_content = manifest.get("compose_template", "").format(
        VOICEVOX_IMAGE=vv_image,
        THREAD_NUM=thread_num,
        VV_DEPLOY=vv_deploy,
        SV_DEPLOY=sv_deploy,
        CI_DEPLOY=ci_deploy,
        COEIROINK_DIR=ci_folder
    )
    return {
        "vv_image": vv_image,
        "coeiroink_dir": ci_folder,
        "coeiroink_edition": ci_edition,
        "sharevox_dockerfile": sv_dockerfile,
        "coeiroink_dockerfile": ci_dockerfile,
        "coeiroink_entrypoint": ci_meta.get("entrypoint_sh", ""),
        "compose": compose_content,
    }


def read_compose_service_image(compose_path: str, service: str) -> str:
    """生成済み compose ファイルから指定サービスの image を読む (PyYAML 非依存の簡易パース、無ければ空文字)"""
    try:
        with open(compose_path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return ""
    in_service = False
    for line in lines:
        if re.match(rf"^  {re.escape(service)}:\s*$", line):
            in_service = True
            continue
        if in_service:
            if re.match(r"^ {0,2}\S", line):
                break  # 次のサービス / トップレベルキー
            m = re.match(r"^\s+image:\s*[\"']?([^\"'\s#]+)", line)
            if m:
                return m.group(1)
    return ""


# 自動で片付けてよいのは Agent が配布した VOICEVOX ENGINE の公式イメージだけ (利用者が差し替えたイメージには触れない)
SUPERSEDED_IMAGE_PREFIXES = ("voicevox/voicevox_engine:",)


def remove_superseded_engine_image(image_ref: str) -> Tuple[bool, str]:
    """版の上がった旧エンジンイメージを削除する。強制削除はせず、使用中なら Docker が拒否する (prune もしない)"""
    if not image_ref.startswith(SUPERSEDED_IMAGE_PREFIXES):
        return False, "not an agent-managed engine image"
    if docker_api.is_available():
        status, body = docker_api.request("DELETE", f"/images/{urllib.parse.quote(image_ref, safe='/:@')}", timeout=120)
        if status == 200:
            logger.info(f"🧹 旧エンジンイメージ {image_ref} を削除しました。")
            return True, "removed"
        if status == 404:
            return True, "already absent"
        detail = body.get("message") if isinstance(body, dict) else str(body)
    elif shutil.which("docker"):
        try:
            proc = subprocess.run(["docker", "image", "rm", image_ref], capture_output=True, text=True, timeout=120)
        except Exception as e:
            return False, str(e)
        if proc.returncode == 0:
            logger.info(f"🧹 旧エンジンイメージ {image_ref} を削除しました。")
            return True, "removed"
        detail = (proc.stderr or proc.stdout).strip()
    else:
        return False, "docker unavailable"
    logger.info(f"ℹ️ 旧エンジンイメージ {image_ref} は削除しませんでした: {str(detail)[:200]}")
    return False, str(detail)[:200]


def get_local_image_id(image_ref: str) -> str:
    """ローカル Docker イメージの ID を取得 (未存在・取得不可時は空文字)"""
    if docker_api.is_available():
        status, body = docker_api.request("GET", f"/images/{urllib.parse.quote(image_ref, safe='/:@')}/json", timeout=15)
        if status == 200 and isinstance(body, dict):
            return str(body.get("Id") or "")
        return ""
    if shutil.which("docker"):
        try:
            proc = subprocess.run(
                ["docker", "image", "inspect", "--format", "{{.Id}}", image_ref],
                capture_output=True, text=True, timeout=15
            )
            if proc.returncode == 0:
                return proc.stdout.strip()
        except Exception:
            pass
    return ""


def is_image_missing(image_ref: str) -> bool:
    """イメージが無いと確認できたときだけ True (Docker に問い合わせできないときは False)"""
    if not image_ref:
        return False
    if docker_api.is_available():
        status, _ = docker_api.request("GET", f"/images/{urllib.parse.quote(image_ref, safe='/:@')}/json", timeout=15)
        return status == 404
    if shutil.which("docker"):
        try:
            proc = subprocess.run(["docker", "image", "inspect", image_ref], capture_output=True, text=True, timeout=15)
            return proc.returncode != 0 and "no such image" in (proc.stderr or "").lower()
        except Exception:
            pass
    return False


ENGINE_STATES_FILE = ".engine_states.json"


def load_engine_states() -> Dict[str, Any]:
    """Master から受け取って保存しておいた、エンジンの状態 (Master に接続する前の起動処理でも参照する)"""
    try:
        with open(os.path.join(resolve_work_dir(), ENGINE_STATES_FILE), "r", encoding="utf-8") as f:
            data = json.load(f)
        states = {e: s for e, s in dict(data.get("states") or {}).items() if e in ENGINES and s in ("paused", "removed")}
        return {"states": states, "outdated": [e for e in data.get("outdated") or [] if e in ENGINES]}
    except (OSError, ValueError, AttributeError, TypeError):
        return {"states": {}, "outdated": []}


def engine_image_ref(engine: str) -> str:
    """エンジンのコンテナに使うイメージ名"""
    ref = read_compose_service_image(WORKER_COMPOSE_FILE, f"worker-{engine}")
    if not ref and engine in ("sharevox", "coeiroink"):
        ref = f"ttsbot-worker-engines-worker-{engine}:latest"
    return ref


def remove_engine_image(engine: str) -> bool:
    """エンジンのイメージを消す (強制はしない。ほかのコンテナが使っていれば Docker が拒否する)"""
    ref = engine_image_ref(engine)
    image_id = get_local_image_id(ref) if ref else ""
    if not image_id:
        return False
    removed, _ = remove_superseded_engine_image(ref) if engine == "voicevox" else remove_superseded_built_image(image_id, "", engine)
    return removed


def missing_engine_images(engines: List[str]) -> List[str]:
    """コンテナの作成に必要なイメージが無いエンジンを返す"""
    return [eng for eng in engines if is_image_missing(engine_image_ref(eng))]


def remove_superseded_built_image(old_id: str, new_id: str, label: str = "") -> Tuple[bool, str]:
    """再ビルド後に古いイメージ ID のみを安全に削除する (強制削除なし・同一ID/空IDはスキップ)"""
    if not old_id or (new_id and old_id == new_id):
        return False, "unchanged or absent"
    target_desc = f"{label} ({old_id[:19]})" if label else old_id[:19]
    if docker_api.is_available():
        status, body = docker_api.request("DELETE", f"/images/{urllib.parse.quote(old_id, safe='/:@')}", timeout=120)
        if status == 200:
            logger.info(f"🧹 旧ビルド済みエンジンイメージ {target_desc} を削除しました。")
            return True, "removed"
        if status == 404:
            return True, "already absent"
        detail = body.get("message") if isinstance(body, dict) else str(body)
    elif shutil.which("docker"):
        try:
            proc = subprocess.run(["docker", "image", "rm", old_id], capture_output=True, text=True, timeout=120)
        except Exception as e:
            return False, str(e)
        if proc.returncode == 0:
            logger.info(f"🧹 旧ビルド済みエンジンイメージ {target_desc} を削除しました。")
            return True, "removed"
        detail = (proc.stderr or proc.stdout).strip()
    else:
        return False, "docker unavailable"
    logger.info(f"ℹ️ 旧ビルド済みエンジンイメージ {target_desc} は削除しませんでした: {str(detail)[:200]}")
    return False, str(detail)[:200]


def normalize_coeiroink_compose_volumes(compose_text: str, hybrid_src: str, ssd_src: str, ram_src: str) -> str:
    r"""
    docker-compose.worker.yml 内の COEIROINK ボリュームマウント行を安全に正規化。
    speaker_info に加え、シンボリックリンクの解決に必要な storage/ssd:ro および storage/ram の
    マウント行が存在しない場合は自動的に挿入・補完する。
    """
    has_ssd_mount = bool(re.search(r':/opt/coeiroink/[^/\s]+/storage/ssd', compose_text))
    has_ram_mount = bool(re.search(r':/opt/coeiroink/[^/\s]+/storage/ram', compose_text))

    lines = []
    for line in compose_text.splitlines():
        if re.search(r':/opt/coeiroink/[^/\s]+/speaker_info["\']?', line):
            m = re.match(r'^(\s*-\s*)', line)
            if m:
                indent = m.group(1)
                dest_m = re.search(r':(/opt/coeiroink/[^/\s]+)/speaker_info', line)
                if dest_m:
                    base_dest = dest_m.group(1)
                    line = f'{indent}"{hybrid_src}:{base_dest}/speaker_info"'
                    lines.append(line)
                    if not has_ssd_mount:
                        lines.append(f'{indent}"{ssd_src}:{base_dest}/storage/ssd:ro"')
                        has_ssd_mount = True
                    if not has_ram_mount:
                        lines.append(f'{indent}"{ram_src}:{base_dest}/storage/ram"')
                        has_ram_mount = True
                    continue
        elif re.search(r':/opt/coeiroink/[^/\s]+/storage/ssd:ro["\']?', line):
            m = re.match(r'^(\s*-\s*)', line)
            if m:
                indent = m.group(1)
                dest_m = re.search(r'(:/opt/coeiroink/[^/\s]+/storage/ssd:ro)', line)
                if dest_m:
                    line = f'{indent}"{ssd_src}{dest_m.group(1)}"'
        elif re.search(r':/opt/coeiroink/[^/\s]+/storage/ram["\']?', line):
            m = re.match(r'^(\s*-\s*)', line)
            if m:
                indent = m.group(1)
                dest_m = re.search(r'(:/opt/coeiroink/[^/\s]+/storage/ram)', line)
                if dest_m:
                    line = f'{indent}"{ram_src}{dest_m.group(1)}"'
        lines.append(line)
    return "\n".join(lines) + ("\n" if compose_text.endswith("\n") else "")



class CoeiroinkWorkerRamManager:
    """
    Workerノード専用 COEIROINK 動的RAM Disk (tmpfs) マネージャー
    - 相対シンボリックリンク二層構造 (hybrid / ram / ssd)
    - ホストメモリ二段階セーフティネット (警戒: 85% / 緊急: 90% / 復帰: 70%)
    - アトミック昇格 (.tmp経由) / 二段階遅延解放
    - 起動時オートヒーリング
    """
    WARNING_THRESHOLD_PERCENT = 85.0
    CRITICAL_THRESHOLD_PERCENT = 90.0
    RECOVERY_THRESHOLD_PERCENT = 70.0
    FREEZE_DURATION_SECONDS = 300.0

    def __init__(self, work_dir: str):
        self.work_dir = work_dir
        self.ssd_dir = resolve_agent_data_dir(work_dir, "coeiroink_models")
        self.ram_dir = resolve_agent_data_dir(work_dir, "coeiroink_ram")
        self.hybrid_dir = os.path.join(work_dir, "coeiroink_hybrid")
        self._uuid_to_model_dir: Dict[str, str] = {}
        self._pinned_models: set = set()
        self._active_ram_models: Dict[str, float] = {}
        self._promote_refusals: Dict[str, Dict[str, Any]] = {}  # 昇格を断った理由 (Master が再試行の時期を判断する)
        self._lock = asyncio.Lock()
        self._freeze_until: float = 0.0

    @property
    def persistent_dir(self) -> Path:
        """SSD永続化モデルディレクトリを Path オブジェクトで取得"""
        return Path(self.ssd_dir)

    def setup_hybrid_structure(self):
        os.makedirs(self.ssd_dir, exist_ok=True)
        os.makedirs(self.ram_dir, exist_ok=True)
        os.makedirs(self.hybrid_dir, exist_ok=True)
        self._scan_ssd_models()
        self._auto_heal_symlinks()

    def _scan_ssd_models(self):
        self._uuid_to_model_dir.clear()
        if not os.path.exists(self.ssd_dir):
            return
        for entry in os.scandir(self.ssd_dir):
            if entry.is_dir() and not entry.name.startswith("."):
                metas_path = os.path.join(entry.path, "metas.json")
                if os.path.exists(metas_path):
                    try:
                        with open(metas_path, "r", encoding="utf-8") as f:
                            data = json.load(f)
                            uuid_val = data.get("speakerUuid")
                            if uuid_val:
                                self._uuid_to_model_dir[uuid_val] = entry.name
                    except Exception:
                        pass
        logger.info(f"🔍 [WorkerRAM] SSDモデルスキャン完了: {len(self._uuid_to_model_dir)} キャラクター検出")

    def _auto_heal_symlinks(self):
        if os.path.exists(self.ram_dir):
            for entry in os.scandir(self.ram_dir):
                if entry.name.endswith(".tmp"):
                    try:
                        shutil.rmtree(entry.path, ignore_errors=True)
                    except Exception:
                        pass
        for model_dir in self._uuid_to_model_dir.values():
            link_path = os.path.join(self.hybrid_dir, model_dir)
            ram_path = os.path.join(self.ram_dir, model_dir)
            if os.path.islink(link_path):
                cur_target = os.readlink(link_path)
                if "../storage/ram/" in cur_target and os.path.exists(ram_path):
                    continue
            tmp_link = os.path.join(self.hybrid_dir, f".{model_dir}.tmp_link")
            try:
                if os.path.exists(tmp_link) or os.path.islink(tmp_link):
                    os.unlink(tmp_link)
                os.symlink(f"../storage/ssd/{model_dir}", tmp_link)
                os.replace(tmp_link, link_path)
            except Exception:
                pass
        logger.info("🛡️ [WorkerRAM] 起動時オートヒーリング完了 (全モデルをSSD参照に安全接続)")

    def resolve_model_dir(self, uuid_or_dir: str) -> Optional[str]:
        if uuid_or_dir in self._uuid_to_model_dir:
            return self._uuid_to_model_dir[uuid_or_dir]
        if uuid_or_dir in self._uuid_to_model_dir.values():
            return uuid_or_dir
        for u, d in self._uuid_to_model_dir.items():
            if d.startswith(uuid_or_dir) or uuid_or_dir.startswith(u):
                return d
        return None

    @staticmethod
    def _get_dir_size_bytes(path_str: str) -> int:
        """ディレクトリ配下の実ファイルサイズ合計(bytes)を算出"""
        total = 0
        try:
            for root, _, files in os.walk(path_str):
                for f in files:
                    fp = os.path.join(root, f)
                    if not os.path.islink(fp):
                        try:
                            total += os.path.getsize(fp)
                        except OSError:
                            pass
        except Exception:
            pass
        return total

    def can_safely_promote_model(self, ssd_path: str) -> Tuple[bool, float]:
        """
        指定モデルをRAMDiskへ昇格させた場合の予想メモリ使用率を事前シミュレーションし、
        WARNING_THRESHOLD_PERCENT (85%) を超える場合は事前に昇格をブロックする (項目⑭)。
        """
        usage = get_resource_usage()
        mem_percent = usage.get("mem_percent") or 0.0
        if mem_percent >= self.WARNING_THRESHOLD_PERCENT:
            return False, mem_percent

        total_gb = usage.get("mem_total_gb") or 0.0
        used_gb = usage.get("mem_used_gb") or 0.0
        if total_gb > 0 and os.path.exists(ssd_path):
            model_bytes = self._get_dir_size_bytes(ssd_path)
            model_gb = model_bytes / (1024.0 ** 3)
            projected_percent = round(((used_gb + model_gb) / total_gb) * 100.0, 1)
            if projected_percent >= self.WARNING_THRESHOLD_PERCENT:
                return False, projected_percent
            return True, projected_percent

        return True, mem_percent

    async def promote_model(self, uuid_or_dir: str) -> bool:
        model_dir = self.resolve_model_dir(uuid_or_dir)
        if not model_dir:
            return False
        now = time.time()
        self._promote_refusals.pop(model_dir, None)
        if self._freeze_until > now:
            self._promote_refusals[model_dir] = {
                "reason": "frozen", "retry_after_sec": round(self._freeze_until - now, 1),
            }
            return False
        ssd_path = os.path.join(self.ssd_dir, model_dir)
        if not os.path.exists(ssd_path):
            return False

        safe_to_promote, projected_pct = await asyncio.to_thread(self.can_safely_promote_model, ssd_path)
        if not safe_to_promote:
            logger.warning(
                f"⚠️ [WorkerRAM] 昇格前サイズ検証: メモリ警戒域超過予測 ({projected_pct:.1f}% >= {self.WARNING_THRESHOLD_PERCENT}%) "
                f"のため昇格をブロック: {model_dir}"
            )
            current_pct = (await asyncio.to_thread(get_resource_usage)).get("mem_percent") or projected_pct
            self._promote_refusals[model_dir] = {
                "reason": "memory",
                "needed_percent": round(max(0.0, projected_pct - current_pct), 1),
                "limit_percent": self.WARNING_THRESHOLD_PERCENT,
            }
            return False

        async with self._lock:
            ram_path = os.path.join(self.ram_dir, model_dir)
            link_path = os.path.join(self.hybrid_dir, model_dir)
            if os.path.exists(ram_path) and os.path.islink(link_path):
                if "../storage/ram/" in os.readlink(link_path):
                    self._active_ram_models[model_dir] = now
                    return True

            def _copy():
                tmp_dir = os.path.join(self.ram_dir, f"{model_dir}.tmp")
                if os.path.exists(tmp_dir):
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                ret = subprocess.run(["cp", "-r", ssd_path, tmp_dir], check=False)
                if ret.returncode != 0:
                    raise RuntimeError("cp -r failed")
                if os.path.exists(ram_path):
                    shutil.rmtree(ram_path, ignore_errors=True)
                os.replace(tmp_dir, ram_path)

                tmp_link = os.path.join(self.hybrid_dir, f".{model_dir}.tmp_link")
                if os.path.exists(tmp_link) or os.path.islink(tmp_link):
                    os.unlink(tmp_link)
                os.symlink(f"../storage/ram/{model_dir}", tmp_link)
                os.replace(tmp_link, link_path)

            try:
                t0 = time.time()
                await asyncio.to_thread(_copy)
                self._active_ram_models[model_dir] = time.time()
                logger.info(f"✨ [WorkerRAM] モデル昇格完了: {model_dir} ({time.time() - t0:.2f}s)")
                return True
            except Exception as e:
                logger.error(f"❌ [WorkerRAM] モデル昇格失敗 ({model_dir}): {e}")
                self._switch_link_to_ssd_sync(model_dir)
                return False

    def get_promote_refusal(self, uuid_or_dir: str) -> Dict[str, Any]:
        """直近の昇格を断った理由 (断っていなければ空)"""
        return dict(self._promote_refusals.get(self.resolve_model_dir(uuid_or_dir) or "", {}))

    def _switch_link_to_ssd_sync(self, model_dir: str):
        link_path = os.path.join(self.hybrid_dir, model_dir)
        tmp_link = os.path.join(self.hybrid_dir, f".{model_dir}.tmp_link")
        try:
            if os.path.exists(tmp_link) or os.path.islink(tmp_link):
                os.unlink(tmp_link)
            os.symlink(f"../storage/ssd/{model_dir}", tmp_link)
            os.replace(tmp_link, link_path)
        except Exception:
            pass

    async def demote_model(self, model_dir: str, force: bool = False, delay_seconds: float = 3.0) -> bool:
        if not force and model_dir in self._pinned_models:
            return False
        async with self._lock:
            ram_path = os.path.join(self.ram_dir, model_dir)
            if not os.path.exists(ram_path):
                self._active_ram_models.pop(model_dir, None)
                self._switch_link_to_ssd_sync(model_dir)
                return True
            self._switch_link_to_ssd_sync(model_dir)
            self._active_ram_models.pop(model_dir, None)

        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        def _cleanup():
            if os.path.exists(ram_path):
                shutil.rmtree(ram_path, ignore_errors=True)
        await asyncio.to_thread(_cleanup)
        logger.info(f"✨ [WorkerRAM] モデル解放完了: {model_dir}")
        return True

    async def emergency_flush(self):
        usage = await asyncio.to_thread(get_resource_usage)
        mem_percent = usage.get("mem_percent") or 0.0
        logger.critical(f"🚨 [WorkerRAM] 【自律緊急メモリ全解放】ホストメモリ使用率 {mem_percent:.1f}% >= {self.CRITICAL_THRESHOLD_PERCENT}%！")
        async with self._lock:
            for m in self._uuid_to_model_dir.values():
                self._switch_link_to_ssd_sync(m)
            self._active_ram_models.clear()
            self._freeze_until = time.time() + self.FREEZE_DURATION_SECONDS

        await asyncio.sleep(2.0)
        def _flush():
            if os.path.exists(self.ram_dir):
                for entry in os.scandir(self.ram_dir):
                    try:
                        if entry.is_dir():
                            shutil.rmtree(entry.path, ignore_errors=True)
                        else:
                            os.unlink(entry.path)
                    except Exception:
                        pass
        await asyncio.to_thread(_flush)
        logger.info("🛡️ [WorkerRAM] 自律緊急全解放完了。RAMDiskメモリを全返還しました。")

    async def check_memory_safety(self):
        usage = await asyncio.to_thread(get_resource_usage)
        mem_percent = usage.get("mem_percent")
        if mem_percent is None:
            return
        if mem_percent >= self.CRITICAL_THRESHOLD_PERCENT:
            await self.emergency_flush()
            return
        if mem_percent >= self.WARNING_THRESHOLD_PERCENT:
            candidates = [
                (m, t) for m, t in self._active_ram_models.items()
                if m not in self._pinned_models
            ]
            if candidates:
                candidates.sort(key=lambda x: x[1])
                await self.demote_model(candidates[0][0], force=False)
        now = time.time()
        if self._freeze_until > 0 and now >= self._freeze_until:
            if mem_percent <= self.RECOVERY_THRESHOLD_PERCENT:
                logger.info(f"✨ [WorkerRAM] メモリ安全圏復帰 ({mem_percent:.1f}%)。昇格凍結を解除しました。")
                self._freeze_until = 0.0

    async def release_all(self) -> None:
        """RAM に載せたモデルをすべて外す (COEIROINK を使わない設定にしたとき)"""
        self._pinned_models.clear()
        names = set(self._active_ram_models)
        if os.path.isdir(self.ram_dir):
            names.update(n for n in os.listdir(self.ram_dir) if not n.endswith(".tmp"))
        for name in names:
            await self.demote_model(name, force=True, delay_seconds=0)

    def pin_model(self, uuid_or_dir: str) -> bool:
        """指定モデルをピン留め（LRU解放・自動スリープ解放の対象外に設定）"""
        model_dir = self.resolve_model_dir(uuid_or_dir)
        if model_dir:
            self._pinned_models.add(model_dir)
            logger.info(f"📌 [WorkerRAM] モデルを常駐ピン留め登録: {model_dir}")
            return True
        return False

    def unpin_model(self, uuid_or_dir: str):
        """ピン留め解除"""
        model_dir = self.resolve_model_dir(uuid_or_dir)
        if model_dir in self._pinned_models:
            self._pinned_models.remove(model_dir)
            logger.info(f"📌 [WorkerRAM] モデルのピン留めを解除: {model_dir}")

    def get_active_model_identifiers(self) -> List[str]:
        """RAM常駐中のモデルディレクトリ名および対応UUIDのリストを返す"""
        res = list(self._active_ram_models.keys())
        dir_to_uuid = {d.lower(): u.lower() for u, d in self._uuid_to_model_dir.items()}
        for m in list(self._active_ram_models.keys()):
            u = dir_to_uuid.get(m.lower())
            if u and u not in res:
                res.append(u)
        return res

    def get_installed_models_map(self, rescan: bool = False) -> Dict[str, str]:
        """SSD上にインストール済みの COEIROINK モデル {dir_name: speaker_uuid} マップを返す (項目⑲)"""
        if rescan or not self._uuid_to_model_dir:
            self._scan_ssd_models()
        return {d: u for u, d in self._uuid_to_model_dir.items() if d and u}

    def get_installed_model_names(self, rescan: bool = False) -> List[str]:
        """SSD上にインストール済みの COEIROINK モデルディレクトリ名一覧を返す (項目⑲)"""
        if rescan or not self._uuid_to_model_dir:
            self._scan_ssd_models()
        return sorted({d for d in self._uuid_to_model_dir.values() if d})

    def get_status(self) -> Dict[str, Any]:
        """RAMDisk状態サマリーの取得"""
        usage = get_resource_usage()
        now = time.time()
        return {
            "active_models": list(self._active_ram_models.keys()),
            "active_identifiers": self.get_active_model_identifiers(),
            "pinned_models": list(self._pinned_models),
            "is_frozen": now < self._freeze_until,
            "freeze_remaining_sec": max(0.0, self._freeze_until - now),
            "host_mem_percent": usage.get("mem_percent"),
            "total_models": len(self._uuid_to_model_dir),
        }


ENGINES = {
    "voicevox": {
        "container_name": "ttsworker-voicevox",
        "port": 50021,
        "health_path": "/version",
    },
    "sharevox": {
        "container_name": "ttsworker-sharevox",
        "port": 50025,
        "health_path": "/version",
    },
    "coeiroink": {
        "container_name": "ttsworker-coeiroink",
        "port": 50031,
        "health_path": "/docs",
        "start_timeout": 120.0,  # PyTorch とモデルの読み込みで実測 34〜70 秒
    }
}

# エンジン接続先ホストの解決 (Windows Docker Desktop 等ではエージェントとエンジンが別ネットワークにあり、
# エージェントコンテナ内の 127.0.0.1 からエンジンへ到達できない。ヘルスチェックと同じ候補順で解決し、
# 到達できたホストをポート単位でキャッシュする)
_ENGINE_HOST_CACHE: Dict[int, str] = {}
_ENGINE_CONNECT_ERRORS: Tuple[type, ...] = tuple(
    t for t in (
        getattr(aiohttp, "ClientConnectorError", None),
        getattr(aiohttp, "ConnectionTimeoutError", None),
        ConnectionRefusedError,
    ) if t is not None
)


def engine_candidate_hosts() -> List[str]:
    """エンジン到達候補ホスト (127.0.0.1 → LAN IP → host.docker.internal)"""
    hosts = ["127.0.0.1"]
    local_ip = get_local_ip()
    if local_ip and local_ip not in hosts:
        hosts.append(local_ip)
    hosts.append("host.docker.internal")
    return hosts


def remember_engine_host(port: int, host: str) -> None:
    """到達確認できたエンジンホストを記録 (以後の合成・ヘルスチェックで最優先)"""
    _ENGINE_HOST_CACHE[int(port)] = host


def ordered_engine_hosts(port: int) -> List[str]:
    """キャッシュ済みホストを先頭にした候補ホスト一覧"""
    hosts = engine_candidate_hosts()
    cached = _ENGINE_HOST_CACHE.get(int(port))
    if cached:
        hosts = [cached] + [h for h in hosts if h != cached]
    return hosts


async def engine_request(
    session: aiohttp.ClientSession,
    method: str,
    port: int,
    path: str,
    *,
    timeout: aiohttp.ClientTimeout,
    params: Optional[Dict[str, Any]] = None,
    json_body: Any = None,
) -> Tuple[int, bytes]:
    """
    ローカルエンジンへ HTTP リクエストを送信し (status, body) を返す。
    接続確立に失敗したホストは次の候補へフォールバックし、成功したホストを記憶する。
    (接続後のタイムアウトや HTTP エラーは合成要求の重複実行を避けるためフォールバックせず送出)
    """
    tried: List[str] = []
    last_exc: Optional[BaseException] = None
    for host in ordered_engine_hosts(port):
        url = f"http://{host}:{port}{path}"
        tried.append(host)
        try:
            async with session.request(method, url, params=params, json=json_body, timeout=timeout) as resp:
                status = resp.status
                body = await resp.read()
            remember_engine_host(port, host)
            return status, body
        except _ENGINE_CONNECT_ERRORS as e:
            last_exc = e
            if _ENGINE_HOST_CACHE.get(int(port)) == host:
                _ENGINE_HOST_CACHE.pop(int(port), None)
            continue
    raise aiohttp.ClientConnectionError(
        f"Engine on port {port} unreachable (tried: {', '.join(tried)}): {last_exc}"
    )


async def synthesize_local(
    engine: str,
    speaker_id: int,
    text: str,
    speed: float = 1.0,
    pitch: float = 0.0,
    intonation: float = 1.0,
    volume: float = 1.0,
    speaker_uuid: str = "",
    style_id: int = 0,
    query_data: Optional[dict] = None,
    prosody_detail: Optional[list] = None,
    pre_phoneme_length: Optional[float] = None,
    post_phoneme_length: Optional[float] = None,
) -> bytes:
    """ローカル稼働エンジン (VOICEVOX / SHAREVOX / COEIROINK) を呼び出してWAV音声バイナリを生成"""
    engine_lower = engine.lower()
    char_len = max(1, len(text or ""))
    # 項目⑬: 音素解析 (/audio_query) は短タイムアウト (3.0s)、波形合成 (/synthesis) は文字数連動 (6.0s〜30.0s)
    query_timeout = aiohttp.ClientTimeout(total=3.0, connect=1.5)
    synth_timeout_sec = min(30.0, max(6.0, 4.0 + char_len * 0.25))
    synth_timeout = aiohttp.ClientTimeout(total=synth_timeout_sec, connect=2.0)

    async with aiohttp.ClientSession() as session:
        if engine_lower in ("voicevox", "sharevox"):
            port = 50021 if engine_lower == "voicevox" else 50025

            # 1. audio_query (事前計算済みクエリがあればスキップして直で /synthesis)
            if isinstance(query_data, dict) and query_data.get("accent_phrases"):
                q_payload = dict(query_data)
            else:
                status, body = await engine_request(
                    session, "POST", port, "/audio_query",
                    timeout=query_timeout, params={"text": text, "speaker": speaker_id},
                )
                if status != 200:
                    raise RuntimeError(f"{engine} audio_query failed ({status}): {body.decode('utf-8', 'replace')}")
                q_payload = json.loads(body)

            # パラメータ適用
            q_payload["speedScale"] = speed
            q_payload["pitchScale"] = pitch
            q_payload["intonationScale"] = intonation
            q_payload["volumeScale"] = volume
            if pre_phoneme_length is not None:
                q_payload["prePhonemeLength"] = float(pre_phoneme_length)
            if post_phoneme_length is not None:
                q_payload["postPhonemeLength"] = float(post_phoneme_length)

            # 2. synthesis
            status, body = await engine_request(
                session, "POST", port, "/synthesis",
                timeout=synth_timeout, params={"speaker": speaker_id}, json_body=q_payload,
            )
            if status != 200:
                raise RuntimeError(f"{engine} synthesis failed ({status}): {body.decode('utf-8', 'replace')}")
            return body

        elif engine_lower == "coeiroink":
            payload = {
                "speakerUuid": speaker_uuid or "3cda4742-1cb1-433d-9ce6-209fa0952c0e",
                "styleId": style_id or speaker_id or 0,
                "text": text,
                "speedScale": speed,
                "volumeScale": volume,
                "pitchScale": pitch,
                "intonationScale": intonation,
                # COEIROINK v2 の /v1/synthesis はこれらが必須 (欠けると HTTP 422)
                "prePhonemeLength": float(pre_phoneme_length) if pre_phoneme_length is not None else 0.1,
                "postPhonemeLength": float(post_phoneme_length) if post_phoneme_length is not None else 0.1,
                "outputSamplingRate": 24000,
            }
            if isinstance(prosody_detail, list) and prosody_detail:
                payload["prosodyDetail"] = prosody_detail
            status, body = await engine_request(
                session, "POST", 50031, "/v1/synthesis",
                timeout=synth_timeout, json_body=payload,
            )
            if status != 200:
                raise RuntimeError(f"COEIROINK synthesis failed ({status}): {body.decode('utf-8', 'replace')}")
            return body

        else:
            raise ValueError(f"Unsupported engine: {engine}")

async def _handle_ws_synth_request(ws, req_id: str, data: dict):
    """WebSocket経由で受信したMasterからの音声合成要求をローカルエンジンで処理し返信"""
    try:
        engine = data.get("engine", "voicevox")
        speaker_id = data.get("speaker_id", 1)
        text = data.get("text", "")
        speed = float(data.get("speed", 1.0))
        pitch = float(data.get("pitch", 0.0))
        intonation = float(data.get("intonation", 1.0))
        volume = float(data.get("volume", 1.0))
        speaker_uuid = data.get("speaker_uuid", "")
        style_id = int(data.get("style_id", 0))

        audio_bytes = await synthesize_local(
            engine=engine,
            speaker_id=speaker_id,
            text=text,
            speed=speed,
            pitch=pitch,
            intonation=intonation,
            volume=volume,
            speaker_uuid=speaker_uuid,
            style_id=style_id,
            query_data=data.get("query_data"),
            prosody_detail=data.get("prosody_detail"),
            pre_phoneme_length=data.get("pre_phoneme_length"),
            post_phoneme_length=data.get("post_phoneme_length"),
        )
        audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
        await ws.send_json({
            "type": "synthesize_response",
            "req_id": req_id,
            "audio_b64": audio_b64,
            "error": None
        })
    except Exception as e:
        logger.error(f"❌ [WS-Client] Synthesis error for req {req_id}: {e}")
        await ws.send_json({
            "type": "synthesize_response",
            "req_id": req_id,
            "audio_b64": None,
            "error": str(e)
        })

async def ws_client_loop(master_ws_url: str, secret: str, node_id: str, agent: Optional[Any] = None):
    """Master との双方向常時接続 WebSocket クライアントループ (NAT/WAN/異拠点サブネット越え用)"""
    logger.info(f"🚀 [WS-Client] Starting WebSocket client loop to {master_ws_url}")
    reconnect_delay = 3.0

    while True:
        try:
            ws_target = master_ws_url
            sep = "&" if "?" in ws_target else "?"
            if secret:
                ws_target = f"{ws_target}{sep}token={secret}"

            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(ws_target, heartbeat=20.0, max_msg_size=32 * 1024 * 1024) as ws:
                    logger.info(f"🔌 [WS-Client] Connected to Master WebSocket: {master_ws_url}")
                    reconnect_delay = 3.0

                    specs = dict(agent.specs) if (agent and hasattr(agent, "specs")) else {}
                    specs["supports_precomputed_query"] = True
                    installed_names = agent.ram_manager.get_installed_model_names() if (agent and getattr(agent, "ram_manager", None)) else []
                    installed_map = agent.ram_manager.get_installed_models_map() if (agent and getattr(agent, "ram_manager", None)) else {}
                    if installed_names:
                        specs["installed_models"] = installed_names
                    if installed_map:
                        specs["installed_models_map"] = installed_map

                    host_label = await asyncio.to_thread(get_effective_hostname)
                    reg_payload = {
                        "type": "register",
                        "node_id": node_id,
                        "node_name": f"Worker ({host_label})",
                        "engines": list(ENGINES.keys()),
                        "supported_engines": list(ENGINES.keys()),
                        "supported_models": {"coeiroink": installed_names} if installed_names else {},
                        "specs": specs,
                        "capacity": int(specs.get("recommended_max_concurrent", 2)),
                        "priority": int(specs.get("recommended_priority", 2)),
                        "is_cluster_worker": True,
                    }
                    await ws.send_json(reg_payload)

                    async def send_heartbeats():
                        while not ws.closed:
                            await asyncio.sleep(20.0)
                            try:
                                cur_names = agent.ram_manager.get_installed_model_names() if (agent and getattr(agent, "ram_manager", None)) else []
                                await ws.send_json({
                                    "type": "heartbeat",
                                    "supported_models": {"coeiroink": cur_names} if cur_names else {}
                                })
                            except Exception:
                                break

                    hb_task = asyncio.create_task(send_heartbeats())

                    try:
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                try:
                                    data = json.loads(msg.data)
                                except Exception:
                                    continue

                                m_type = data.get("type")
                                if m_type in ("registered", "register_ack"):
                                    logger.info(f"✅ [WS-Client] Registered to Master via WS Tunnel as {data.get('node_id')}")

                                elif m_type == "synthesize_request":
                                    req_id = data.get("req_id")
                                    asyncio.create_task(_handle_ws_synth_request(ws, req_id, data))

                            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                                break
                    finally:
                        hb_task.cancel()

        except Exception as e:
            logger.warning(f"⚠️ [WS-Client] Connection error ({master_ws_url}): {e}. Reconnecting in {reconnect_delay:.1f}s...")
            await asyncio.sleep(reconnect_delay)
            reconnect_delay = min(reconnect_delay * 1.5, 30.0)



def get_resource_usage() -> Dict[str, Any]:
    """
    リアルタイムのリソース使用状況を取得 (CPU%/メモリ/GPU)
    """
    usage: Dict[str, Any] = {}

    # CPU 使用率 (/proc/stat 1秒差分)
    try:
        def _read_cpu_times():
            with open("/proc/stat") as f:
                line = f.readline()
            parts = line.split()
            total = sum(int(x) for x in parts[1:])
            idle  = int(parts[4])
            return total, idle
        t1, i1 = _read_cpu_times()
        time.sleep(0.2)
        t2, i2 = _read_cpu_times()
        dt, di = t2 - t1, i2 - i1
        usage["cpu_percent"] = round((1 - di / dt) * 100, 1) if dt > 0 else 0.0
    except Exception:
        # /proc/stat がない環境 (Windowsコンテナ内等)はスキップ
        usage["cpu_percent"] = None

    # メモリ (/proc/meminfo)
    try:
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k.strip()] = int(v.split()[0])  # kB
        total_kb    = mem.get("MemTotal", 0)
        available_kb = mem.get("MemAvailable", 0)
        used_kb     = total_kb - available_kb
        usage["mem_total_gb"]   = round(total_kb    / 1024 / 1024, 1)
        usage["mem_used_gb"]    = round(used_kb     / 1024 / 1024, 1)
        usage["mem_percent"]    = round(used_kb / total_kb * 100, 1) if total_kb else 0.0
    except Exception:
        usage["mem_total_gb"] = None
        usage["mem_used_gb"]  = None
        usage["mem_percent"]  = None

    # GPU (nvidia-smi)
    try:
        result = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3
        )
        if result.returncode == 0 and result.stdout.strip():
            parts = result.stdout.strip().split(",")
            usage["gpu_util_percent"]  = float(parts[0].strip()) if len(parts) > 0 else None
            usage["gpu_mem_used_mb"]   = int(parts[1].strip())   if len(parts) > 1 else None
            usage["gpu_mem_total_mb"]  = int(parts[2].strip())   if len(parts) > 2 else None
            usage["gpu_temp_celsius"]  = float(parts[3].strip()) if len(parts) > 3 else None
    except Exception:
        pass

    return usage


def get_local_ip() -> str:
    """LAN内の自機IPアドレスを取得"""
    env_ip = os.getenv("WORKER_IP")
    if env_ip and env_ip.strip():
        return env_ip.strip()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def get_effective_hostname() -> str:
    """コンテナ外のホスト名またはマシン名を優先取得 (コンテナID 12文字Hexの露出を防止)"""
    h = os.getenv("HOST_HOSTNAME") or os.getenv("HOSTNAME")
    if h and not re.match(r"^[0-9a-fA-F]{12}$", h.strip()):
        return h.strip()
    node_id = os.getenv("NODE_ID", "")
    if node_id.startswith("worker_"):
        nid_sub = node_id[7:].strip()
        if nid_sub and not re.match(r"^[0-9a-fA-F]{12}$", nid_sub):
            return nid_sub

    # Docker Socket API (/info) からホストマシンの真のホスト名を取得
    docker_sock = "/var/run/docker.sock"
    if os.path.exists(docker_sock):
        try:
            import http.client
            class _UnixConn(http.client.HTTPConnection):
                def __init__(conn_self, sp):
                    super().__init__("localhost", timeout=2.0)
                    conn_self.sp = sp
                def connect(conn_self):
                    conn_self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    conn_self.sock.settimeout(2.0)
                    conn_self.sock.connect(conn_self.sp)
            c = _UnixConn(docker_sock)
            c.request("GET", "/info")
            r = c.getresponse()
            if r.status == 200:
                info_j = json.loads(r.read())
                host_n = info_j.get("Name", "")
                if host_n and not re.match(r"^[0-9a-fA-F]{12}$", host_n.strip()):
                    c.close()
                    return host_n.strip()
            c.close()
        except Exception:
            pass

    # Windows wmic によるホスト名取得
    if platform.system() == "Windows":
        try:
            w_res = subprocess.run(["wmic", "computersystem", "get", "name"], capture_output=True, text=True, timeout=3)
            for line in w_res.stdout.splitlines():
                line = line.strip()
                if line and line.lower() != "name":
                    return line
        except Exception:
            pass

    return socket.gethostname()


def detect_hardware_specs() -> Dict[str, Any]:
    """
    ハードウェアスペックを自動検出して返す。
    Windows: nvidia-smi / wmic を利用
    Linux:   nvidia-smi / /proc/meminfo / nproc を利用
    """
    host_h = get_effective_hostname()
    
    # OS詳細名の検出 (Ubuntu 24.04, Windows 11 等)
    os_detail = platform.platform()
    if platform.system() == "Linux":
        try:
            os_rel = Path("/etc/os-release")
            if os_rel.exists():
                for line in os_rel.read_text(encoding="utf-8").splitlines():
                    if line.startswith("PRETTY_NAME="):
                        os_detail = line.split("=", 1)[1].strip('"').strip("'")
                        break
        except Exception:
            pass
    elif platform.system() == "Windows":
        try:
            w_res = subprocess.run(["wmic", "os", "get", "Caption", "/value"], capture_output=True, text=True, timeout=4)
            for line in w_res.stdout.splitlines():
                if "Caption=" in line:
                    os_detail = line.split("=", 1)[1].strip()
                    break
        except Exception:
            pass

    # Docker Engine バージョンの検出
    docker_ver = "N/A"
    docker_sock = "/var/run/docker.sock"
    if os.path.exists(docker_sock):
        try:
            import http.client
            class _UnixConn(http.client.HTTPConnection):
                def __init__(conn_self, sp):
                    super().__init__("localhost", timeout=2.0)
                    conn_self.sp = sp
                def connect(conn_self):
                    conn_self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    conn_self.sock.settimeout(2.0)
                    conn_self.sock.connect(conn_self.sp)
            c = _UnixConn(docker_sock)
            c.request("GET", "/version")
            r = c.getresponse()
            if r.status == 200:
                v_json = json.loads(r.read())
                docker_ver = v_json.get("Version", "N/A")
            c.close()
        except Exception:
            pass
    if docker_ver == "N/A":
        try:
            d_res = subprocess.run(["docker", "--version"], capture_output=True, text=True, timeout=3)
            if d_res.returncode == 0 and d_res.stdout:
                docker_ver = d_res.stdout.strip().replace("Docker version ", "").split(",")[0].strip()
        except Exception:
            pass

    env_owner = (os.getenv("TTSBOT_WORKER_OWNER") or os.getenv("WORKER_OWNER") or "").strip()
    specs: Dict[str, Any] = {
        "hostname": host_h,
        "host_hostname": host_h,
        "platform": platform.system(),
        "os": os_detail,
        "os_name": os_detail,
        "docker_version": docker_ver,
        "cpu_count": os.cpu_count() or 1,
        "total_ram_gb": 0.0,
        "gpu": False,
        "gpu_name": "",
        "gpu_vram_mb": 0,
        "gpu_compute_cap": "",
        "gpu_driver_version": "",
        "recommended_max_concurrent": 1,
        "recommended_priority": 2,
        "owner_name": env_owner,
    }

    # --- RAM ---
    try:
        if platform.system() == "Linux":
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        kb = int(line.split()[1])
                        specs["total_ram_gb"] = round(kb / 1024 / 1024, 1)
                        break
        elif platform.system() == "Windows":
            result = subprocess.run(
                ["wmic", "ComputerSystem", "get", "TotalPhysicalMemory", "/value"],
                capture_output=True, text=True, timeout=5
            )
            for line in result.stdout.splitlines():
                if "TotalPhysicalMemory=" in line:
                    specs["total_ram_gb"] = round(int(line.split("=")[1]) / 1024 / 1024 / 1024, 1)
    except Exception as e:
        logger.debug(f"RAM 検出失敗: {e}")

    # --- GPU 検出 (環境変数または nvidia-smi) ---
    env_has_gpu = os.getenv("HAS_GPU", "").lower() in ("true", "1", "yes")
    env_gpu_name = os.getenv("GPU_NAME", "").strip()
    try:
        env_gpu_vram = int(os.getenv("GPU_VRAM_MB", "0") or "0")
    except ValueError:
        env_gpu_vram = 0

    if env_has_gpu:
        specs["gpu"] = True
        specs["gpu_name"] = env_gpu_name
        specs["gpu_vram_mb"] = env_gpu_vram
    env_cc = os.getenv("GPU_COMPUTE_CAP", "").strip()
    env_drv = os.getenv("GPU_DRIVER_VERSION", "").strip()
    if env_cc:
        specs["gpu_compute_cap"] = env_cc
    if env_drv:
        specs["gpu_driver_version"] = env_drv

    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,compute_cap,driver_version", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8
        )
        if result.returncode == 0 and result.stdout.strip():
            parts = [p.strip() for p in result.stdout.strip().splitlines()[0].split(",")]
            if len(parts) >= 2:
                specs["gpu"] = True
                specs["gpu_name"] = parts[0]
                specs["gpu_vram_mb"] = int(parts[1])
            if len(parts) >= 4:
                specs["gpu_compute_cap"] = parts[2]
                specs["gpu_driver_version"] = parts[3]
        else:
            # 古いドライバで compute_cap クエリに非対応な場合のフォールバック
            result_fb = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=8
            )
            if result_fb.returncode == 0 and result_fb.stdout.strip():
                parts = [p.strip() for p in result_fb.stdout.strip().splitlines()[0].split(",")]
                if len(parts) >= 2:
                    specs["gpu"] = True
                    specs["gpu_name"] = parts[0]
                    specs["gpu_vram_mb"] = int(parts[1])
    except Exception as e:
        logger.debug(f"GPU 直接検出スキップ (nvidia-smi): {e}")

    # --- 動的推奨パラメーター計算 ---
    ram = specs["total_ram_gb"]
    cpus = specs["cpu_count"]
    has_gpu = specs["gpu"]
    vram = specs["gpu_vram_mb"]

    # 同時実行数: GPUあり&VRAMが多ければ並列化、CPUのみは保守的に
    if has_gpu and vram >= 8000:
        recommended_concurrent = min(3, max(1, int(vram / 4000)))
        recommended_priority = 1  # GPU ノードは最優先
    elif has_gpu and vram >= 4000:
        recommended_concurrent = 2
        recommended_priority = 1
    elif ram >= 16:
        recommended_concurrent = min(2, max(1, int(ram / 8)))
        recommended_priority = 2
    else:
        recommended_concurrent = 1
        recommended_priority = 2

    # CPU コア数でも上限を設ける
    recommended_concurrent = min(recommended_concurrent, max(1, cpus // 2))

    specs["recommended_max_concurrent"] = recommended_concurrent
    specs["recommended_priority"] = recommended_priority

    # --- 動的リソース割り当て計算 (CPUコア・RAM・スレッド数) ---
    # 1. CPU コア / スレッド数
    if has_gpu:
        # GPUマシン: 推論はCUDA実行のためCPUは前処理/後処理用。
        # 余裕を持たせつつOSや他アプリを阻害しないよう最大8コアまで動的割り当て
        alloc_cpus = max(2, min(8, cpus // 2))
        thread_num = max(2, min(8, alloc_cpus))
    else:
        # CPUマシン (共用サーバー等): 最大半分、かつ共用配慮で最大4コア
        alloc_cpus = max(1, min(4, cpus // 2))
        thread_num = max(1, alloc_cpus)

    # 2. RAM 割り当て
    # 物理RAMの最大 50% を TTS コンテナ全体の使用枠とする
    if ram > 0:
        if has_gpu:
            # GPU専用機: 実RAMの50%を配分 (下限4GB, 上限24GB)
            alloc_ram_gb = max(4.0, min(24.0, ram * 0.5))
        else:
            # CPU共用機: 実RAMの50%だが共用配慮で最大8GB上限
            alloc_ram_gb = max(2.0, min(8.0, ram * 0.5))
    else:
        alloc_ram_gb = 4.0

    # 各エンジンへの配分 (VOICEVOX: 35%, SHAREVOX: 30%, COEIROINK: 35%)
    ram_vv = max(1, int(round(alloc_ram_gb * 0.35)))
    ram_sv = max(1, int(round(alloc_ram_gb * 0.30)))
    ram_ci = max(2 if not has_gpu else 4, int(round(alloc_ram_gb * 0.35)))

    specs["alloc_cpus"] = alloc_cpus
    specs["thread_num"] = thread_num
    specs["alloc_ram_gb"] = alloc_ram_gb
    specs["ram_vv"] = ram_vv
    specs["ram_sv"] = ram_sv
    specs["ram_ci"] = ram_ci

    logger.info(
        f"🖥️  ハードウェア検出: RAM={ram}GB (割当計={alloc_ram_gb}GB: VV={ram_vv}G/SV={ram_sv}G/CI={ram_ci}G) "
        f"CPU={cpus}コア (割当={alloc_cpus}コア/スレッド={thread_num}) "
        f"GPU={'あり (' + specs['gpu_name'] + ' ' + str(vram) + 'MB)' if has_gpu else 'なし'} "
        f"→ 推奨並列数={recommended_concurrent} 優先度={recommended_priority}"
    )
    return specs


class DockerAPI:
    """Docker UNIX Socket (/var/run/docker.sock) 経由で Docker Engine API を直接操作する軽量クライアント"""
    def __init__(self, socket_path: str = "/var/run/docker.sock"):
        self.socket_path = socket_path

    def is_available(self) -> bool:
        return os.path.exists(self.socket_path)

    def request(self, method: str, path: str, body: Optional[Any] = None, timeout: int = 30) -> Tuple[int, Any]:
        if not self.is_available():
            return -1, "docker.sock not found"
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(self.socket_path)
            conn = http.client.HTTPConnection("localhost")
            conn.sock = sock
            headers = {"Host": "localhost"}
            payload = None
            if body is not None:
                payload = json.dumps(body)
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8", errors="replace")
            conn.close()
            try:
                parsed = json.loads(data)
            except Exception:
                parsed = data
            return resp.status, parsed
        except Exception as e:
            return -1, str(e)

    def inspect_container(self, name_or_id: str) -> Optional[Dict[str, Any]]:
        status, data = self.request("GET", f"/containers/{name_or_id}/json")
        if status == 200 and isinstance(data, dict):
            return data
        return None

    def is_running(self, name: str) -> bool:
        data = self.inspect_container(name)
        if data:
            return bool(data.get("State", {}).get("Running", False))
        return False

    def start_container(self, name: str) -> Tuple[int, Any]:
        return self.request("POST", f"/containers/{name}/start")

    def stop_container(self, name: str, timeout: int = 5) -> Tuple[int, Any]:
        return self.request("POST", f"/containers/{name}/stop?t={timeout}")

    def restart_container(self, name: str, timeout: int = 5) -> Tuple[int, Any]:
        return self.request("POST", f"/containers/{name}/restart?t={timeout}")

    def remove_container(self, name: str, force: bool = True) -> Tuple[int, Any]:
        """コンテナを強制停止・削除 (Conflict防止)"""
        try:
            self.stop_container(name, timeout=2)
        except Exception:
            pass
        return self.request("DELETE", f"/containers/{name}?force={'true' if force else 'false'}&v=true")

    def ensure_image(self, image_tag: str) -> bool:
        status, _ = self.request("GET", f"/images/{image_tag}/json")
        if status == 200:
            return True
        img, tag = image_tag.split(":", 1) if ":" in image_tag else (image_tag, "latest")
        logger.info(f"📥 Docker イメージ {image_tag} を pull しています...")
        status, _ = self.request("POST", f"/images/create?fromImage={img}&tag={tag}", timeout=180)
        return status in (200, 204)

    def exec_cmd(self, name: str, cmd: List[str], timeout: int = 15) -> Tuple[int, str]:
        """コンテナ内でコマンドを実行して出力を取得"""
        payload = {
            "AttachStdout": True,
            "AttachStderr": True,
            "Tty": False,
            "Cmd": cmd
        }
        status, res = self.request("POST", f"/containers/{name}/exec", body=payload, timeout=timeout)
        if status != 201 or not isinstance(res, dict) or "Id" not in res:
            return -1, f"Failed to create exec: {res}"
        exec_id = res["Id"]
        status, out = self.request("POST", f"/exec/{exec_id}/start", body={"Detach": False, "Tty": False}, timeout=timeout)
        if isinstance(out, str):
            clean_lines = []
            for line in out.splitlines():
                if len(line) >= 8 and line[:8].isascii():
                    clean_lines.append(line[8:])
                else:
                    clean_lines.append(line)
            return status, "\n".join(clean_lines)
        return status, str(out)

    def get_container_logs(self, name: str, tail: int = 50) -> str:
        status, out = self.request("GET", f"/containers/{name}/logs?stdout=true&stderr=true&tail={tail}", timeout=5)
        if isinstance(out, str):
            clean_lines = []
            _ctrl_re = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
            for line in out.splitlines():
                # 先頭8バイトにDocker Multiplexヘッダー (0x01/0x02等) がある場合は切り落とす
                if len(line) >= 8 and (ord(line[0]) in (1, 2) or ord(line[0]) == 0):
                    line = line[8:]
                # NULLバイトおよびバイナリ制御文字を完全除去
                sanitized = _ctrl_re.sub('', line).strip('\r')
                if sanitized.strip():
                    clean_lines.append(sanitized)
            return "\n".join(clean_lines)
        return str(out)

    def get_host_work_dir(self, agent_container_name: str = "ttsworker-agent") -> Optional[str]:
        """Agent コンテナの Labels, Mounts または Binds からホスト側の作業ディレクトリのパスを特定"""
        data = self.inspect_container(agent_container_name)
        if not data:
            return None

        def _is_host_path(p: str) -> bool:
            # "/work" や "/work/..." はコンテナ内のパス。ヘルパーコンテナ (作業ディレクトリ /work) から compose を
            # 実行した場合にラベルやマウント元へ残ることがあり、ホストのパスとして使うと誤ったマウントになる
            norm = (p or "").replace("\\", "/").rstrip("/")
            return bool(norm) and norm != "/work" and not norm.startswith("/work/")

        # 0) Compose v2 の標準ラベル com.docker.compose.project.working_dir を最優先 (最も確実)
        labels = data.get("Config", {}).get("Labels") or {}
        comp_wd = labels.get("com.docker.compose.project.working_dir")
        if comp_wd and _is_host_path(comp_wd):
            is_posix = comp_wd.startswith("/")
            is_win = len(comp_wd) >= 2 and comp_wd[0].isalpha() and comp_wd[1] == ":"
            if is_posix or is_win:
                return comp_wd

        # 1) トップレベルの Mounts を検索 (Docker Engine API 標準)
        mounts = data.get("Mounts") or []
        for m in mounts:
            if isinstance(m, dict):
                dest = m.get("Destination", "")
                src = m.get("Source", "")
                if dest == "/work" and src and _is_host_path(src):
                    return src
        for m in mounts:
            if isinstance(m, dict):
                dest = m.get("Destination", "")
                src = m.get("Source", "")
                if dest == "/app" and src:
                    parent = src.rstrip("/\\")
                    for _ in range(2):
                        p_base = os.path.basename(parent).lower()
                        if p_base in ("agent", "docker"):
                            parent = os.path.dirname(parent)
                    if _is_host_path(parent):
                        return parent

        # 2) HostConfig.Binds を検索 (レガシー)
        binds = data.get("HostConfig", {}).get("Binds") or []
        for b in binds:
            if ":/work" in b and _is_host_path(b.split(":/work")[0]):
                return b.split(":/work")[0]
        for b in binds:
            if ":/app" in b:
                host_app = b.split(":/app")[0]
                parent = host_app.rstrip("/\\")
                for _ in range(2):
                    p_base = os.path.basename(parent).lower()
                    if p_base in ("agent", "docker"):
                        parent = os.path.dirname(parent)
                if _is_host_path(parent):
                    return parent
        return None

    def get_compose_project_name(self, compose_file_name: str = "") -> str:
        """Compose ファイルに応じて完全分離されたプロジェクト名を返す"""
        fname = compose_file_name.lower()
        if "agent" in fname:
            return "ttsbot-worker-agent"
        if "voice_clone" in fname or "voice-clone" in fname:
            return "ttsbot-voice-clone"
        if "hayamimi" in fname:
            return "ttsbot-hayamimi"
        if "worker" in fname or "engine" in fname:
            return "ttsbot-worker-engines"

        # 不明な場合のみ既存エンジンコンテナまたはホストディレクトリ名から取得 (ttsworker-agent は除外)
        for cname in ["ttsworker-voicevox", "ttsworker-coeiroink", "ttsworker-sharevox"]:
            data = self.inspect_container(cname)
            if data:
                proj = data.get("Config", {}).get("Labels", {}).get("com.docker.compose.project")
                if proj and proj != "ttsbot-worker-agent":
                    return proj
        host_work = self.get_host_work_dir() or ""
        base = os.path.basename(host_work.rstrip("/\\"))
        return base or "ttsbot-worker-engines"

    def cleanup_stale_compose_helpers(self, max_age_seconds: int = 7200) -> int:
        """
        停止済み (exited / dead / created) または指定秒数以上経過してスタックした
        一時ヘルパーコンテナ (tts-compose-helper-*) のみを安全に一掃する。
        進行中の新しいヘルパーや他コンテナには一切触れない。
        """
        if not self.is_available():
            return 0
        status, containers = self.request("GET", "/containers/json?all=1", timeout=10)
        if status != 200 or not isinstance(containers, list):
            return 0

        now = time.time()
        removed = 0
        helper_re = re.compile(r"^tts-compose-(vc-)?helper-(\d+)(?:-[0-9a-f]+)?$")

        for c in containers:
            if not isinstance(c, dict):
                continue
            cid = c.get("Id")
            names = c.get("Names") or []
            if not cid or not isinstance(names, list):
                continue

            matched_ts: Optional[int] = None
            matched_name = ""
            is_vc_helper = False
            for raw_name in names:
                clean_name = str(raw_name).lstrip("/")
                m = helper_re.match(clean_name)
                if m:
                    matched_name = clean_name
                    is_vc_helper = bool(m.group(1))
                    try:
                        matched_ts = int(m.group(2))
                    except ValueError:
                        matched_ts = None
                    break

            if not matched_name:
                continue

            state = str(c.get("State") or "").lower()
            created_raw = c.get("Created")
            created_ts = (
                float(created_raw)
                if isinstance(created_raw, (int, float))
                else (float(matched_ts) if matched_ts else 0.0)
            )
            age = (now - created_ts) if created_ts > 0 else (max_age_seconds + 1)
            # デフォルトは 2 時間超のみ回収 (#8a)。明示引数 max_age_seconds 指定時は呼び出し元を尊重する
            effective_max_age = max(max_age_seconds, 3600) if is_vc_helper else max_age_seconds

            should_remove = state in ("exited", "dead", "created") or (
                effective_max_age >= 0 and age >= effective_max_age
            )
            if not should_remove:
                continue

            del_status, _ = self.request("DELETE", f"/containers/{cid}?force=1&v=1", timeout=10)
            if del_status in (200, 204, 404):
                removed += 1

        if removed > 0:
            logger.info(
                f"🧹 [ComposeHelper GC] 残留していた tts-compose-helper コンテナを {removed} 個クリーンアップしました。"
            )
        return removed

    def run_compose_via_helper(
        self,
        work_dir: str,
        compose_file_name: str,
        compose_args: List[str],
        detach: bool = False,
        timeout: int = 300,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, str]:
        """docker:cli ヘルパーコンテナを起動して docker compose コマンドを実行"""
        if not self.is_available():
            return 1, "docker.sock not available"

        try:
            self.cleanup_stale_compose_helpers()
        except Exception:
            pass

        host_work = self.get_host_work_dir() or work_dir
        proj_name = self.get_compose_project_name(compose_file_name)
        self.ensure_image("docker:cli")

        # 既存コンテナとのConflictを防ぐため、up時はプロジェクト名指定と--force-recreateを付与
        args = list(compose_args)
        if "up" in args and "--force-recreate" not in args:
            args.append("--force-recreate")

        # エンジンコンテナ起動時は、過去に別プロジェクトやゾンビとして作られた同名コンテナをシェルレベルで強制排除
        cleanup_prefix = ""
        is_voice_clone_compose = "voice_clone" in compose_file_name.lower() or "voice-clone" in compose_file_name.lower()
        is_hayamimi_compose = "hayamimi" in compose_file_name.lower()
        if is_voice_clone_compose and "up" in args:
            cleanup_prefix = f"docker rm -f {VOICE_CLONE_CONTAINER_NAME} 2>/dev/null || true; "
        elif is_hayamimi_compose and "up" in args:
            cleanup_prefix = f"docker rm -f {HAYAMIMI_CONTAINER_NAME} 2>/dev/null || true; "
        elif "worker" in compose_file_name.lower() and "up" in args:
            service_cnames = {
                "worker-voicevox": "ttsworker-voicevox",
                "worker-sharevox": "ttsworker-sharevox",
                "worker-coeiroink": "ttsworker-coeiroink",
            }
            specified = [service_cnames[s] for s in service_cnames if s in args]
            if specified:
                cleanup_prefix = f"docker rm -f {' '.join(specified)} 2>/dev/null || true; "
            else:
                cleanup_prefix = "docker rm -f ttsworker-voicevox ttsworker-sharevox ttsworker-coeiroink 2>/dev/null || true; "

        cmd_str = f"{cleanup_prefix}docker compose -p {proj_name} -f {compose_file_name} " + " ".join(args)
        if detach:
            cmd_str = f"sleep 2 && {cmd_str}"

        # Windows パス (C:\Users\...) を Docker Binds 用に正規化 (//c/Users/...)
        bind_work = host_work
        if len(bind_work) >= 2 and bind_work[0].isalpha() and bind_work[1] == ":":
            drive = bind_work[0].lower()
            rest = bind_work[2:].replace("\\", "/").lstrip("/")
            bind_work = f"//{drive}/{rest}"

        # detach=True (非同期投げっぱなし) は終了後に Docker デーモン側で自動削除 (AutoRemove=True) させ、
        # detach=False (同期待機) は /logs 回収後に finally で確実に明示削除する。
        payload = {
            "Image": "docker:cli",
            "Cmd": ["sh", "-c", cmd_str],
            "WorkingDir": "/work",
            "HostConfig": {
                "Binds": [
                    "/var/run/docker.sock:/var/run/docker.sock",
                    f"{bind_work}:/work"
                ],
                "AutoRemove": bool(detach)
            }
        }

        if is_voice_clone_compose:
            helper_name = f"tts-compose-vc-helper-{int(time.time())}-{os.urandom(2).hex()}"
        elif is_hayamimi_compose:
            helper_name = f"tts-compose-hm-helper-{int(time.time())}-{os.urandom(2).hex()}"
        else:
            helper_name = f"tts-compose-helper-{int(time.time())}-{os.urandom(2).hex()}"
        if extra_env:
            payload["Env"] = [f"{k}={v}" for k, v in extra_env.items() if k]
        status, res = self.request("POST", f"/containers/create?name={helper_name}", body=payload)
        if status not in (200, 201) or not isinstance(res, dict) or "Id" not in res:
            return 1, f"Failed to create helper container: {res}"

        cid = res["Id"]
        if detach:
            status, _ = self.request("POST", f"/containers/{cid}/start")
            if status not in (200, 204):
                self.request("DELETE", f"/containers/{cid}?force=1&v=1", timeout=10)
                return 1, f"Failed to start helper container: status={status}"
            return 0, "Helper container started in background"

        try:
            status, _ = self.request("POST", f"/containers/{cid}/start")
            if status not in (200, 204):
                return 1, f"Failed to start helper container: status={status}"

            status, wait_res = self.request("POST", f"/containers/{cid}/wait", timeout=timeout)
            exit_code = wait_res.get("StatusCode", 1) if isinstance(wait_res, dict) else 1

            status, raw_logs = self.request("GET", f"/containers/{cid}/logs?stdout=1&stderr=1", timeout=30)
            log_text = raw_logs if isinstance(raw_logs, str) else str(raw_logs)
            return exit_code, log_text
        finally:
            # 正常終了・start失敗・waitタイムアウト・例外のいずれでも確実に破棄
            self.request("DELETE", f"/containers/{cid}?force=1&v=1", timeout=15)

docker_api = DockerAPI()


def log_compose_result(label: str, code: int, output: str) -> None:
    """compose の結果を記録する。失敗したときは出力の末尾を添える"""
    if code == 0:
        logger.info(f"✅ {label} 完了")
    else:
        logger.error(f"❌ {label} 失敗 (rc={code}): {str(output or '').strip()[-600:] or '出力なし (時間切れの可能性)'}")


def ensure_compose_project_isolation(work_dir: str) -> bool:
    """
    docker-compose.worker.yml と docker-compose.agent.yml のプロジェクト名を完全物理分離。
    同一プロジェクト判定によるコンテナ誤削除（--remove-orphans や Compose 操作時の自己削除）を恒久防止。
    """
    updated = False
    # 1. worker.yml (engines)
    w_path = os.path.join(work_dir, "docker-compose.worker.yml")
    if os.path.exists(w_path):
        try:
            with open(w_path, "r", encoding="utf-8") as f:
                w_content = f.read()
            if not w_content.strip():
                # Docker Desktop の再起動直後などでバインドマウントが未準備だと空に見える。
                # ここで書き戻すと本来の定義を「name 行だけ」で上書きしてしまうため触らない
                logger.warning(f"⚠️ {w_path} が空に見えるため、プロジェクト名の自動設定をスキップします (マウント未準備の可能性)")
            elif "name: ttsbot-worker-engines" not in w_content:
                if re.search(r"^name:\s*.*$", w_content, re.MULTILINE):
                    w_new = re.sub(r"^name:\s*.*$", "name: ttsbot-worker-engines", w_content, flags=re.MULTILINE)
                else:
                    w_new = "name: ttsbot-worker-engines\n\n" + w_content
                with open(w_path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(w_new)
                logger.info(f"🛡️ {w_path} に 'name: ttsbot-worker-engines' を自動設定しました")
                updated = True
        except Exception as e:
            logger.warning(f"⚠️ {w_path} のプロジェクト名分離設定失敗: {e}")

    # 2. agent.yml (agent)
    a_path = os.path.join(work_dir, "docker-compose.agent.yml")
    if os.path.exists(a_path):
        try:
            with open(a_path, "r", encoding="utf-8") as f:
                a_content = f.read()
            if not a_content.strip():
                logger.warning(f"⚠️ {a_path} が空に見えるため、自動設定をスキップします (マウント未準備の可能性)")
                return updated
            a_new = rewrite_agent_python_image(a_content)
            image_changed = a_new != a_content
            name_changed = False
            if "name: ttsbot-worker-agent" not in a_new:
                if re.search(r"^name:\s*.*$", a_new, re.MULTILINE):
                    a_new = re.sub(r"^name:\s*.*$", "name: ttsbot-worker-agent", a_new, flags=re.MULTILINE)
                else:
                    a_new = "name: ttsbot-worker-agent\n\n" + a_new
                name_changed = True
            if image_changed or name_changed:
                with open(a_path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(a_new)
                if image_changed:
                    logger.info(f"🐍 {a_path} の Agent イメージを {AGENT_PYTHON_IMAGE} に更新しました")
                if name_changed:
                    logger.info(f"🛡️ {a_path} に 'name: ttsbot-worker-agent' を自動設定しました")
                updated = True
        except Exception as e:
            logger.warning(f"⚠️ {a_path} のプロジェクト名分離設定失敗: {e}")

    return updated

AGENT_RECREATE_COMPOSE_NAME = "docker-compose.agent.recreate.yml"


def build_agent_recreate_compose(compose_path: str, host_work: Optional[str]) -> Optional[str]:
    """
    Agent コンテナ再作成用に、compose の相対パス (./...) をホストの絶対パスへ置き換えたコピーを作成してパスを返す。

    Agent コンテナ内やヘルパーコンテナ (作業ディレクトリ /work) から compose を実行すると、相対パスが
    「ホスト上の /work/...」として解決され、存在しないディレクトリがマウントされて Agent が起動不能になる。
    エンジン用 compose と同じく絶対パスにしてから実行する。ホストのパスが特定できない場合は None。
    """
    if not host_work:
        return None
    if len(host_work) >= 2 and host_work[0].isalpha() and host_work[1] == ":":
        norm = host_work.replace("\\", "/").rstrip("/")
    elif host_work.startswith("/"):
        norm = host_work.rstrip("/")
    else:
        return None
    if not norm or norm == "/work" or norm.startswith("/work/"):
        return None
    try:
        with open(compose_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return None
    if not content.strip():
        return None

    def _repl(m: "re.Match[str]") -> str:
        rel = m.group(2).strip("/")
        return f"{m.group(1)}{norm + '/' + rel if rel else norm}{m.group(3)}"

    new_content = re.sub(r'^(\s*-\s*["\']?)\.(/[^:"\'\n]*)?(:[^\n]*)$', _repl, content, flags=re.MULTILINE)
    out_path = os.path.join(os.path.dirname(compose_path) or ".", AGENT_RECREATE_COMPOSE_NAME)
    try:
        with open(out_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(new_content)
    except Exception as e:
        logger.warning(f"⚠️ 再作成用 compose の作成に失敗しました: {e}")
        return None
    return out_path


def ensure_agent_compose_runtime(compose_path: str) -> bool:
    """docker-compose.agent.yml の Python イメージ (AGENT_PYTHON_IMAGE) とプロジェクト名を整える"""
    work_dir = os.path.dirname(compose_path) or resolve_work_dir()
    return ensure_compose_project_isolation(work_dir)


def run_docker_cmd(*args) -> Tuple[int, str]:
    """Docker コマンドを実行 (CLI があれば CLI、なければ Docker Socket API 経由)"""
    if shutil.which("docker"):
        cmd = ["docker", *args]
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
            return res.returncode, res.stdout.strip() or res.stderr.strip()
        except Exception as e:
            return 1, str(e)

    # CLI がない場合の API フォールバック
    if not docker_api.is_available():
        return 1, "docker CLI and docker.sock are not available"

    if len(args) >= 1:
        subcmd = args[0]
        if subcmd == "inspect" and len(args) >= 4 and args[1] == "-f" and args[2] == "{{.State.Running}}":
            cname = args[3]
            running = docker_api.is_running(cname)
            return (0, "true") if running else (0, "false")
        elif subcmd == "start" and len(args) >= 2:
            cname = args[1]
            status, res = docker_api.start_container(cname)
            return (0, "started") if status in (200, 204, 304) else (1, str(res))
        elif subcmd == "stop" and len(args) >= 2:
            cname = args[-1]
            status, res = docker_api.stop_container(cname, 5)
            return (0, "stopped") if status in (200, 204, 304) else (1, str(res))
        elif subcmd == "restart" and len(args) >= 2:
            cname = args[-1]
            status, res = docker_api.restart_container(cname, 5)
            return (0, "restarted") if status in (200, 204) else (1, str(res))

    return 1, f"Unsupported docker command without CLI: {args}"


def is_container_running(container_name: str) -> bool:
    """コンテナが起動中かチェック"""
    if docker_api.is_available():
        return docker_api.is_running(container_name)
    code, out = run_docker_cmd("inspect", "-f", "{{.State.Running}}", container_name)
    return code == 0 and out.lower() == "true"


def is_container_existing(container_name: str) -> bool:
    """コンテナがDocker上に実在するか (停止中含む) をチェック"""
    if docker_api.is_available():
        return docker_api.inspect_container(container_name) is not None
    code, out = run_docker_cmd("inspect", "-f", "{{.State.Status}}", container_name)
    if code != 0 or "no such" in out.lower() or "not found" in out.lower():
        return False
    return True


def get_container_started_at(container_name: str) -> str:
    """コンテナの State.StartedAt (起動のたびに変わる) を取得。取得できなければ空文字"""
    if docker_api.is_available():
        data = docker_api.inspect_container(container_name)
        if not data:
            return ""
        return str(data.get("State", {}).get("StartedAt") or "")
    code, out = run_docker_cmd("inspect", "-f", "{{.State.StartedAt}}", container_name)
    if code != 0:
        return ""
    return out.strip()


def inspect_voice_clone_container() -> Dict[str, Any]:
    """ボイスクローンのコンテナの有無・稼働・起動時刻・イメージ名 (定期連絡と自動停止で使う)"""
    data: Dict[str, Any] = {}
    if docker_api.is_available():
        data = docker_api.inspect_container(VOICE_CLONE_CONTAINER_NAME) or {}
    else:
        code, out = run_docker_cmd("inspect", VOICE_CLONE_CONTAINER_NAME)
        if code == 0:
            try:
                data = json.loads(out)[0]
            except (ValueError, IndexError, KeyError):
                data = {}
    state = data.get("State") or {}
    return {
        "exists": bool(data),
        "running": bool(state.get("Running")),
        "started_at": str(state.get("StartedAt") or ""),
        "image": str((data.get("Config") or {}).get("Image") or ""),
    }


def get_container_status(container_name: str) -> str:
    """コンテナのState.Status (running, restarting, exited, not_found等) を取得"""
    if docker_api.is_available():
        data = docker_api.inspect_container(container_name)
        if not data:
            return "not_found"
        return str(data.get("State", {}).get("Status", "unknown")).lower()
    code, out = run_docker_cmd("inspect", "-f", "{{.State.Status}}", container_name)
    if code != 0 or "no such" in out.lower() or "not found" in out.lower():
        return "not_found"
    return out.strip().lower()


# モデル転送用の一時 tar の名前。起動時の掃除で、ほかのプログラムのファイルと区別するために使う
MODEL_TAR_PREFIX = "ttsbot-model-"


class WorkerAgent:
    def __init__(self):
        self.node_id = NODE_ID
        self.local_ip = get_local_ip()
        self.registered_to_master: bool = False
        self.specs = detect_hardware_specs()
        self.last_used_time: Dict[str, float] = {k: 0.0 for k in ENGINES}
        self._vc_last_used: float = time.time()  # ボイスクローンの自動停止の起点 (VC に人がいた時刻・起動した時刻)
        self._vc_seen_start: str = ""            # 直近に確認したボイスクローンのコンテナの起動時刻
        self._vc_seen_at: float = 0.0
        self._vc_ready_start: str = ""           # 準備完了を確認した起動時刻 (起動ごとに 1 回だけ確認する)
        self.rsync_proc: Optional[subprocess.Popen] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._update_lock = asyncio.Lock()
        self._vc_deploy_lock = asyncio.Lock()
        self._vc_deploy_state: Dict[str, Any] = {
            "state": "idle",
            "message": "",
            "error": "",
            "started_at": 0.0,
            "finished_at": 0.0,
            "logs": [],
        }
        self._hm_deploy_lock = asyncio.Lock()
        self._hm_deploy_state: Dict[str, Any] = {
            "state": "idle",
            "message": "",
            "error": "",
            "image_ref": HAYAMIMI_DEFAULT_IMAGE,
            "port": HAYAMIMI_PORT,
            "started_at": 0.0,
            "finished_at": 0.0,
            "logs": [],
        }
        self._last_resource_usage: Dict[str, Any] = {}
        self._last_resource_time: float = 0.0
        self._starting_engines: set = set()  # 起動処理中のエンジン（停止割り込み保護用）
        # GPU 版 COEIROINK の初回推論ウォームアップ (コンテナ起動ごとに 1 回。初回は GPU 初期化で 20 秒超かかる)
        self._coeiroink_warmed_started_at: str = ""
        self._coeiroink_warmup_task: Optional[asyncio.Task] = None
        self._coeiroink_warmup_failures: int = 0
        self._coeiroink_warmup_last_failure: float = 0.0
        self.engine_healthy: Dict[str, bool] = {k: True for k in ENGINES}  # 直近ヘルスプローブ結果
        self.engine_fail_count: Dict[str, int] = {k: 0 for k in ENGINES}   # 連続失敗カウンタ (3回で再起動)
        self.engine_restart_count: Dict[str, int] = {k: 0 for k in ENGINES} # 連続再起動カウンタ (2回でLevel-2クリーン再作成)
        saved = load_engine_states()
        self.engine_states: Dict[str, str] = saved["states"]                 # 使わないエンジン {エンジン: "paused" | "removed"}
        self._outdated_engines: set = set(saved["outdated"])                 # 止めている間に構成が更新されたエンジン
        self._ws_tunnel_task: Optional[asyncio.Task] = None                  # WebSocket トンネルタスク (項目⑱)
        self._direct_reachable_streak: int = 0                               # 直接到達可能の連続確認回数 (トンネル停止判定)
        self._models_sync_lock = asyncio.Lock()                              # モデルPull同期排他ロック (項目⑲)
        self._models_upload_lock = asyncio.Lock()                            # モデルPushアップロード排他ロック (項目⑲)
        self._uploading_models: set = set()                                  # アップロード中モデル名セット
        self._model_upload_cooldowns: Dict[str, float] = {}                  # Push失敗時クーリングタイム (再試行抑止・子プロセス増殖防止)
        self._model_pull_cooldowns: Dict[str, float] = {}                    # Pull失敗時クーリングタイム (再試行抑止)
        self.idle_policy: Optional[Dict[str, Any]] = None                    # Master から配信されるエンジン自動停止設定 (未配信なら環境変数の値)

        # Compose プロジェクト完全物理分離の自己点検・補完
        try:
            ensure_compose_project_isolation(resolve_work_dir())
        except Exception as e:
            logger.debug(f"Compose プロジェクト名自己点検スキップ: {e}")

        # COEIROINK 動的RAMDisk マネージャー初期化
        try:
            self.ram_manager = CoeiroinkWorkerRamManager(resolve_work_dir())
            self.ram_manager.setup_hybrid_structure()
        except Exception as e:
            logger.error(f"⚠️ [WorkerRAM] CoeiroinkWorkerRamManager初期化エラー: {e}")
            self.ram_manager = None


    async def ensure_engine_stack_exists(self) -> bool:
        """全エンジンコンテナの実在性を検証し、欠損していればComposeから自動復元 (スタック消失の恒久防止)"""
        if self._update_lock.locked():
            return False  # 更新中はコンテナを意図的に作り直しているため、手を出さない
        missing = []
        for eng, meta in ENGINES.items():
            if eng in self.engine_states:
                continue
            cname = meta["container_name"]
            if not is_container_existing(cname):
                missing.append(eng)

        if not missing:
            return True

        logger.warning(f"⚠️ 欠落しているエンジンコンテナを検出しました: {missing}。docker compose up で自動復元します...")
        if await self._create_engine_containers(missing, timeout=180):
            logger.info(f"✅ エンジンスタック ({missing}) を docker compose up で正常に自動復元しました。")
            return True
        logger.error(f"❌ エンジンスタック自動復元失敗: {missing}")
        return False

    # --- エンジンごとの一時停止・削除 (WebUI の設定) ---

    engine_states: Dict[str, str] = {}
    _outdated_engines: set = set()
    _engine_states_changed_at: float = 0.0
    _image_removal_tried: frozenset = frozenset()  # 「削除」でイメージの削除を試したエンジン (使用中なら残るため、繰り返さない)

    def _save_engine_states(self) -> None:
        path = os.path.join(resolve_work_dir(), ENGINE_STATES_FILE)
        try:
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump({"states": self.engine_states, "outdated": sorted(self._outdated_engines)}, f)
            os.replace(path + ".tmp", path)
        except OSError as e:
            logger.warning(f"⚠️ [Engine State] 状態を保存できませんでした: {e}")

    def apply_engine_states(self, data: Any) -> None:
        """Master の応答に含まれるエンジンの状態を反映する。項目が無い応答 (旧 Master など) では変えない"""
        value = data.get("engine_states") if isinstance(data, dict) else None
        if not isinstance(value, dict):
            return
        new = {e: s for e, s in value.items() if e in ENGINES and s in ("paused", "removed")}
        if new == self.engine_states:
            return
        restored = [e for e in self.engine_states if e not in new]
        logger.info(f"🎚️ [Engine State] エンジンの状態を変更します: {self.engine_states} → {new}")
        self.engine_states = new
        self._engine_states_changed_at = time.time()
        self._image_removal_tried = frozenset()
        self._save_engine_states()
        if restored:
            self._engine_restore_task = asyncio.create_task(self._restore_engines(restored))

    async def _restore_engines(self, engines: List[str]) -> None:
        """「使う」に戻したエンジンのコンテナを作る。イメージが無いか構成が古ければ、取得・ビルドから行う"""
        async with self._stack_lock():
            no_image = await asyncio.to_thread(missing_engine_images, engines)
        rebuild = [e for e in engines if e in no_image or e in self._outdated_engines]
        ready = [e for e in engines if e not in rebuild]
        now = time.time()
        for e in engines:
            self.last_used_time[e] = now  # 作成と同時に起動するため、使われなければ通常どおり自動停止させる
        if ready:
            await self._create_engine_containers(ready, timeout=180)
        if rebuild:
            for e in rebuild:
                self._image_rebuild_started()[e] = now
            await self._rebuild_engine_images(rebuild)

    async def _take_down_engine(self, engine: str) -> None:
        """
        使わないエンジンのコンテナを外す。「削除」ならイメージも消す。
        声のモデルと、次に作るときに使うビルドのキャッシュは残す。
        """
        if time.time() - self._engine_states_changed_at < AUTO_UPDATE_DRAIN_GRACE_SECONDS:
            return  # 処理中の合成が終わるのを待つ
        cname = ENGINES[engine]["container_name"]
        async with self._stack_lock():
            state = self.engine_states.get(engine)
            if not state:
                return
            if await asyncio.to_thread(is_container_existing, cname):
                if docker_api.is_available():
                    await asyncio.to_thread(docker_api.remove_container, cname, force=True)
                else:
                    await asyncio.to_thread(run_docker_cmd, "rm", "-f", cname)
                logger.info(f"⏸️ [Engine State] '{engine}' を止めました (状態: {state})。")
                if engine == "coeiroink" and self.ram_manager:
                    await self.ram_manager.release_all()
            if state == "removed" and engine not in self._image_removal_tried:
                self._image_removal_tried = self._image_removal_tried | {engine}
                await asyncio.to_thread(remove_engine_image, engine)
        self.engine_healthy[engine] = True
        self.engine_fail_count[engine] = 0

    def _stack_lock(self) -> asyncio.Lock:
        """エンジンコンテナの作成を 1 件ずつ行うためのロック (並行すると互いのコンテナを消し合う)"""
        return self.__dict__.setdefault("_engine_stack_lock", asyncio.Lock())

    async def _compose_up_engines(self, engines: List[str], timeout: int, build: bool = False) -> bool:
        """指定したエンジンのコンテナだけを docker compose で作成・起動する"""
        args = ["up", "-d"] + (["--build"] if build else []) + [f"worker-{e}" for e in engines]
        work_dir = resolve_work_dir()
        code, out = 1, "docker unavailable"
        if shutil.which("docker"):
            try:
                proc = await asyncio.create_subprocess_exec(
                    "docker", "compose", "-f", WORKER_COMPOSE_FILE, *args,
                    cwd=work_dir, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                try:
                    _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    raise
                code, out = int(proc.returncode or 0), stderr.decode(errors="replace")
            except asyncio.TimeoutError:
                out = f"{timeout} 秒以内に終わりませんでした"
            except Exception as e:
                out = f"{type(e).__name__}: {e}"
        elif docker_api.is_available():
            code, out = await asyncio.to_thread(
                docker_api.run_compose_via_helper, work_dir, os.path.basename(WORKER_COMPOSE_FILE), args, False, timeout
            )
        log_compose_result(f"docker compose {' '.join(args)}", code, out)
        return code == 0

    async def _create_engine_containers(self, engines: List[str], timeout: int) -> bool:
        """
        無くなったエンジンコンテナを作り直す。すぐ戻すことが目的のため、イメージの取得・ビルドは行わない。
        イメージが無いエンジンは、時間のかかる作り直しとして別に引き継ぐ。
        """
        async with self._stack_lock():
            engines = [e for e in engines if e not in self.engine_states]
            targets = [e for e in engines if not await asyncio.to_thread(is_container_existing, ENGINES[e]["container_name"])]
            no_image = await asyncio.to_thread(missing_engine_images, targets)
            ready = [e for e in targets if e not in no_image]
            ok = await self._compose_up_engines(ready, timeout) if ready else True
        if no_image:
            self._schedule_image_rebuild(no_image)
        return ok and not no_image

    IMAGE_REBUILD_TIMEOUT = 1200
    IMAGE_REBUILD_RETRY_SECONDS = 1800.0
    _image_rebuild_task: Optional[asyncio.Task] = None

    def _image_rebuild_started(self) -> Dict[str, float]:
        """イメージの作り直しを始めた時刻 (成功すると消す)"""
        return self.__dict__.setdefault("_image_rebuild_started_at", {})

    def _is_waiting_image_rebuild(self, engine_name: str) -> bool:
        """イメージの作り直し中、または失敗後の待ち時間中か"""
        return time.time() - self._image_rebuild_started().get(engine_name, 0.0) < self.IMAGE_REBUILD_RETRY_SECONDS

    def _schedule_image_rebuild(self, engines: List[str]) -> None:
        """イメージの作り直しを予約する。失敗しても続けて繰り返さないよう、次の試行まで間隔を空ける"""
        if self._update_lock.locked() or (self._image_rebuild_task and not self._image_rebuild_task.done()):
            return
        targets = [e for e in engines if not self._is_waiting_image_rebuild(e)]
        if not targets:
            return
        for e in targets:
            self._image_rebuild_started()[e] = time.time()
        self._image_rebuild_task = asyncio.create_task(self._rebuild_engine_images(targets))

    async def _rebuild_engine_images(self, engines: List[str]) -> bool:
        """イメージが無いエンジンを、構成の更新と同じ扱い (監視を止め、長い制限時間) で取得・ビルドして起動する"""
        logger.warning(f"🔧 [Image Rebuild] 最新のイメージが無いため、取得・ビルドしてから起動します: {engines}")
        async with self._update_lock, self._stack_lock():
            engines = [e for e in engines if e not in self.engine_states]  # 待つ間に止められたものを除く
            if not engines:
                return True
            built = [e for e in engines if e in ("sharevox", "coeiroink")]
            old_ids = {e: await asyncio.to_thread(get_local_image_id, engine_image_ref(e)) for e in built}
            ok = await self._compose_up_engines(engines, self.IMAGE_REBUILD_TIMEOUT, build=True)
        if ok:
            for e, old_id in old_ids.items():
                new_id = await asyncio.to_thread(get_local_image_id, engine_image_ref(e))
                if old_id and new_id and old_id != new_id:
                    await asyncio.to_thread(remove_superseded_built_image, old_id, new_id, e)
            if self._outdated_engines.intersection(engines):
                self._outdated_engines.difference_update(engines)
                self._save_engine_states()
            for e in engines:
                self._image_rebuild_started().pop(e, None)
        else:
            logger.error(
                f"❌ [Image Rebuild] {engines} のイメージを作り直せませんでした。"
                f"{self.IMAGE_REBUILD_RETRY_SECONDS / 60:.0f} 分後以降に再試行します。"
            )
        return ok

    async def recreate_engine_container(self, engine_name: str) -> bool:
        """破損・クラッシュループしたコンテナを docker rm -f で強制破棄し、Compose からクリーン再生成 (Level-2 Auto-Heal)"""
        if engine_name not in ENGINES:
            return False
        meta = ENGINES[engine_name]
        cname = meta["container_name"]

        logger.critical(f"🧹 [Clean Recreate] '{engine_name}' ({cname}) を強制削除してクリーン再作成を開始します...")
        async with self._stack_lock():
            if docker_api.is_available():
                await asyncio.to_thread(docker_api.remove_container, cname, force=True)
            else:
                await asyncio.to_thread(run_docker_cmd, "rm", "-f", cname)

        if await self._create_engine_containers([engine_name], timeout=120):
            logger.info(f"✅ [Clean Recreate] '{engine_name}' ({cname}) のクリーン再作成に成功しました！")
            self.engine_restart_count[engine_name] = 0
            self.engine_fail_count[engine_name] = 0
            return True
        else:
            logger.error(f"❌ [Clean Recreate] '{engine_name}' ({cname}) のクリーン再作成に失敗しました。")
            return False

    async def get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10.0))
        return self._session

    def start_rsync_daemon(self):
        """内蔵 rsync サーバーを起動し、モデル同期を直接受け入れ (rsync がインストールされている環境のみ)"""
        if not shutil.which("rsync"):
            logger.info("ℹ️ rsync コマンドは未検出のためデーモンはスキップします (HTTP 自動同期を使用)。")
            return

        conf_content = f"""
pid file = /tmp/rsyncd.pid
log file = /tmp/rsyncd.log
use chroot = no
port = {RSYNC_PORT}
address = 0.0.0.0

[models]
path = /coeiroink_models
comment = COEIROINK Models Volume
read only = no
list = yes
hosts allow = *
"""
        try:
            with open("/tmp/rsyncd.conf", "w") as f:
                f.write(conf_content)

            cmd = ["rsync", "--daemon", "--config=/tmp/rsyncd.conf", "--no-detach"]
            self.rsync_proc = subprocess.Popen(cmd)
            logger.info(f"✅ 内蔵 rsync サーバーがポート {RSYNC_PORT} で稼働開始しました。")
        except Exception as e:
            logger.warning(f"⚠️ rsync デーモンの起動に失敗しました: {e}")

    COEIROINK_WARMUP_TIMEOUT = 120.0
    COEIROINK_WARMUP_MAX_FAILURES = 2
    COEIROINK_WARMUP_FAILURE_BACKOFF = 3600.0

    _coeiroink_voice_hint: str = ""  # Master が起動時に伝えた、これから使う声 ("speakerUuid_styleId")

    def remember_coeiroink_voice(self, voice: Any) -> None:
        """起動の要求に添えられた声を、次のウォームアップで読み込む声として覚える"""
        name = str(voice or "").strip().removeprefix("ci_")
        if re.fullmatch(r"[A-Za-z0-9-]{1,64}_\d{1,12}", name):
            self._coeiroink_voice_hint = name

    def _maybe_schedule_coeiroink_warmup(self) -> None:
        """GPU 版 COEIROINK のコンテナが新しく起動していたら、初回推論ウォームアップを 1 回だけ予約する。

        GPU 版は起動後の初回推論で CUDA 初期化が走り 20 秒以上かかるため、Master 側の合成タイムアウト (15 秒) に
        掛かって隔離される。ホスト再起動・クラッシュ後の自動再起動・オンデマンド起動のいずれでも検知できるよう、
        コンテナの StartedAt が変わったことを契機にする。連続失敗時はクラッシュループを招かないよう一定時間止める。
        """
        if not self.specs.get("gpu"):
            return
        task = self._coeiroink_warmup_task
        if task is not None and not task.done():
            return
        if (self._coeiroink_warmup_failures >= self.COEIROINK_WARMUP_MAX_FAILURES
                and time.time() - self._coeiroink_warmup_last_failure < self.COEIROINK_WARMUP_FAILURE_BACKOFF):
            return
        started_at = get_container_started_at(ENGINES["coeiroink"]["container_name"])
        if not started_at or started_at == self._coeiroink_warmed_started_at:
            return
        self._coeiroink_warmup_task = asyncio.create_task(self.warmup_coeiroink_engine(started_at))

    async def warmup_coeiroink_engine(self, started_at: str) -> bool:
        """COEIROINK に短い合成を 1 回投げて GPU 初期化と話者モデルのロードを済ませる"""
        port = ENGINES["coeiroink"]["port"]
        t0 = time.time()
        try:
            session = await self.get_session()
            status, body = await engine_request(
                session, "GET", port, "/v1/speakers", timeout=aiohttp.ClientTimeout(total=20.0),
            )
            if status != 200:
                raise RuntimeError(f"/v1/speakers HTTP {status}")
            voices = [
                (spk["speakerUuid"], style["styleId"], spk.get("speakerName", ""))
                for spk in json.loads(body) or [] if spk.get("speakerUuid")
                for style in spk.get("styles") or [] if style.get("styleId") is not None
            ]
            # エンジンは声を 1 つしか保持しないため、これから使う声が分かっていればそれを読み込む
            hint = self._coeiroink_voice_hint
            target = next((v for v in voices if f"{v[0]}_{v[1]}" == hint), voices[0] if voices else None)
            if not target:
                # 話者が 1 人も居なければ温める対象が無い (このコンテナでは再試行しない)
                self._coeiroink_warmed_started_at = started_at
                return False
            payload = {
                "speakerUuid": target[0], "styleId": target[1], "text": "あ",
                "speedScale": 1.0, "volumeScale": 1.0, "pitchScale": 0.0, "intonationScale": 1.0,
                "prePhonemeLength": 0.1, "postPhonemeLength": 0.1, "outputSamplingRate": 24000,
            }
            status, body = await engine_request(
                session, "POST", port, "/v1/synthesis",
                timeout=aiohttp.ClientTimeout(total=self.COEIROINK_WARMUP_TIMEOUT), json_body=payload,
            )
            if status != 200:
                raise RuntimeError(f"/v1/synthesis HTTP {status}: {body[:200].decode('utf-8', 'replace')}")
            self._coeiroink_warmed_started_at = started_at
            self._coeiroink_warmup_failures = 0
            logger.info(f"🔥 [Warmup] COEIROINK (GPU) の初回推論ウォームアップが完了しました ({time.time() - t0:.1f}s, 話者={target[2]})。")
            return True
        except Exception as e:
            self._coeiroink_warmup_failures += 1
            self._coeiroink_warmup_last_failure = time.time()
            logger.warning(
                f"⚠️ [Warmup] COEIROINK (GPU) のウォームアップに失敗しました "
                f"({self._coeiroink_warmup_failures}/{self.COEIROINK_WARMUP_MAX_FAILURES}回目, {time.time() - t0:.1f}s): {type(e).__name__}: {e}"
            )
            return False

    async def _wait_engine_healthy(self, engine_name: str) -> bool:
        """エンジンがヘルスチェックに応答するまで待つ (ホスト到達可能IPを自動フォールバック)"""
        meta = ENGINES[engine_name]
        limit = meta.get("start_timeout", 60.0)
        session = await self.get_session()
        candidate_hosts = ordered_engine_hosts(meta["port"])
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            for h in candidate_hosts:
                health_url = f"http://{h}:{meta['port']}{meta['health_path']}"
                try:
                    async with session.get(health_url, timeout=aiohttp.ClientTimeout(total=0.8)) as resp:
                        if resp.status in (200, 404):
                            remember_engine_host(meta["port"], h)
                            logger.info(f"✅ '{engine_name}' が正常に起動しました (Health OK via {h})。")
                            self.engine_healthy[engine_name] = True
                            self.engine_fail_count[engine_name] = 0
                            self.engine_restart_count[engine_name] = 0
                            return True
                except Exception:
                    pass
            await asyncio.sleep(0.5)

        logger.warning(f"⚠️ '{engine_name}' のヘルスチェック待機がタイムアウトしました ({limit:.0f}秒)。")
        return False

    async def start_engine(self, engine_name: str) -> bool:
        """指定エンジンのコンテナを起動し、ヘルスチェック通過を待機"""
        if engine_name not in ENGINES:
            return False
        if engine_name in self.engine_states:
            logger.info(f"ℹ️ [Engine State] '{engine_name}' は使わない設定のため起動しません (状態: {self.engine_states[engine_name]})。")
            return False

        meta = ENGINES[engine_name]
        cname = meta["container_name"]
        self.last_used_time[engine_name] = time.time()

        # 停止処理の途中なら終わるまで待つ (止まりかけのコンテナを「起動済み」と答えないため)
        async with self._engine_stop_lock(engine_name):
            pass
        if is_container_running(cname):
            if engine_name == "coeiroink":
                cdata = docker_api.inspect_container(cname)
                mounts_str = str(cdata.get("Mounts", [])) if cdata else ""
                if "storage/ssd" not in mounts_str or "storage/ram" not in mounts_str:
                    logger.warning(f"⚠️ [Engine Start] '{cname}' のマウント不整合 (storage/ssd 欠落) を検出。再作成します...")
                    await self.fix_coeiroink_mount()
            if engine_name in self._starting_engines:
                # 別の要求による起動の途中。準備完了前に「起動済み」と答えると Master が合成を送って失敗する
                await self._wait_engine_healthy(engine_name)
            return True

        self._starting_engines.add(engine_name)
        try:
            logger.info(f"⚡ [Engine Start] '{engine_name}' ({cname}) を起動中...")
            code, out = await asyncio.to_thread(run_docker_cmd, "start", cname)
            if code != 0:
                if "No such container" in str(out) or "not found" in str(out).lower():
                    logger.warning(f"⚠️ コンテナ '{cname}' が未作成/存在しないため、docker compose up で自動生成を試行します...")
                    created = await self._create_engine_containers([engine_name], timeout=120)
                    # 順番を待つ間にほかの処理が作成していれば、起動だけでよい (起動済みなら何も起きない)
                    if created:
                        code, out = await asyncio.to_thread(run_docker_cmd, "start", cname)
                    if not created or code != 0:
                        logger.error(f"❌ コンテナ自動作成・起動失敗 ({cname})")
                        return False
                    logger.info(f"✅ コンテナ '{cname}' を docker compose up で正常に自動作成・起動しました。")
                else:
                    logger.error(f"❌ コンテナ起動失敗 ({cname}): {out}")
                    return False

            await self._wait_engine_healthy(engine_name)
            return True
        finally:
            self._starting_engines.discard(engine_name)

    def _engine_stop_lock(self, engine_name: str) -> asyncio.Lock:
        return self.__dict__.setdefault("_engine_stop_locks", {}).setdefault(engine_name, asyncio.Lock())

    async def stop_engine_async(self, engine_name: str) -> bool:
        """停止の完了 (最大で数秒) を待つ間も、ほかの処理を止めずにエンジンを停止する"""
        async with self._engine_stop_lock(engine_name):
            return await asyncio.to_thread(self.stop_engine, engine_name)

    def stop_engine(self, engine_name: str) -> bool:
        """指定エンジンのコンテナを停止してリソースを解放"""
        if engine_name not in ENGINES:
            return False

        if engine_name in self._starting_engines:
            logger.warning(f"🛡️ [Engine Protect] '{engine_name}' は起動処理中のため停止指示を安全に無視・保護します。")
            return True

        cname = ENGINES[engine_name]["container_name"]
        if not is_container_running(cname):
            return True

        logger.info(f"💤 [Engine Stop] '{engine_name}' ({cname}) を停止してメモリを解放します...")
        code, out = run_docker_cmd("stop", "-t", "5", cname)
        if code == 0:
            self.engine_healthy[engine_name] = True
            self.engine_fail_count[engine_name] = 0
            self.engine_restart_count[engine_name] = 0
        return code == 0

    async def auto_idle_monitor(self):
        """アイドル監視ループ: 15分未使用のエンジンを自動停止 (VC通話中はスリープ抑制) ＆ RAMDisk安全性監視"""
        while True:
            await asyncio.sleep(30)
            now = time.time()

            # ホストメモリの二段階セーフティネット監視 (85% LRU解放 / 90% 緊急全解放 / 70% 復帰)
            if self.ram_manager:
                try:
                    await self.ram_manager.check_memory_safety()
                except Exception as e:
                    logger.debug(f"RAMDisk memory safety check exception: {e}")

            if getattr(self, "any_human_in_vc", False):
                # VCに通話者がいる間は、各エンジンの最終使用時刻を更新して常駐・0ms即答を維持 (課題A-2)
                for eng in ENGINES:
                    self.last_used_time[eng] = now
                self._vc_last_used = now
                continue

            # Master から配信された設定を優先 (「停止しない」/ 待機時間)。未配信なら環境変数 IDLE_TIMEOUT_SECONDS
            policy = self.idle_policy or {}
            if policy and not policy.get("enabled", True):
                continue
            idle_timeout = int(policy.get("timeout_sec") or IDLE_TIMEOUT_SECONDS)

            for eng, meta in ENGINES.items():
                cname = meta["container_name"]
                if is_container_running(cname):
                    last = self.last_used_time.get(eng, 0.0)
                    if last > 0 and (now - last) >= idle_timeout:
                        logger.info(f"⏰ [Auto Sleep] '{eng}' はVC完全無人かつ{idle_timeout // 60}分間未使用のため自動停止します。")
                        await self.stop_engine_async(eng)

            try:
                await self._auto_sleep_voice_clone(idle_timeout)
            except Exception as e:
                logger.warning(f"⚠️ [Auto Sleep] ボイスクローンの自動停止を確認できませんでした: {e}")

    # --- ボイスクローンのエンジンの自動停止と起動 (コンテナは残す。削除は WebUI の「停止」だけが行う) ---

    VC_READY_ASSUME_SECONDS = 600

    def _note_vc_start(self, info: Dict[str, Any]) -> bool:
        """コンテナの起動を記録する。前回の確認から新しく起動していれば True"""
        if info["started_at"] == self._vc_seen_start:
            return False
        self._vc_seen_start = info["started_at"]
        self._vc_seen_at = time.time()
        return True

    async def _voice_clone_health(self) -> Optional[Dict[str, Any]]:
        try:
            status, body = await engine_request(
                await self.get_session(), "GET", VOICE_CLONE_PORT, "/health",
                timeout=aiohttp.ClientTimeout(total=1.5, connect=0.8),
            )
            data = json.loads(body.decode("utf-8", errors="replace")) if status == 200 and body else None
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    async def _is_voice_clone_ready(self, info: Dict[str, Any]) -> bool:
        """モデルの読み込みとウォームアップが終わり、合成を受け付けられるか"""
        if not info["running"]:
            return False
        self._note_vc_start(info)
        if info["started_at"] and info["started_at"] == self._vc_ready_start:
            return True
        health = await self._voice_clone_health()
        # 準備状況を返さないエンジン (Chatterbox) は、応答があれば使える。
        # いつまでも確認できないときは、使えるものとして扱い、合成の成否に任せる
        ready = bool(health and health.get("warmed_up", True)) or time.time() - self._vc_seen_at > self.VC_READY_ASSUME_SECONDS
        if ready:
            self._vc_ready_start = info["started_at"]
        return ready

    async def _voice_clone_heartbeat(self) -> Dict[str, Any]:
        info = await asyncio.to_thread(inspect_voice_clone_container)
        return {
            "running": info["running"],
            "healthy": await self._is_voice_clone_ready(info),
            "sleeping": info["exists"] and not info["running"] and not self._vc_deploy_lock.locked(),
            "port": VOICE_CLONE_PORT,
            "deploy_state": self._vc_deploy_state.get("state", "idle"),
            "compute_mode": self._vc_deploy_state.get("compute_mode", "gpu"),
            "image_tag": self._vc_deploy_state.get("image_ref") or info["image"],
            "image_digest": self._vc_deploy_state.get("image_digest", ""),
        }

    async def _auto_sleep_voice_clone(self, idle_timeout: int) -> None:
        """VC が無人のまま idle_timeout 秒たったら、コンテナを止めてメモリと VRAM を空ける"""
        if self._vc_deploy_lock.locked():
            return
        info = await asyncio.to_thread(inspect_voice_clone_container)
        if not info["running"]:
            return
        if self._note_vc_start(info):
            self._vc_last_used = max(self._vc_last_used, time.time())
        if time.time() - self._vc_last_used < idle_timeout:
            return
        health = await self._voice_clone_health()
        if health and (health.get("active") or health.get("waiting")):
            return  # 試聴などの合成中
        async with self._engine_stop_lock("voice_clone"):
            if time.time() - self._vc_last_used < idle_timeout or self._vc_deploy_lock.locked():
                return  # 確認している間に使われ始めた
            logger.info(f"⏰ [Auto Sleep] ボイスクローンのエンジンは、VC が無人のまま {idle_timeout // 60} 分たったため停止します。")
            code, out = await asyncio.to_thread(run_docker_cmd, "stop", "-t", "10", VOICE_CLONE_CONTAINER_NAME)
            if code != 0:
                logger.warning(f"⚠️ [Auto Sleep] ボイスクローンのエンジンを停止できませんでした: {out}")

    async def wake_voice_clone_engine(self) -> Dict[str, Any]:
        """自動停止したエンジンを起動する。準備完了は待たない (1〜2 分かかるため、Master が確認する)"""
        self._vc_last_used = time.time()
        async with self._engine_stop_lock("voice_clone"):
            info = await asyncio.to_thread(inspect_voice_clone_container)
            if not info["exists"]:
                return {"success": False, "error": "ボイスクローンのエンジンがデプロイされていません。"}
            if info["running"]:
                return {"success": True, "already_running": True}
            logger.info("⚡ [Engine Start] ボイスクローンのエンジンを起動します。")
            code, out = await asyncio.to_thread(run_docker_cmd, "start", VOICE_CLONE_CONTAINER_NAME)
            if code != 0:
                logger.warning(f"⚠️ [Engine Start] ボイスクローンのエンジンを起動できませんでした: {out}")
                return {"success": False, "error": str(out)[:200]}
            return {"success": True}


    async def fix_coeiroink_mount(self) -> Dict[str, Any]:
        """
        COEIROINK のバインドマウント元をホスト絶対パスに修正してコンテナを即座に再起動
        """
        if "coeiroink" in self.engine_states:
            return {"success": False, "error": "COEIROINK は使わない設定になっています"}
        work_dir = resolve_work_dir()
        compose_file = WORKER_COMPOSE_FILE
        if not os.path.exists(compose_file):
            return {"success": False, "error": f"Compose file not found: {compose_file}"}

        host_work = docker_api.get_host_work_dir() or work_dir
        if len(host_work) >= 2 and host_work[0].isalpha() and host_work[1] == ":":
            norm_work = host_work.replace("\\", "/").rstrip("/")
        elif host_work.startswith("/"):
            norm_work = host_work.rstrip("/")
        else:
            norm_work = "."

        hybrid_mount_src = f"{norm_work}/coeiroink_hybrid"
        ssd_mount_src = f"{norm_work}/coeiroink_models"
        ram_mount_src = f"{norm_work}/coeiroink_ram"

        # 1. Compose ファイル内のマウント記述を置換
        try:
            with open(compose_file, "r", encoding="utf-8") as f:
                content = f.read()

            new_content = normalize_coeiroink_compose_volumes(content, hybrid_mount_src, ssd_mount_src, ram_mount_src)
            if new_content != content:
                with open(compose_file, "w", encoding="utf-8", newline="\n") as f:
                    f.write(new_content)
                logger.info(f"📝 Compose ファイルのマウント元を正規化しました: hybrid={hybrid_mount_src}, ssd={ssd_mount_src}, ram={ram_mount_src}")
        except Exception as e:
            return {"success": False, "error": f"Failed to rewrite compose: {e}"}

        # 2. 既存の ttsworker-coeiroink を削除
        logger.info("🧹 ttsworker-coeiroink を再作成のため強制削除中...")
        await asyncio.to_thread(docker_api.remove_container, "ttsworker-coeiroink", force=True)
        if shutil.which("docker"):
            try:
                await asyncio.to_thread(subprocess.run, ["docker", "rm", "-f", "ttsworker-coeiroink"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            except Exception:
                pass

        # 3. worker-coeiroink サービスを up -d
        if not await self._create_engine_containers(["coeiroink"], timeout=120):
            return {"success": False, "error": "COEIROINK のコンテナを作成できませんでした"}

        # 4. ヘルスチェック待機 & speakers 検証
        session = await self.get_session()
        speakers = []
        for _ in range(60):
            try:
                status, body = await engine_request(
                    session, "GET", 50031, "/v1/speakers", timeout=aiohttp.ClientTimeout(total=1.0)
                )
                if status == 200:
                    speakers = json.loads(body)
                    break
            except Exception:
                pass
            await asyncio.sleep(0.5)

        logger.info(f"🎉 COEIROINK マウント修復完了！ 認識話者数: {len(speakers)} 件")
        return {
            "success": True,
            "hybrid_mount_src": hybrid_mount_src,
            "ssd_mount_src": ssd_mount_src,
            "ram_mount_src": ram_mount_src,
            "speaker_count": len(speakers),
            "speakers": [s.get("speakerName") for s in speakers[:5]]
        }

    async def ensure_coeiroink_mount_healthy(self):
        """
        起動時および定期監視で、COEIROINK のマウントパス整合性と話者数健全性を自律担保する。
        - Compose ファイル内の相対マウントパス (./ や /work/) をホスト絶対パスへ事前自動正規化
        - もしコンテナ稼働中かつ認識話者数が0件（ホスト側SSDモデル数は存在する）場合、自律修復 (fix_coeiroink_mount) を発動
        """
        await asyncio.sleep(5)  # 他サービスの初期化完了を待機
        work_dir = resolve_work_dir()
        compose_file = WORKER_COMPOSE_FILE
        if not os.path.exists(compose_file):
            return

        host_work = docker_api.get_host_work_dir() or work_dir
        if not host_work or host_work == "." or host_work == "/work":
            return

        if len(host_work) >= 2 and host_work[0].isalpha() and host_work[1] == ":":
            norm_work = host_work.replace("\\", "/").rstrip("/")
        elif host_work.startswith("/"):
            norm_work = host_work.rstrip("/")
        else:
            return

        hybrid_mount_src = f"{norm_work}/coeiroink_hybrid"
        ssd_mount_src = f"{norm_work}/coeiroink_models"
        ram_mount_src = f"{norm_work}/coeiroink_ram"

        # 1. Compose ファイル内のマウント記述のパス確認＆自動修正
        try:
            with open(compose_file, "r", encoding="utf-8") as f:
                content = f.read()

            new_content = normalize_coeiroink_compose_volumes(content, hybrid_mount_src, ssd_mount_src, ram_mount_src)
            if new_content != content:
                with open(compose_file, "w", encoding="utf-8", newline="\n") as f:
                    f.write(new_content)
                logger.info(f"🛡️ [WorkerRAM] Compose のマウントパスをホスト絶対パスへ自動正規化しました: {hybrid_mount_src}")
        except Exception as e:
            logger.debug(f"ensure_coeiroink_mount_healthy rewrite check failed: {e}")

        # 2. ttsworker-coeiroink が動いている場合、話者数を検査
        if is_container_running("ttsworker-coeiroink"):
            session = await self.get_session()
            try:
                status, body = await engine_request(
                    session, "GET", 50031, "/v1/speakers", timeout=aiohttp.ClientTimeout(total=3.0)
                )
                if status == 200:
                    speakers = json.loads(body)
                    ssd_count = len(getattr(self.ram_manager, "_uuid_to_model_dir", {}))
                    if len(speakers) == 0 and ssd_count > 0:
                        logger.warning(f"⚠️ [WorkerRAM] COEIROINK の認識話者数が0件です (SSD上には{ssd_count}件)。自律修復を発動します...")
                        await self.fix_coeiroink_mount()
                elif status in (500, 502, 503):
                    logger.warning(f"⚠️ [WorkerRAM] COEIROINK が HTTP {status} を返しました (マウント不整合またはエンジン破損の可能性)。自律修復を発動します...")
                    await self.fix_coeiroink_mount()
            except Exception as e:
                logger.debug(f"[WorkerRAM] COEIROINK ヘルスチェック通信エラー: {e}")

    def _ensure_ws_tunnel_started(self) -> None:
        """Master への WebSocket リバーストンネルが未起動であれば開始する (項目⑱)"""
        if self._ws_tunnel_task is not None and not self._ws_tunnel_task.done():
            return
        master_url = get_master_url()
        if master_url.startswith("https://"):
            ws_url = "wss://" + master_url[8:] + "/api/worker/ws"
        else:
            ws_url = "ws://" + master_url.replace("http://", "") + "/api/worker/ws"
        logger.info(f"🔌 [WSTunnel] Master からの要請により WebSocket リバーストンネルを開始: {ws_url}")
        self._ws_tunnel_task = asyncio.create_task(
            ws_client_loop(ws_url, WORKER_TOKEN or "", self.node_id, agent=self)
        )

    def _stop_ws_tunnel(self) -> None:
        """WebSocket リバーストンネルを停止する (直接 HTTP 到達が回復した場合)"""
        task = self._ws_tunnel_task
        if task is None or task.done():
            return
        logger.info("🔌 [WSTunnel] Master から直接 HTTP 到達可能と確認されたため、WebSocket リバーストンネルを停止します。")
        task.cancel()
        self._ws_tunnel_task = None

    def _apply_tunnel_directive(self, res: Dict[str, Any]) -> None:
        """Master 応答の到達性判定に従い WS トンネルを開始/停止する (停止は連続確認でヒステリシス)"""
        if res.get("ws_tunnel_required"):
            self._direct_reachable_streak = 0
            self._ensure_ws_tunnel_started()
            return
        if res.get("is_direct_reachable") is True:
            self._direct_reachable_streak += 1
            if self._direct_reachable_streak >= 3:
                self._stop_ws_tunnel()

    async def upload_missing_models_to_master(self, model_names: List[str]) -> None:
        """Master に不足している COEIROINK モデルを Push アップロードする (項目⑲)"""
        if not model_names or not self.ram_manager:
            return
        if self._models_upload_lock.locked():
            return
        async with self._models_upload_lock:
            models_dir = self.ram_manager.persistent_dir
            now = time.time()
            for name in model_names:
                clean_name = sanitize_filename(name)
                if not clean_name or not is_safe_identifier(clean_name):
                    continue
                # クーリングタイム判定 (失敗・拒否から一定時間は再試行をスキップし子プロセス増殖・帯域浪費を防止)
                cooldown_until = self._model_upload_cooldowns.get(clean_name, 0)
                if now < cooldown_until:
                    logger.debug(f"[ModelSync] モデル {clean_name} はクーリングタイム中のためアップロードをスキップ (残り {int(cooldown_until - now)}秒)")
                    continue
                model_path = models_dir / clean_name
                if not model_path.exists() or not (model_path / "metas.json").exists():
                    continue
                if clean_name in self._uploading_models:
                    continue
                self._uploading_models.add(clean_name)
                try:
                    master_url = get_master_url()
                    # もし現在の Master URL が WAN/Cloudflare 経由の場合、ローカル直接疎通をプローブ
                    if not is_private_or_local_url(master_url):
                        promoted = await probe_and_promote_local_master()
                        if promoted:
                            master_url = get_master_url()

                    is_wan = not is_private_or_local_url(master_url)
                    url = f"{master_url}/api/worker/models/upload/{urllib.parse.quote(clean_name)}"
                    session = await self.get_session()
                    headers = {"X-Worker-Token": WORKER_TOKEN} if WORKER_TOKEN else {}

                    import tempfile
                    with tempfile.NamedTemporaryFile(prefix=MODEL_TAR_PREFIX, suffix=".tar", delete=False) as tf:
                        tmp_tar_path = Path(tf.name)

                    try:
                        # 数 GB のモデルもあるため、tar 作成はイベントループを塞がないよう別スレッドで実行する
                        def _build_tar() -> None:
                            with tarfile.open(tmp_tar_path, "w") as tar:
                                tar.add(str(model_path), arcname=clean_name)

                        await asyncio.to_thread(_build_tar)

                        file_size = tmp_tar_path.stat().st_size
                        # Cloudflare Tunnel / WAN 経由は 1 リクエスト 100MB 上限があるため、50MB 単位の分割アップロードを使う
                        if is_wan:
                            ok = await self._chunked_upload_model(master_url, clean_name, tmp_tar_path, headers)
                            if ok:
                                self._model_upload_cooldowns.pop(clean_name, None)
                            else:
                                self._model_upload_cooldowns[clean_name] = time.time() + 600.0
                            continue

                        logger.info(f"📦 [ModelSync] Master へのモデルPushアップロードを開始: {clean_name} ({file_size / 1024 / 1024:.1f} MB ➔ {master_url})")
                        with open(tmp_tar_path, "rb") as f:
                            async with session.post(
                                url,
                                data=f,
                                headers=headers,
                                timeout=aiohttp.ClientTimeout(total=600.0)
                            ) as resp:
                                if resp.status == 202:
                                    # Master 側で同じモデルを同期中 (他 Worker からの取得など)。成功扱いにすると
                                    # ハートビート毎に数 GB の tar 作成・送信を繰り返すため、一定時間再試行しない
                                    logger.info(f"⏳ [ModelSync] Master 側でモデル {clean_name} を同期中のため、アップロードを見送ります。")
                                    self._model_upload_cooldowns[clean_name] = time.time() + 600.0
                                elif resp.status in (200, 201):
                                    logger.info(f"✅ [ModelSync] Master へのモデルPushアップロード完了: {clean_name} ({file_size / 1024 / 1024:.1f} MB)")
                                    self._model_upload_cooldowns.pop(clean_name, None)
                                else:
                                    txt = await resp.text()
                                    logger.warning(f"⚠️ [ModelSync] Master へのモデルPushアップロード失敗 ({resp.status}): {txt[:200]}")
                                    # 失敗したモデルは 10 分間再試行を抑止 (子プロセス・CPU浪費防止)
                                    self._model_upload_cooldowns[clean_name] = time.time() + 600.0
                    finally:
                        if tmp_tar_path.exists():
                            try:
                                tmp_tar_path.unlink()
                            except Exception:
                                pass
                except Exception as e:
                    logger.error(f"❌ [ModelSync] モデル {clean_name} のアップロード中に例外発生: {e}")
                    self._model_upload_cooldowns[clean_name] = time.time() + 600.0
                finally:
                    self._uploading_models.discard(clean_name)

    MODEL_CHUNK_BYTES = 50 * 1024 * 1024  # Cloudflare Tunnel の 100MB 上限に対する安全な分割単位

    async def _chunked_upload_model(self, master_url: str, model_name: str, tar_path: Path, headers: Dict[str, str]) -> bool:
        """モデル tar を 50MB 単位で分割アップロード (受信済みチャンクはスキップして再開、チャンク・全体を SHA-256 で検証)"""
        session = await self.get_session()
        total = tar_path.stat().st_size
        digest = await asyncio.to_thread(WorkerAgent._calculate_file_sha256, str(tar_path))
        base = f"{master_url}/api/worker/models/chunked"
        try:
            async with session.post(f"{base}/{urllib.parse.quote(model_name)}/init", headers=headers,
                                    json={"total_size": total, "sha256": digest, "chunk_size": self.MODEL_CHUNK_BYTES},
                                    timeout=aiohttp.ClientTimeout(total=30.0)) as resp:
                data = await resp.json(content_type=None)
                if data.get("status") == "already_exists":
                    logger.info(f"ℹ️ [ModelSync] Master は既に {model_name} を保有しています")
                    return True
                if resp.status != 200 or not data.get("upload_id"):
                    logger.warning(f"⚠️ [ModelSync] 分割アップロード開始失敗 ({resp.status}): {model_name} {str(data)[:200]}")
                    return False
            upload_id = data["upload_id"]
            chunk_size = int(data.get("chunk_size") or self.MODEL_CHUNK_BYTES)
            received = set(data.get("received") or [])
            chunks = (total + chunk_size - 1) // chunk_size
            logger.info(f"📦 [ModelSync] 分割アップロード: {model_name} ({total / 1024 / 1024:.1f} MB, {chunks} チャンク, 受信済み {len(received)})")
            with open(tar_path, "rb") as f:
                for idx in range(chunks):
                    if idx in received:
                        continue
                    f.seek(idx * chunk_size)
                    buf = f.read(chunk_size)
                    chunk_headers = dict(headers)
                    chunk_headers["X-Chunk-SHA256"] = hashlib.sha256(buf).hexdigest()
                    for attempt in range(3):
                        try:
                            async with session.put(f"{base}/{upload_id}/chunk/{idx}", data=buf, headers=chunk_headers,
                                                   timeout=aiohttp.ClientTimeout(total=300.0)) as r:
                                if r.status == 200:
                                    break
                                logger.warning(f"⚠️ [ModelSync] チャンク {idx} 送信失敗 HTTP {r.status} (試行 {attempt + 1}/3)")
                        except Exception as e:
                            logger.warning(f"⚠️ [ModelSync] チャンク {idx} 送信エラー: {e} (試行 {attempt + 1}/3)")
                        await asyncio.sleep(2 * (attempt + 1))
                    else:
                        return False
            async with session.post(f"{base}/{upload_id}/complete", headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=900.0)) as resp:
                if resp.status == 200:
                    logger.info(f"✅ [ModelSync] 分割アップロード完了: {model_name} ({total / 1024 / 1024:.1f} MB)")
                    return True
                logger.warning(f"⚠️ [ModelSync] 分割アップロード完了処理失敗 ({resp.status}): {(await resp.text())[:200]}")
                return False
        except Exception as e:
            logger.error(f"❌ [ModelSync] 分割アップロード例外 ({model_name}): {e}")
            return False

    async def _sync_one_model_via_manifest(self, folder_name: str, models_dir: str) -> bool:
        """
        Master のマニフェスト (ファイル別 SHA-256) に従い、ファイル単位・Range 分割 (50MB) でモデルを取得して
        ステージング展開 → 全ファイル検証 → アトミック昇格。WAN 越しでも途中失敗はファイル単位でやり直せる。
        """
        headers = {"X-Worker-Token": WORKER_TOKEN} if WORKER_TOKEN else {}
        session = await self.get_session()
        try:
            async with session.get(f"{get_master_url()}/api/worker/models/manifest/{urllib.parse.quote(folder_name)}",
                                   headers=headers, timeout=aiohttp.ClientTimeout(total=30.0)) as resp:
                if resp.status != 200:
                    logger.warning(f"⚠️ [ModelSync] マニフェスト取得失敗 ({resp.status}): {folder_name}")
                    return False
                manifest = await resp.json()
        except Exception as e:
            logger.warning(f"⚠️ [ModelSync] マニフェスト取得エラー ({folder_name}): {e}")
            return False
        files = manifest.get("files") or []
        if not files:
            return False
        staging_dir = os.path.join(models_dir, f".staging_{folder_name}_{int(time.time() * 1000)}")
        os.makedirs(staging_dir, exist_ok=True)
        try:
            for f_info in files:
                if not await self._download_single_model_file(folder_name, f_info, staging_dir):
                    return False
            is_valid, bad = await asyncio.to_thread(WorkerAgent._verify_model_manifest, staging_dir, manifest)
            if not is_valid:
                logger.error(f"❌ [ModelSync] {folder_name} の検証に失敗しました ({len(bad)} 件不一致)")
                return False
            return await asyncio.to_thread(WorkerAgent._atomic_promote_dir, staging_dir, os.path.join(models_dir, folder_name))
        finally:
            if os.path.exists(staging_dir):
                await asyncio.to_thread(shutil.rmtree, staging_dir, ignore_errors=True)

    async def pull_missing_models_from_master(self, model_names: List[str]) -> None:
        """Master から不足している COEIROINK モデルをダウンロードして自律同期する (項目⑲)"""
        if not model_names or not self.ram_manager:
            return
        if self._models_sync_lock.locked():
            return
        async with self._models_sync_lock:
            models_dir = self.ram_manager.persistent_dir
            pulled_count = 0
            now = time.time()
            for name in model_names:
                clean_name = sanitize_filename(name)
                if not clean_name or not is_safe_identifier(clean_name):
                    continue
                cooldown_until = self._model_pull_cooldowns.get(clean_name, 0)
                if now < cooldown_until:
                    logger.debug(f"[ModelSync] モデル {clean_name} はクーリングタイム中のためPullスキップ (残り {int(cooldown_until - now)}秒)")
                    continue
                target_dir = models_dir / clean_name
                if (target_dir / "metas.json").exists():
                    continue

                # ディスク空き容量チェック (最低 500MB)
                try:
                    free_bytes = shutil.disk_usage(str(models_dir)).free
                    if free_bytes < 500 * 1024 * 1024:
                        logger.warning(f"⚠️ [ModelSync] ディスク空き容量不足のためモデル {clean_name} の同期をスキップ")
                        break
                except Exception:
                    pass

                try:
                    logger.info(f"📥 [ModelSync] Master からモデルPullダウンロードを開始 (マニフェスト・ファイル単位): {clean_name}")
                    if await self._sync_one_model_via_manifest(clean_name, str(models_dir)):
                        self._model_pull_cooldowns.pop(clean_name, None)
                        logger.info(f"🎉 [ModelSync] モデル {clean_name} を正常にMasterから同期・配置しました")
                        pulled_count += 1
                        if self.ram_manager:
                            self.ram_manager.setup_hybrid_structure()
                    else:
                        self._model_pull_cooldowns[clean_name] = time.time() + 600.0
                except Exception as e:
                    logger.error(f"❌ [ModelSync] モデル {clean_name} のPull同期中に例外発生: {e}")
                    self._model_pull_cooldowns[clean_name] = time.time() + 600.0

            if pulled_count > 0:
                logger.info(f"📊 [ModelSync] {pulled_count}件の新規COEIROINKモデルをMasterから同期・配置しました。")
                cname = ENGINES.get("coeiroink", {}).get("container_name", "ttsworker-coeiroink")
                is_running = is_container_running(cname) if "is_container_running" in globals() else (docker_api.is_running(cname) if docker_api.is_available() else False)
                if is_running:
                    logger.info("🔄 [ModelSync] 新規モデル反映のため、COEIROINK エンジンを再起動してモデルをリロードします...")
                    try:
                        await self.stop_engine_async("coeiroink")
                        await asyncio.sleep(2)
                        await self.start_engine("coeiroink")
                        logger.info("✅ [ModelSync] COEIROINK エンジン再起動完了 (新モデルリロード済)")
                    except Exception as r_err:
                        logger.warning(f"⚠️ [ModelSync] COEIROINK 再起動エラー: {r_err}")

    async def register_to_master(self, deferred_model_sync: bool = False) -> Union[bool, Dict[str, Any]]:
        """Master サーバーに自分自身を自動登録（ハードウェアスペック・保有モデルも送信）"""
        session = await self.get_session()
        master_url = get_master_url()
        url = f"{master_url}/api/worker/register"

        mac = self.specs["recommended_max_concurrent"]
        pri = self.specs["recommended_priority"]
        installed_models = self.ram_manager.get_installed_model_names() if self.ram_manager else []
        installed_models_map = self.ram_manager.get_installed_models_map() if self.ram_manager else {}

        payload = {
            "node_id": self.node_id,
            "node_name": f"Worker ({socket.gethostname()})",
            "ip": self.local_ip,
            "agent_port": AGENT_PORT,
            "rsync_port": RSYNC_PORT,
            "specs": self.specs,
            "installed_models": installed_models,
            "installed_models_map": installed_models_map,
            **python_runtime_info(),
            "engines": {
                k: {
                    "port": v["port"],
                    "priority": pri,
                    "max_concurrent": mac,
                    "running": is_container_running(v["container_name"])
                }
                for k, v in ENGINES.items()
            }
        }
        headers = {"X-Worker-Token": WORKER_TOKEN} if WORKER_TOKEN else {}
        try:
            async with session.post(url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=8.0)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    self.registered_to_master = True
                    self.idle_policy = data.get("idle_policy")
                    self.apply_engine_states(data)
                    logger.info(f"🎉 Master への自動登録成功！ (url={master_url}, concurrent={mac}, priority={pri})")
                    self._apply_tunnel_directive(data)
                    master_lan_url = data.get("master_lan_url")
                    if master_lan_url:
                        asyncio.create_task(probe_and_promote_local_master([master_lan_url]))

                    if deferred_model_sync:
                        return data

                    # Master から更新指示が出ている場合は、Model Sync を保留して最優先で自己アップデートを実行
                    if data.get("update_available"):
                        self._master_coordinates_updates = True
                        logger.info("🚀 [AutoUpdate] 起動時登録レスポンスでバージョンアップが指示されたため、モデル同期を保留して先に自己アップデートを実行します。")
                        self._maybe_start_coordinated_update(data)
                        return True
                    models_to_upload = data.get("models_to_upload")
                    if models_to_upload:
                        asyncio.create_task(self.upload_missing_models_to_master(models_to_upload))
                    models_to_pull = data.get("models_to_pull")
                    if models_to_pull:
                        asyncio.create_task(self.pull_missing_models_from_master(models_to_pull))
                    return True
                else:
                    self.registered_to_master = False
                    err = await resp.text()
                    logger.warning(f"⚠️ Master 登録エラー ({resp.status}): {err}")
        except Exception as e:
            logger.debug(f"Master ({master_url}) 未接続 (次回再試行): {e}")
        return False

    async def startup_sequence(self) -> None:
        """
        Worker Agent 起動時シーケンス (厳密な順序制御):
        ステップ 1: [同一サブネットテスト] ローカル / 同一LAN 内の Master への疎通プローブ & 昇格
        ステップ 2: [アップデートチェック] Master とのバージョン照合 & 新版があれば最優先で自己更新・再起動
        ステップ 3: [ローカルモデル同期] 最新版保証の元で COEIROINK モデルの同期 (Push/Pull) を開始
        """
        logger.info("🎬 [Startup] Worker Agent 起動時シーケンスを開始します...")
        if docker_api.is_available():
            try:
                await asyncio.to_thread(docker_api.cleanup_stale_compose_helpers)
            except Exception as e:
                logger.debug(f"Startup compose helper cleanup skipped: {e}")

        # --- ステップ 1: 同一サブネットテスト ---
        logger.info("📡 [Startup 1/3] 同一サブネットテスト: ローカル/LAN Master への直接通信を検証中...")
        candidates = ["http://127.0.0.1:8088", "http://localhost:8088"]
        my_ip = get_local_ip()
        if my_ip and "." in my_ip:
            subnet_prefix = my_ip.rsplit(".", 1)[0]
            for last_octet in ["245", "244", "1", "2"]:
                cand = f"http://{subnet_prefix}.{last_octet}:8088"
                if cand not in candidates:
                    candidates.append(cand)
        for u in MASTER_CANDIDATE_URLS:
            if is_private_or_local_url(u) and u not in candidates:
                candidates.append(u)

        promoted = await probe_and_promote_local_master(candidates)
        if promoted:
            logger.info(f"✅ [Startup 1/3] 同一サブネット/ローカル Master ({get_master_url()}) を最優先に採用しました。")
        else:
            logger.info(f"ℹ️ [Startup 1/3] 同一サブネット/ローカル Master は未検出のため、指定 URL ({get_master_url()}) で接続します。")

        # --- ステップ 2: Master 登録 & アップデートチェック ---
        logger.info(f"🔍 [Startup 2/3] アップデートチェック: Master ({get_master_url()}) へ登録しバージョンを確認中...")
        reg_result = await self.register_to_master(deferred_model_sync=True)
        if isinstance(reg_result, dict):
            if reg_result.get("update_available"):
                logger.info("🚀 [Startup 2/3] Master から新バージョンの配信を検知しました。モデル同期を保留し、最優先で自己アップデートを実行します！")
                self._master_coordinates_updates = True
                # エンジンの作り直しは構成の更新 (full) の役目。Agent だけの更新では触らない
                await self.self_update(update_agent=True, update_engines=False, full=bool(reg_result.get("require_full", False)))
                return
            logger.info("✅ [Startup 2/3] バージョンは最新です (v%s)。", AGENT_VERSION)

            # --- ステップ 3: ローカルモデル同期 ---
            logger.info("📦 [Startup 3/3] ローカルモデル同期: COEIROINK モデル同期を開始します...")
            models_to_upload = reg_result.get("models_to_upload")
            if models_to_upload:
                asyncio.create_task(self.upload_missing_models_to_master(models_to_upload))
            models_to_pull = reg_result.get("models_to_pull")
            if models_to_pull:
                asyncio.create_task(self.pull_missing_models_from_master(models_to_pull))
            logger.info("🎉 [Startup] 起動時シーケンスがすべて正常に完了しました！")
        else:
            logger.warning("⚠️ [Startup] Master への初期登録に失敗したため、後続の定期ハートビートで再試行します。")

    async def heartbeat_loop(self):
        """Master への定期ハートビート送信ループ (通常25秒間隔 / 切断時5秒高速リトライ ＆ Multi-Master自律切替)"""
        # 初回登録を試みる (未登録の場合のみ)
        if not self.registered_to_master:
            registered = await self.register_to_master()
        else:
            registered = True
        retry_count = 0
        interval = 25 if registered else 5
        last_primary_check_time = time.time()

        while True:
            await asyncio.sleep(interval)
            session = await self.get_session()

            # 第2候補に接続中なら、60秒ごとに第1候補(Primary)への復帰を試みる
            if not is_using_primary_master() and time.time() - last_primary_check_time > 60.0:
                last_primary_check_time = time.time()
                primary_url = MASTER_CANDIDATE_URLS[0]
                try:
                    async with session.get(f"{primary_url}/health", timeout=aiohttp.ClientTimeout(total=3.0)) as chk_resp:
                        if chk_resp.status == 200:
                            try_switch_to_primary_master()
                            await self.register_to_master()
                except Exception:
                    pass

            master_url = get_master_url()
            url = f"{master_url}/api/worker/heartbeat"

            # リソース情報を非同期取得 (2秒タイムアウト保護でイベントループの遅延・ブロッキングを完全遮断)
            try:
                resource_info = await asyncio.wait_for(
                    asyncio.to_thread(get_resource_usage),
                    timeout=2.0
                )
                self._last_resource_usage = resource_info
                self._last_resource_time = time.time()
            except Exception as res_err:
                logger.debug(f"Resource collection timeout/error, using cached info: {res_err}")
                resource_info = self._last_resource_usage or {}

            payload = {
                "node_id": self.node_id,
                "ip": self.local_ip,
                "agent_port": AGENT_PORT,
                "agent_version": AGENT_VERSION,
                "specs": self.specs,
                "resources": resource_info,
                "ram_models": self.ram_manager.get_active_model_identifiers() if self.ram_manager else [],
                "installed_models": self.ram_manager.get_installed_model_names() if self.ram_manager else [],
                "installed_models_map": self.ram_manager.get_installed_models_map() if self.ram_manager else {},
                "manifest_version": read_local_manifest_version(),
                **python_runtime_info(),
                "updating": self._update_lock.locked(),
                "engines": {
                    eng: {
                        "running": is_container_running(meta["container_name"]),
                        "port": meta["port"],
                        "healthy": self.engine_healthy.get(eng, True),
                    }
                    for eng, meta in ENGINES.items()
                },
                "voice_clone": await self._voice_clone_heartbeat(),
                "hayamimi": {
                    "running": is_container_running(HAYAMIMI_CONTAINER_NAME),
                    "port": HAYAMIMI_PORT,
                    "deploy_state": self._hm_deploy_state.get("state", "idle"),
                },
            }
            try:
                headers = {"X-Worker-Token": WORKER_TOKEN} if WORKER_TOKEN else {}
                async with session.post(url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=5.0)) as resp:
                    if resp.status == 404:
                        # 未登録の場合は再登録を試行
                        ok = await self.register_to_master()
                        interval = 25 if ok else 5
                    elif resp.status == 200:
                        self.registered_to_master = True
                        interval = 25
                        if retry_count > 0:
                            logger.info(f"✨ Master ({master_url}) への再接続・復帰に成功しました (通常25秒間隔へ復帰)。")
                        retry_count = 0
                        try:
                            hb_res = await resp.json()
                            self.any_human_in_vc = hb_res.get("any_human_in_vc", False)
                            self.idle_policy = hb_res.get("idle_policy")
                            self.apply_engine_states(hb_res)
                            self._apply_tunnel_directive(hb_res)
                            master_lan_url = hb_res.get("master_lan_url")
                            if master_lan_url:
                                asyncio.create_task(probe_and_promote_local_master([master_lan_url]))
                            models_to_upload = hb_res.get("models_to_upload")
                            if models_to_upload:
                                asyncio.create_task(self.upload_missing_models_to_master(models_to_upload))
                            models_to_pull = hb_res.get("models_to_pull")
                            if models_to_pull:
                                asyncio.create_task(self.pull_missing_models_from_master(models_to_pull))
                            # Master 調停型の自動更新 (ハートビート相乗り)
                            if "update_available" in hb_res:
                                self._master_coordinates_updates = True
                                if hb_res.get("update_available"):
                                    self._maybe_start_coordinated_update(hb_res)
                        except Exception:
                            pass
                    else:
                        interval = 5
            except Exception:
                retry_count += 1
                interval = 5
                # 2回連続失敗(約10秒)で次のMaster候補へ自律切替
                if len(MASTER_CANDIDATE_URLS) > 1 and retry_count >= 2 and retry_count % 2 == 0:
                    switch_to_next_master()
                    await self.register_to_master()
                if retry_count % 12 == 0:
                    logger.warning(f"⚠️ Master ({get_master_url()}) に {retry_count * 5}秒間接続できていません (5秒間隔で高速再試行中)。")

    def _maybe_start_coordinated_update(self, hb_res: Dict[str, Any]) -> None:
        """
        Master から更新許可 (update_available=True) を受けた場合に更新を開始する。
        Master は同時に1台だけ許可を出し、許可と同時に当ノードをドレイン(割り当て停止)する。
        """
        if self._update_lock.locked():
            return
        now = time.time()
        last = getattr(self, "_last_auto_update_at", 0.0)
        if now - last < AUTO_UPDATE_COOLDOWN_SECONDS:
            return
        target_agent = str(hb_res.get("target_agent_version") or "")
        target_manifest = str(hb_res.get("target_manifest_version") or "")
        need_runtime = python_upgrade_pending()
        need_agent = (bool(target_agent) and version_is_newer(target_agent, AGENT_VERSION)) or need_runtime
        need_full = bool(target_manifest) and target_manifest != read_local_manifest_version()
        if not (need_agent or need_full):
            return
        self._last_auto_update_at = now
        logger.info(
            f"🆕 [AutoUpdate] Master から更新許可を受信 (Agent: {AGENT_VERSION} → {target_agent or '-'}, "
            f"Manifest: {read_local_manifest_version() or '-'} → {target_manifest or '-'}"
            f"{f', Python: {sys.version.split()[0]} → {AGENT_PYTHON_IMAGE}' if need_runtime else ''})。"
            f"{AUTO_UPDATE_DRAIN_GRACE_SECONDS}秒後に更新を開始します。"
        )

        async def _run():
            # Master 側ドレイン後、実行中の推論が捌けるのを待つ
            await asyncio.sleep(AUTO_UPDATE_DRAIN_GRACE_SECONDS)
            if not self._update_lock.locked():
                await self.self_update(update_agent=need_agent, update_engines=False, full=need_full)

        asyncio.create_task(_run())

    async def engine_watchdog_loop(self):
        """
        常駐Watchdog監視ループ (20秒周期):
        - 稼働中エンジンのAPIエンドポイントを直接アクティブプローブして健全性を確認
        - 3回連続無応答（約60秒間ハング・無応答状態）を検知した場合は docker restart で自動自己修復 (Auto-Heal)
        """
        logger.info("🐕 [Watchdog] Worker Engine Watchdog loop started.")
        helper_gc_ticks = 0
        while True:
            try:
                await asyncio.sleep(20)
                if self._update_lock.locked():
                    # 自己更新・構成再適用中はエンジンコンテナを意図的に削除・再ビルドしているため、
                    # 「コンテナ消失」と誤認して --build 無しで旧イメージから復元したり、
                    # 再ビルド中の compose ヘルパーを掃除したりしないよう監視を止める
                    logger.debug("[Watchdog] アップデート実行中のためエンジン監視をスキップします。")
                    continue
                helper_gc_ticks += 1
                if helper_gc_ticks >= 15:
                    helper_gc_ticks = 0
                    if docker_api.is_available():
                        await asyncio.to_thread(docker_api.cleanup_stale_compose_helpers)
                now = time.time()
                session = await self.get_session()
                for eng, meta in ENGINES.items():
                    candidate_hosts = ordered_engine_hosts(meta["port"])
                    cname = meta["container_name"]
                    if eng in self.engine_states:
                        await self._take_down_engine(eng)
                        continue
                    status = get_container_status(cname)

                    # 1) コンテナ未実在の検知 (スタック消失の恒久防止)
                    if status == "not_found":
                        if eng in self._starting_engines or self._is_waiting_image_rebuild(eng):
                            continue
                        logger.critical(
                            f"🚨 [Watchdog] '{eng}' ({cname}) のコンテナが存在しません（未作成または消失）。"
                            f"docker compose up による自動復元をトリガーします！"
                        )
                        asyncio.create_task(self.start_engine(eng))
                        continue

                    # 2) クラッシュループ (Status=Restarting) の早期検知 & Level-2 クリーン再作成
                    if status == "restarting":
                        cnt = self.engine_fail_count.get(eng, 0) + 1
                        self.engine_fail_count[eng] = cnt
                        logger.warning(f"⚠️ [Watchdog] '{eng}' ({cname}) はクラッシュループ (Status=Restarting) 中です ({cnt}/3回)。")
                        if cnt >= 2:
                            logger.critical(
                                f"🚨 [Watchdog Level-2 Auto-Heal] '{eng}' ({cname}) のクラッシュループ（内部状態破損）を検知しました。"
                                f"コンテナをクリーン再作成します！"
                            )
                            self.engine_fail_count[eng] = 0
                            asyncio.create_task(self.recreate_engine_container(eng))
                        continue

                    # 3) 停止中スリープのコンテナ (ハングではなく正常停止のため健全状態として扱う)
                    if status != "running":
                        if not self.engine_healthy.get(eng, True) or self.engine_fail_count.get(eng, 0) > 0:
                            self.engine_healthy[eng] = True
                            self.engine_fail_count[eng] = 0
                        continue

                    if eng in self._starting_engines:
                        continue

                    # 起動直後（または start_engine から 60秒以内）は初期化猶予 (Startup Grace Period) として失敗判定を猶予
                    last_started = self.last_used_time.get(eng, 0.0)
                    in_startup_grace = (now - last_started) < 60.0

                    # 4) 稼働中コンテナのアクティブプローブ (ヘルスチェック)
                    probe_ok = False
                    for h in candidate_hosts:
                        health_url = f"http://{h}:{meta['port']}{meta['health_path']}"
                        try:
                            async with session.get(health_url, timeout=aiohttp.ClientTimeout(total=1.5)) as resp:
                                if resp.status in (200, 404):
                                    probe_ok = True
                                    remember_engine_host(meta["port"], h)
                                    break
                        except Exception:
                            pass

                    if probe_ok:
                        if not self.engine_healthy.get(eng, True) or self.engine_fail_count.get(eng, 0) > 0:
                            logger.info(f"✨ [Watchdog] '{eng}' が正常応答に復帰しました (Health OK)。")
                        self.engine_healthy[eng] = True
                        self.engine_fail_count[eng] = 0
                        self.engine_restart_count[eng] = 0
                        if eng == "coeiroink":
                            self._maybe_schedule_coeiroink_warmup()
                    else:
                        if in_startup_grace:
                            logger.debug(f"⏳ [Watchdog] '{eng}' ({cname}) は起動初期化中です (Startup Grace Period)。")
                            continue
                        cnt = self.engine_fail_count.get(eng, 0) + 1
                        self.engine_fail_count[eng] = cnt
                        logger.warning(
                            f"⚠️ [Watchdog] '{eng}' ({cname}) からのヘルスチェック応答がありません "
                            f"(失敗 {cnt}/3 回)。"
                        )
                        if cnt >= 3:
                            self.engine_healthy[eng] = False
                            rst_cnt = self.engine_restart_count.get(eng, 0) + 1
                            self.engine_restart_count[eng] = rst_cnt
                            self.engine_fail_count[eng] = 0

                            if rst_cnt >= 2:
                                # 再起動しても復帰しなかった場合 -> Level-2 クリーン再作成！
                                logger.critical(
                                    f"🚨 [Watchdog Level-2 Auto-Heal] '{eng}' ({cname}) は再起動後も無応答が継続しています (再起動回数={rst_cnt})。"
                                    f"内部破損と判断し、コンテナをクリーン再作成します！"
                                )
                                asyncio.create_task(self.recreate_engine_container(eng))
                            else:
                                # 1回目の無応答 -> Level-1 通常再起動 (docker restart)
                                logger.critical(
                                    f"🚨 [Watchdog Auto-Heal] '{eng}' ({cname}) が3回連続無応答（ハング状態）を検知しました。"
                                    f"コンテナを自律再起動 (docker restart) します！"
                                )
                                # 再起動中に起動要求が来たら準備完了まで待たせ、停止要求からは保護する
                                self._starting_engines.add(eng)
                                try:
                                    code, out = await asyncio.to_thread(run_docker_cmd, "restart", "-t", "5", cname)
                                finally:
                                    self._starting_engines.discard(eng)
                                if code == 0:
                                    logger.info(f"✅ [Watchdog Auto-Heal] '{eng}' の再起動コマンドが完了しました。")
                                else:
                                    logger.error(f"❌ [Watchdog Auto-Heal] '{eng}' の再起動に失敗しました: {out}")
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"Error in engine watchdog loop: {e}")

    @staticmethod
    def _calculate_file_sha256(filepath: str, chunk_size: int = 256 * 1024) -> str:
        """ローカルファイルの SHA-256 ハッシュを計算"""
        hasher = hashlib.sha256()
        with open(filepath, "rb") as f:
            while chunk := f.read(chunk_size):
                hasher.update(chunk)
        return hasher.hexdigest()

    @staticmethod
    def _verify_model_manifest(target_dir: str, manifest: dict) -> Tuple[bool, List[dict]]:
        """
        ローカルモデルディレクトリの全ファイルがマニフェストと合致するか厳密検証。
        - 存在確認
        - サイズ照合
        - SHA-256 チェックサム照合
        返り値: (is_valid: bool, corrupted_or_missing: List[dict])
        """
        missing_or_corrupt = []
        files = manifest.get("files", [])
        if not files:
            return False, []

        for f_info in files:
            rel_path = f_info.get("path", "")
            expected_size = f_info.get("size", 0)
            expected_sha256 = f_info.get("sha256", "")
            local_path = os.path.join(target_dir, rel_path.replace("/", os.sep))

            if not os.path.isfile(local_path):
                missing_or_corrupt.append(f_info)
                continue

            try:
                if os.path.getsize(local_path) != expected_size:
                    missing_or_corrupt.append(f_info)
                    continue

                actual_sha = WorkerAgent._calculate_file_sha256(local_path)
                if actual_sha != expected_sha256:
                    missing_or_corrupt.append(f_info)
                    continue
            except Exception:
                missing_or_corrupt.append(f_info)

        return (len(missing_or_corrupt) == 0, missing_or_corrupt)

    @staticmethod
    def _atomic_promote_dir(staging_dir: str, target_dir: str) -> bool:
        """
        ステージングディレクトリ（.staging_*）を本番ディレクトリへ安全にアトミック昇格。
        Windows環境のロック競合を防ぐため、既存があれば一時バックアップへ退避してから昇格。
        """
        old_dir = f"{target_dir}.old_{int(time.time()*1000)}"
        try:
            if os.path.exists(target_dir):
                os.rename(target_dir, old_dir)
            os.rename(staging_dir, target_dir)
            if os.path.exists(old_dir):
                shutil.rmtree(old_dir, ignore_errors=True)
            return True
        except Exception as e:
            logger.error(f"❌ アトミック昇格失敗 ({staging_dir} -> {target_dir}): {e}")
            if not os.path.exists(target_dir) and os.path.exists(old_dir):
                try:
                    os.rename(old_dir, target_dir)
                except Exception:
                    pass
            return False

    async def _parallel_range_download(
        self,
        url: str,
        staging_file: str,
        total_size: int,
        headers: dict,
        connections: int = 4
    ) -> bool:
        """aiohttp を用いて Range リクエストを並列実行し、大容量ファイルを高速分割ダウンロード"""
        try:
            session = await self.get_session()
            # 1 リクエスト 50MB 以下に分割 (Cloudflare Tunnel 越しの長時間接続断に備える)。VC 使用中は同時 1 本に抑える
            if getattr(self, "any_human_in_vc", False):
                connections = 1
            sem = asyncio.Semaphore(max(1, connections))
            part_len = min(self.MODEL_CHUNK_BYTES, max(1, (total_size + connections - 1) // connections))
            tasks = []

            # 事前に空ファイルを期待サイズで確保
            with open(staging_file, "wb") as f:
                f.truncate(total_size)

            async def _download_part(part_idx: int, start_byte: int, end_byte: int):
                async with sem:
                    await _download_part_inner(part_idx, start_byte, end_byte)

            async def _download_part_inner(part_idx: int, start_byte: int, end_byte: int):
                part_headers = dict(headers)
                part_headers["Range"] = f"bytes={start_byte}-{end_byte}"
                async with session.get(
                    url,
                    headers=part_headers,
                    timeout=aiohttp.ClientTimeout(total=None, sock_connect=20.0, sock_read=60.0)
                ) as resp:
                    if resp.status not in (200, 206):
                        raise RuntimeError(f"Part {part_idx} download failed HTTP {resp.status}")
                    with open(staging_file, "r+b") as f:
                        f.seek(start_byte)
                        async for chunk in resp.content.iter_chunked(256 * 1024):
                            f.write(chunk)

            for i, s in enumerate(range(0, total_size, part_len)):
                tasks.append(_download_part(i, s, min(total_size, s + part_len) - 1))

            await asyncio.gather(*tasks)
            return True
        except Exception as err:
            logger.debug(f"並列Rangeダウンロード例外 ({err}) -> 通常DLへフォールバック")
            return False

    async def _download_single_model_file(self, folder_name: str, file_info: dict, target_dir: str) -> bool:
        """単一ファイルを差分取得し、SHA-256を検証して安全に配置 (aria2c / 並列Range分割DL対応)"""
        rel_path = file_info.get("path", "")
        expected_sha256 = file_info.get("sha256", "")
        expected_size = file_info.get("size", 0)

        local_path = os.path.join(target_dir, rel_path.replace("/", os.sep))
        staging_file = f"{local_path}.dl_tmp"
        os.makedirs(os.path.dirname(local_path), exist_ok=True)

        url = f"{get_master_url()}/api/worker/models/file/{folder_name}/{rel_path}"
        headers = {"X-Worker-Token": WORKER_TOKEN} if WORKER_TOKEN else {}
        session = await self.get_session()

        try:
            download_success = False

            # 1. 大容量ファイル (5MB以上) かつ aria2c が利用可能な場合、多重ダウンロードを実行
            #    WAN (Cloudflare Tunnel) 越しは 1 リクエスト 50MB 以下に分割する下の Range 取得を使う
            if expected_size >= 5 * 1024 * 1024 and shutil.which("aria2c") and is_private_or_local_url(get_master_url()):
                try:
                    aria2_cmd = [
                        "aria2c",
                        "-s", "4",
                        "-x", "4",
                        "-k", "1M",
                        "--allow-overwrite=true",
                        "--auto-file-renaming=false",
                        "--summary-interval=0",
                        "-d", os.path.dirname(staging_file),
                        "-o", os.path.basename(staging_file),
                    ]
                    if WORKER_TOKEN:
                        aria2_cmd.append(f"--header=X-Worker-Token: {WORKER_TOKEN}")
                    aria2_cmd.append(url)
                    proc = await asyncio.create_subprocess_exec(
                        *aria2_cmd,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.PIPE
                    )
                    _, stderr = await proc.communicate()
                    if proc.returncode == 0 and os.path.exists(staging_file) and os.path.getsize(staging_file) == expected_size:
                        download_success = True
                    else:
                        logger.debug(f"aria2c ダウンロード未完了 (rc={proc.returncode}): {stderr.decode(errors='replace')[:200]}")
                except Exception as aria_err:
                    logger.debug(f"aria2c 実行例外: {aria_err}")

            # 2. aria2c 未導入または失敗時で、10MB以上の場合は Python 並列 Range 分割ダウンロード
            if not download_success and expected_size >= 10 * 1024 * 1024:
                download_success = await self._parallel_range_download(
                    url, staging_file, expected_size, headers, connections=4
                )

            # 3. 通常の aiohttp ストリーミング (フォールバック または 小容量ファイル)
            if not download_success:
                async with session.get(
                    url,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=None, sock_connect=20.0, sock_read=60.0)
                ) as resp:
                    if resp.status != 200:
                        logger.warning(f"⚠️ ファイル取得失敗 ({rel_path}): HTTP {resp.status}")
                        return False
                    with open(staging_file, "wb") as f:
                        async for chunk in resp.content.iter_chunked(256 * 1024):
                            f.write(chunk)

            # サイズとハッシュの検証
            if os.path.getsize(staging_file) != expected_size:
                logger.warning(f"⚠️ ファイルサイズ不一致 ({rel_path}): got {os.path.getsize(staging_file)}, expected {expected_size}")
                if os.path.exists(staging_file):
                    os.remove(staging_file)
                return False

            actual_sha = WorkerAgent._calculate_file_sha256(staging_file)
            if actual_sha != expected_sha256:
                logger.warning(f"⚠️ ファイルSHA-256不一致 ({rel_path})")
                if os.path.exists(staging_file):
                    os.remove(staging_file)
                return False

            if os.path.exists(local_path):
                os.remove(local_path)
            os.rename(staging_file, local_path)
            return True
        except Exception as e:
            logger.warning(f"⚠️ ファイル同期エラー ({rel_path}): {e}")
            if os.path.exists(staging_file):
                try:
                    os.remove(staging_file)
                except Exception:
                    pass
            return False

    async def sync_coeiroink_models(self, work_dir: str):
        """
        Master から COEIROINK モデルを同期（Rsync並みの修復力・アトミック・差分同期）
        1. Master から全モデル一覧 (tree_sha256 含む) を取得
        2. 既存モデルはマニフェスト照合（SHA-256検証）
           - 完全一致なら 0秒スキップ
           - 破損・不足が一部のみなら差分ファイルのみピンポイント取得
        3. 新規または大幅破損モデルは .staging_* に安全ストリーミング展開 ➔ SHA-256検証 ➔ アトミック昇格
        4. 破損残骸は本番ディレクトリに1バイトも残さない
        """
        if "coeiroink" in self.engine_states:
            logger.info("ℹ️ [Engine State] COEIROINK は使わない設定のため、モデルを同期しません。")
            return
        models_dir = resolve_agent_data_dir(work_dir, "coeiroink_models")
        os.makedirs(models_dir, exist_ok=True)

        # 過去の中断されたステージング一時ディレクトリ（.staging_*）を自動クリーンアップ
        try:
            for item in os.listdir(models_dir):
                if item.startswith(".staging_") or ".old_" in item:
                    p = os.path.join(models_dir, item)
                    await asyncio.to_thread(shutil.rmtree, p, ignore_errors=True)
                    logger.debug(f"🧹 過去のステージング残骸をクリーンアップ: {item}")
        except Exception:
            pass

        session = await self.get_session()
        list_url = f"{get_master_url()}/api/worker/models/list"
        auth_headers = {"X-Worker-Token": WORKER_TOKEN} if WORKER_TOKEN else {}
        try:
            async with session.get(list_url, headers=auth_headers, timeout=aiohttp.ClientTimeout(total=20.0)) as resp:
                if resp.status != 200:
                    logger.warning(f"⚠️ モデル一覧取得失敗: HTTP {resp.status}")
                    return
                data = await resp.json()
                models = data.get("models", [])
        except Exception as e:
            logger.warning(f"⚠️ モデル一覧取得エラー: {e}")
            return

        total_models = len(models)
        synced_count = 0
        diff_repaired_count = 0
        full_download_count = 0

        for idx, m in enumerate(models, 1):
            folder_name = m.get("folder_name") or m.get("model_name")
            spk_name = m.get("speaker_name", folder_name)
            size_mb = m.get("size_mb", 0)

            if not folder_name:
                continue

            target_dir = os.path.join(models_dir, folder_name)

            # Master から当該モデルの詳細マニフェスト（ファイル単位のSHA256ハッシュ）を取得
            manifest = None
            try:
                mf_url = f"{get_master_url()}/api/worker/models/manifest/{folder_name}"
                async with session.get(mf_url, headers=auth_headers, timeout=aiohttp.ClientTimeout(total=20.0)) as mf_resp:
                    if mf_resp.status == 200:
                        manifest = await mf_resp.json()
            except Exception as e:
                logger.debug(f"マニフェスト取得失敗 ({folder_name}): {e}")

            # Case A: 既存モデルの検証 & 差分修復
            if os.path.exists(target_dir) and manifest:
                await asyncio.sleep(0.01)  # イベントループに制御を戻す
                is_valid, corrupt_files = await asyncio.to_thread(WorkerAgent._verify_model_manifest, target_dir, manifest)
                if is_valid:
                    logger.info(f"✨ [{idx}/{total_models}] モデル '{spk_name}' ({folder_name}, {size_mb}MB) は完全同期済み（SHA-256検証済）です (スキップ)")
                    synced_count += 1
                    continue

                # 差分修復判定: 不足・破損ファイルが全ファイルの40%以下なら差分同期を実行
                total_files = manifest.get("total_files", len(corrupt_files))
                if 0 < len(corrupt_files) <= max(10, int(total_files * 0.4)):
                    logger.info(f"🔄 [{idx}/{total_models}] モデル '{folder_name}' に差分・破損 {len(corrupt_files)}件を検知。差分修復を実行します...")
                    repair_success = True
                    for cf in corrupt_files:
                        ok = await self._download_single_model_file(folder_name, cf, target_dir)
                        if not ok:
                            repair_success = False
                            break

                    if repair_success:
                        # 修復後の再検証
                        await asyncio.sleep(0.01)
                        is_now_valid, _ = await asyncio.to_thread(WorkerAgent._verify_model_manifest, target_dir, manifest)
                        if is_now_valid:
                            logger.info(f"✅ [{idx}/{total_models}] モデル '{spk_name}' ({folder_name}) の差分修復が完了しました！")
                            diff_repaired_count += 1
                            continue

                logger.warning(f"⚠️ [{idx}/{total_models}] モデル '{folder_name}' の差分修復不可/大幅破損のためクリーン再取得します。")

            # Case B: 新規取得または大幅破損時の「アトミック・ステージング展開」
            staging_dir = os.path.join(models_dir, f".staging_{folder_name}_{int(time.time()*1000)}")
            os.makedirs(staging_dir, exist_ok=True)

            logger.info(f"📥 [{idx}/{total_models}] モデル '{spk_name}' ({folder_name}, {size_mb}MB) をステージング領域へダウンロード・展開中...")
            dl_url = f"{get_master_url()}/api/worker/models/download/{folder_name}"
            stream_timeout = aiohttp.ClientTimeout(total=None, sock_connect=30.0, sock_read=120.0)

            try:
                async with session.get(dl_url, headers=auth_headers, timeout=stream_timeout) as dl_resp:
                    if dl_resp.status != 200:
                        logger.warning(f"⚠️ モデル {folder_name} ダウンロード失敗: HTTP {dl_resp.status}")
                        await asyncio.to_thread(shutil.rmtree, staging_dir, ignore_errors=True)
                        continue

                    tar_proc = await asyncio.create_subprocess_exec(
                        "tar", "-xf", "-", "-C", staging_dir,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    try:
                        async for chunk in dl_resp.content.iter_chunked(256 * 1024):
                            tar_proc.stdin.write(chunk)
                            await tar_proc.stdin.drain()
                        tar_proc.stdin.close()
                        _, stderr = await tar_proc.communicate()
                        if tar_proc.returncode != 0:
                            err_msg = stderr.decode(errors="replace").strip()
                            logger.error(f"❌ モデル {folder_name} tar展開失敗 (rc={tar_proc.returncode}): {err_msg}")
                            await asyncio.to_thread(shutil.rmtree, staging_dir, ignore_errors=True)
                            continue
                    except Exception as pipe_err:
                        tar_proc.kill()
                        await asyncio.to_thread(shutil.rmtree, staging_dir, ignore_errors=True)
                        raise pipe_err

                # tar 展開後の配置チェック (staging_dir/{folder_name} または staging_dir 直下)
                extracted_dir = os.path.join(staging_dir, folder_name) if os.path.isdir(os.path.join(staging_dir, folder_name)) else staging_dir

                # マニフェスト照合（SHA-256完全性チェック）
                is_valid = True
                if manifest:
                    await asyncio.sleep(0.01)
                    is_valid, corrupt_files = await asyncio.to_thread(WorkerAgent._verify_model_manifest, extracted_dir, manifest)
                    if not is_valid:
                        logger.error(f"❌ モデル '{folder_name}' の展開後ハッシュ検証に失敗しました ({len(corrupt_files)}件不一致)。安全のため破棄します。")
                        await asyncio.to_thread(shutil.rmtree, staging_dir, ignore_errors=True)
                        continue

                # アトミック昇格 (ステージングから本番へ安全にリネーム)
                if await asyncio.to_thread(WorkerAgent._atomic_promote_dir, extracted_dir, target_dir):
                    logger.info(f"✅ モデル '{spk_name}' ({folder_name}) のアトミック展開・検証が完了しました。")
                    full_download_count += 1
                else:
                    logger.error(f"❌ モデル '{folder_name}' のアトミック昇格に失敗しました。")

                if os.path.exists(staging_dir):
                    await asyncio.to_thread(shutil.rmtree, staging_dir, ignore_errors=True)

            except Exception as e:
                logger.error(f"❌ モデル {folder_name} 同期エラー: {e}")
                if os.path.exists(staging_dir):
                    await asyncio.to_thread(shutil.rmtree, staging_dir, ignore_errors=True)

        logger.info(
            f"📊 [ModelsSync] COEIROINK モデル同期完了: 全{total_models}件中 "
            f"{synced_count}件検証スキップ, {diff_repaired_count}件差分修復, {full_download_count}件新規アトミック展開"
        )
        if (diff_repaired_count > 0 or full_download_count > 0) and docker_api.is_running("ttsworker-coeiroink"):
            logger.info("🔄 [ModelsSync] モデル更新に伴い、COEIROINK エンジンを再起動してモデルをリロードします...")
            try:
                await self.stop_engine_async("coeiroink")
                await asyncio.sleep(2)
                await self.start_engine("coeiroink")
                logger.info("✅ [ModelsSync] COEIROINK エンジン再起動完了 (モデルリロード済)")
            except Exception as r_err:
                logger.warning(f"⚠️ [ModelsSync] 再起動スキップ/エラー: {r_err}")


    async def get_voice_clone_status(self, include_logs: bool = False) -> Dict[str, Any]:
        """独立コンテナ `ttsworker-voice-clone` の稼働状態・ヘルス・直近ログを取得 (シークレット非出力)。"""
        running = await asyncio.to_thread(is_container_running, VOICE_CLONE_CONTAINER_NAME)
        sleeping = (
            not running
            and not self._vc_deploy_lock.locked()
            and await asyncio.to_thread(is_container_existing, VOICE_CLONE_CONTAINER_NAME)
        )
        health: Dict[str, Any] = {"available": False, "status": "stopped" if not running else "starting"}
        if running:
            try:
                sess = await self.get_session()
                status, body = await engine_request(
                    sess,
                    "GET",
                    VOICE_CLONE_PORT,
                    "/health",
                    timeout=aiohttp.ClientTimeout(total=1.5, connect=0.8),
                )
                if status == 200:
                    data = json.loads(body.decode("utf-8", errors="replace")) if body else {}
                    if isinstance(data, dict):
                        health = {"available": True, **data}
                    else:
                        health = {"available": True, "status": "ok"}
                else:
                    health = {"available": False, "status": f"http_{status}"}
            except Exception as e:
                health = {"available": False, "status": "unreachable", "error": str(e)[:120]}

        tail_logs: List[str] = []
        dep_state = str(self._vc_deploy_state.get("state") or "")
        want_logs = include_logs or dep_state in ("downloading", "building", "starting", "starting_slow", "error")
        if want_logs and (running or dep_state in ("error", "starting_slow")):
            try:
                if docker_api.is_available():
                    raw_logs = await asyncio.to_thread(
                        docker_api.get_container_logs, VOICE_CLONE_CONTAINER_NAME, 30
                    )
                    if isinstance(raw_logs, str):
                        tail_logs = [ln for ln in raw_logs.splitlines() if ln.strip()][-30:]
                elif shutil.which("docker"):
                    proc = await asyncio.to_thread(
                        subprocess.run,
                        ["docker", "logs", "--tail", "30", VOICE_CLONE_CONTAINER_NAME],
                        capture_output=True,
                        text=True,
                        timeout=5.0,
                    )
                    combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
                    tail_logs = [ln for ln in combined.splitlines() if ln.strip()][-30:]
            except Exception:
                pass

        vram_mb = int(self.specs.get("gpu_vram_mb") or 0)
        vram_gb = round(vram_mb / 1024.0, 1) if vram_mb > 0 else float(self.specs.get("vram_gb") or 0)

        return {
            "node_id": self.node_id,
            "agent_version": AGENT_VERSION,
            "running": running,
            "sleeping": sleeping,
            "port": VOICE_CLONE_PORT,
            "container_name": VOICE_CLONE_CONTAINER_NAME,
            "health": health,
            "deploy": dict(self._vc_deploy_state),
            "container_logs": tail_logs,
            "specs": {
                "has_gpu": bool(self.specs.get("gpu", False)),
                "gpu_name": self.specs.get("gpu_name", ""),
                "vram_gb": vram_gb,
            },
        }

    def _vc_log(self, msg: str, state: Optional[str] = None) -> None:
        if state:
            self._vc_deploy_state["state"] = state
        self._vc_deploy_state["message"] = msg
        logs = self._vc_deploy_state.setdefault("logs", [])
        logs.append(f"[{time.strftime('%H:%M:%S')}] {msg}")
        if len(logs) > 80:
            del logs[:-80]

    async def deploy_voice_clone_engine(
        self,
        engine_secret: Optional[str] = None,
        vram_fraction: float = 0.33,
        deploy_mode: str = "pull",
        compute_mode: str = "gpu",
        image_ref: Optional[str] = None,
        cpu_limit: float = 4.0,
        cpu_threads: int = 4,
    ) -> Dict[str, Any]:
        """Master から推論エンジン定義を取得し、Docker Hub pull (既定) または明示ローカルビルドで起動・ヘルス確認する。"""
        safe_deploy_mode = "build" if str(deploy_mode or "pull").strip().lower() == "build" else "pull"
        safe_compute_mode = "cpu" if str(compute_mode or "gpu").strip().lower() == "cpu" else "gpu"
        safe_image_ref = str(image_ref or "madpiero/ttsbot-voice-clone:cu124-v1.0.6").replace("\r", "").replace("\n", "").strip()
        if not re.match(r"^[A-Za-z0-9._/\-:@]+$", safe_image_ref):
            safe_image_ref = "madpiero/ttsbot-voice-clone:cu124-v1.0.6"
        safe_cpu_limit = str(max(0.5, min(16.0, float(cpu_limit or 4.0))))
        safe_cpu_threads = str(max(1, min(16, int(cpu_threads or 4))))

        async with self._vc_deploy_lock:
            self._vc_deploy_state = {
                "state": "downloading",
                "message": "Master からボイスクローンエンジン定義を取得中...",
                "error": "",
                "started_at": time.time(),
                "finished_at": 0.0,
                "deploy_mode": safe_deploy_mode,
                "compute_mode": safe_compute_mode,
                "image_ref": safe_image_ref,
                "image_digest": "",
                "logs": [],
            }
            self._vc_log(
                f"Master からエンジンバンドルを取得しています... (mode={safe_deploy_mode}, compute={safe_compute_mode})",
                state="downloading",
            )
            try:
                bundle_url = f"{get_master_url()}/api/worker/voice_clone/bundle"
                sess = await self.get_session()
                async with sess.get(
                    bundle_url,
                    headers=worker_token_headers(),
                    timeout=aiohttp.ClientTimeout(total=30.0),
                ) as resp:
                    if resp.status != 200:
                        txt = (await resp.text())[:200]
                        raise RuntimeError(f"バンドル取得失敗 (HTTP {resp.status}): {txt}")
                    bundle = await resp.json()

                files = bundle.get("files") or {}
                for req_name in VOICE_CLONE_ALLOWED_BUNDLE_FILES:
                    if req_name not in files or not isinstance(files[req_name], dict) or "content" not in files[req_name]:
                        raise RuntimeError(f"バンドルに必須ファイル {req_name} が含まれていません")

                if not image_ref and bundle.get("image"):
                    cand_img = str(bundle.get("image") or "").strip()
                    if re.match(r"^[A-Za-z0-9._/\-:@]+$", cand_img):
                        safe_image_ref = cand_img
                        self._vc_deploy_state["image_ref"] = safe_image_ref

                work_dir = resolve_work_dir()
                target_dir = Path(work_dir) / "voice_clone_engine"
                target_dir.mkdir(parents=True, exist_ok=True)
                for fname in VOICE_CLONE_ALLOWED_BUNDLE_FILES:
                    entry = files[fname]
                    content = str(entry["content"])
                    dest = (target_dir / fname).resolve()
                    if not str(dest).startswith(str(target_dir.resolve()) + os.sep):
                        raise RuntimeError(f"不正なファイルパス: {fname}")
                    tmp = dest.with_suffix(dest.suffix + ".tmp")
                    tmp.write_text(content, encoding="utf-8")
                    tmp.replace(dest)

                extra_files = bundle.get("extra_files") or {}
                for efname in VOICE_CLONE_EXTRA_BUNDLE_FILES:
                    eentry = extra_files.get(efname)
                    if not isinstance(eentry, dict) or "content" not in eentry:
                        continue
                    dest = (target_dir / efname).resolve()
                    if not str(dest).startswith(str(target_dir.resolve()) + os.sep):
                        continue
                    tmp = dest.with_suffix(dest.suffix + ".tmp")
                    tmp.write_text(str(eentry["content"]), encoding="utf-8")
                    tmp.replace(dest)

                # #1 + B-2: WORKER_TOKEN へのフォールバックを禁止し、専用シークレット必須化
                secret_val = str(engine_secret or "").replace("\r", "").replace("\n", "").strip()
                if not secret_val:
                    raise RuntimeError("推論エンジン専用シークレット (engine_secret) が未指定です")
                vram_frac = str(max(0.1, min(0.9, float(vram_fraction or 0.33))))
                req_cuda_val = "0" if safe_compute_mode == "cpu" else "1"
                idle_offload_val = "0" if safe_compute_mode == "cpu" else "900"
                env_lines = [
                    f"VOICE_CLONE_VRAM_FRACTION={vram_frac}",
                    f"VOICE_CLONE_IMAGE={safe_image_ref}",
                    f"VOICE_CLONE_REQUIRE_CUDA={req_cuda_val}",
                    f"VOICE_CLONE_CPU_LIMIT={safe_cpu_limit}",
                    f"VOICE_CLONE_CPU_THREADS={safe_cpu_threads}",
                    f"VOICE_CLONE_IDLE_OFFLOAD_SEC={idle_offload_val}",
                ]
                env_path = target_dir / ".env"
                env_tmp = target_dir / ".env.tmp"
                fd = os.open(str(env_tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as ef:
                    ef.write("\n".join(env_lines) + "\n")
                env_tmp.replace(env_path)

                compose_rel = "voice_clone_engine/docker-compose.yml"
                compose_files = [str(target_dir / "docker-compose.yml")]
                if safe_compute_mode == "cpu" and (target_dir / "docker-compose.cpu.yml").is_file():
                    compose_rel = "voice_clone_engine/docker-compose.cpu.yml"
                    compose_files = [str(target_dir / "docker-compose.cpu.yml")]
                elif safe_deploy_mode == "build" and (target_dir / "docker-compose.build.yml").is_file():
                    compose_files.append(str(target_dir / "docker-compose.build.yml"))

                action_label = "イメージビルド" if safe_deploy_mode == "build" else "Docker Hub イメージ取得 (pull)"
                self._vc_log(
                    f"バンドル展開完了。{action_label}を実行中 (既存コンテナは完了まで稼働継続)...",
                    state="building",
                )
                has_docker_cli = bool(shutil.which("docker"))

                def _append_sanitized_logs(raw_out: str, limit: int = 25) -> None:
                    _ctrl_re = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
                    cleaned_lines: List[str] = []
                    for raw_ln in str(raw_out or "").splitlines():
                        if len(raw_ln) >= 8 and ord(raw_ln[0]) in (0, 1, 2):
                            raw_ln = raw_ln[8:]
                        sanitized = _ctrl_re.sub("", raw_ln).strip()
                        if sanitized:
                            if secret_val:
                                sanitized = sanitized.replace(secret_val, "***")
                            cleaned_lines.append(sanitized[:240])
                    for ln in cleaned_lines[-limit:]:
                        self._vc_log(ln)

                async def _run_cli_step(cmd_args: List[str], step_timeout: float, label: str) -> None:
                    proc = await asyncio.create_subprocess_exec(
                        *cmd_args,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        cwd=str(target_dir),
                        env=env,
                    )
                    assert proc.stdout is not None
                    async def _drain() -> None:
                        while True:
                            line = await proc.stdout.readline()
                            if not line:
                                break
                            decoded = line.decode("utf-8", errors="replace").strip()
                            if decoded:
                                if secret_val:
                                    decoded = decoded.replace(secret_val, "***")
                                self._vc_log(decoded[:240])
                    try:
                        await asyncio.wait_for(_drain(), timeout=step_timeout)
                        rc = await asyncio.wait_for(proc.wait(), timeout=30.0)
                    except asyncio.TimeoutError:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        raise RuntimeError(f"{label} がタイムアウト ({int(step_timeout)}s) しました")
                    if rc != 0:
                        raise RuntimeError(f"{label} が終了コード {rc} で失敗しました")

                # pull/build 成功後のみコンテナ入替 (up -d --no-build --force-recreate)
                if has_docker_cli:
                    env = os.environ.copy()
                    env["VOICE_CLONE_ENGINE_SECRET"] = secret_val
                    env["VOICE_CLONE_VRAM_FRACTION"] = vram_frac
                    env["VOICE_CLONE_IMAGE"] = safe_image_ref
                    env["VOICE_CLONE_REQUIRE_CUDA"] = req_cuda_val
                    env["VOICE_CLONE_CPU_LIMIT"] = safe_cpu_limit
                    env["VOICE_CLONE_CPU_THREADS"] = safe_cpu_threads
                    env["VOICE_CLONE_IDLE_OFFLOAD_SEC"] = idle_offload_val
                    f_args: List[str] = []
                    for cf in compose_files:
                        f_args.extend(["-f", cf])
                    step_cmd = "build" if safe_deploy_mode == "build" else "pull"
                    await _run_cli_step(
                        ["docker", "compose", "-p", "ttsbot-voice-clone", *f_args, step_cmd],
                        1800.0 if step_cmd == "build" else 900.0,
                        f"docker compose {step_cmd}",
                    )
                    self._vc_log(f"{action_label}完了。コンテナを切り替えて起動中...", state="starting")
                    await _run_cli_step(
                        ["docker", "compose", "-p", "ttsbot-voice-clone", *f_args, "up", "-d", "--no-build", "--force-recreate"],
                        180.0,
                        "docker compose up -d",
                    )
                elif docker_api.is_available():
                    step_cmd = "build" if safe_deploy_mode == "build" else "pull"
                    helper_args = [step_cmd]
                    if safe_deploy_mode == "build" and safe_compute_mode == "gpu" and (target_dir / "docker-compose.build.yml").is_file():
                        helper_args = ["-f", "voice_clone_engine/docker-compose.build.yml", "build"]
                    self._vc_log(f"docker CLI 未搭載コンテナのため docker:cli ヘルパー経由で 2 段階 {step_cmd}＆起動します...", state="building")
                    b_code, b_out = await asyncio.to_thread(
                        docker_api.run_compose_via_helper,
                        work_dir,
                        compose_rel,
                        helper_args,
                        False,
                        1800 if step_cmd == "build" else 900,
                        {"VOICE_CLONE_ENGINE_SECRET": secret_val},
                    )
                    _append_sanitized_logs(b_out)
                    if b_code != 0:
                        raise RuntimeError(f"ヘルパー経由 docker compose {step_cmd} が終了コード {b_code} で失敗しました")
                    self._vc_log(f"{action_label}完了。ヘルパー経由でコンテナを切り替えて起動中...", state="starting")
                    u_code, u_out = await asyncio.to_thread(
                        docker_api.run_compose_via_helper,
                        work_dir,
                        compose_rel,
                        ["up", "-d", "--no-build", "--force-recreate"],
                        False,
                        180,
                        {"VOICE_CLONE_ENGINE_SECRET": secret_val},
                    )
                    _append_sanitized_logs(u_out)
                    if u_code != 0:
                        raise RuntimeError(f"ヘルパー経由 docker compose up -d が終了コード {u_code} で失敗しました")
                else:
                    raise RuntimeError("docker CLI も /var/run/docker.sock も利用できない環境です")

                # 使用イメージ digest を可能なら記録 (失敗しても起動には影響させない)
                if "@sha256:" in safe_image_ref:
                    self._vc_deploy_state["image_digest"] = safe_image_ref.split("@", 1)[1]
                elif has_docker_cli:
                    try:
                        iproc = await asyncio.to_thread(
                            subprocess.run,
                            ["docker", "image", "inspect", "--format", "{{index .RepoDigests 0}}", safe_image_ref],
                            capture_output=True,
                            text=True,
                            timeout=10.0,
                        )
                        rd = (iproc.stdout or "").strip()
                        if iproc.returncode == 0 and "@sha256:" in rd:
                            self._vc_deploy_state["image_digest"] = rd.split("@", 1)[1]
                    except Exception:
                        pass

                self._vc_log("コンテナ起動完了。/health 応答を待機中 (最大180秒)...", state="starting")
                deadline = time.time() + 180.0
                healthy = False
                while time.time() < deadline:
                    try:
                        h_status, _h_body = await engine_request(
                            sess,
                            "GET",
                            VOICE_CLONE_PORT,
                            "/health",
                            timeout=aiohttp.ClientTimeout(total=3.0),
                        )
                        if h_status == 200:
                            healthy = True
                            break
                    except Exception:
                        pass
                    await asyncio.sleep(3.0)

                if healthy:
                    self._vc_log("推論エンジンの起動・ヘルスチェック完了", state="running")
                    self._vc_deploy_state["finished_at"] = time.time()
                    return {
                        "success": True,
                        "state": "running",
                        "port": VOICE_CLONE_PORT,
                        "deploy_mode": safe_deploy_mode,
                        "compute_mode": safe_compute_mode,
                        "image_ref": safe_image_ref,
                        "image_digest": self._vc_deploy_state.get("image_digest", ""),
                    }
                else:
                    self._vc_log("ヘルスチェックが180秒以内に応答しませんでした (モデル初回DL継続中の可能性)", state="starting_slow")
                    self._vc_deploy_state["finished_at"] = time.time()
                    return {
                        "success": False,
                        "state": "starting_slow",
                        "port": VOICE_CLONE_PORT,
                        "deploy_mode": safe_deploy_mode,
                        "compute_mode": safe_compute_mode,
                    }
            except Exception as e:
                err_msg = str(e)[:400]
                self._vc_deploy_state["error"] = err_msg
                self._vc_deploy_state["finished_at"] = time.time()
                self._vc_log(f"エラー: {err_msg}", state="error")
                logger.error(f"[VoiceCloneDeploy] Failed: {err_msg}")
                return {"success": False, "state": "error", "error": err_msg}

    def _hm_log(self, msg: str, state: Optional[str] = None) -> None:
        if state:
            self._hm_deploy_state["state"] = state
        self._hm_deploy_state["message"] = msg
        logs = self._hm_deploy_state.setdefault("logs", [])
        logs.append(f"[{time.strftime('%H:%M:%S')}] {msg}")
        if len(logs) > 80:
            del logs[:-80]

    async def get_hayamimi_status(self, include_logs: bool = False) -> Dict[str, Any]:
        """独立コンテナ `ttsworker-hayamimi` の稼働状態・HTTP疎通・直近ログを取得。"""
        running = await asyncio.to_thread(is_container_running, HAYAMIMI_CONTAINER_NAME)
        port = int(self._hm_deploy_state.get("port") or HAYAMIMI_PORT)
        health: Dict[str, Any] = {"ready": False, "status": "stopped" if not running else "starting"}
        if running:
            sess = await self.get_session()
            for host in ordered_engine_hosts(port):
                try:
                    async with sess.get(
                        f"http://{host}:{port}/login",
                        timeout=aiohttp.ClientTimeout(total=2.0, connect=0.8),
                        allow_redirects=False,
                    ) as resp:
                        remember_engine_host(port, host)
                        if resp.status < 500:
                            health = {"ready": True, "http_status": resp.status, "status": "ok"}
                        else:
                            health = {"ready": False, "http_status": resp.status, "status": f"http_{resp.status}"}
                        break
                except Exception:
                    continue

        tail_logs: List[str] = []
        dep_state = str(self._hm_deploy_state.get("state") or "")
        want_logs = include_logs or dep_state in ("pulling", "starting", "starting_slow", "error")
        if want_logs and (running or dep_state in ("error", "starting_slow")):
            try:
                if docker_api.is_available():
                    raw_logs = await asyncio.to_thread(
                        docker_api.get_container_logs, HAYAMIMI_CONTAINER_NAME, 30
                    )
                    if isinstance(raw_logs, str):
                        tail_logs = [ln for ln in raw_logs.splitlines() if ln.strip()][-30:]
                elif shutil.which("docker"):
                    proc = await asyncio.to_thread(
                        subprocess.run,
                        ["docker", "logs", "--tail", "30", HAYAMIMI_CONTAINER_NAME],
                        capture_output=True,
                        text=True,
                        timeout=5.0,
                    )
                    combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
                    tail_logs = [ln for ln in combined.splitlines() if ln.strip()][-30:]
            except Exception:
                pass

        return {
            "node_id": self.node_id,
            "agent_version": AGENT_VERSION,
            "running": running,
            "port": port,
            "container_name": HAYAMIMI_CONTAINER_NAME,
            "health": health,
            "deploy": dict(self._hm_deploy_state),
            "container_logs": tail_logs,
        }

    async def deploy_hayamimi_engine(
        self,
        image_ref: Optional[str] = None,
        port: int = HAYAMIMI_PORT,
    ) -> Dict[str, Any]:
        """Master から Hayamimi Compose を取得し、`ttsbot-hayamimi` 独立プロジェクトで起動する。"""
        safe_image = str(image_ref or HAYAMIMI_DEFAULT_IMAGE).replace("\r", "").replace("\n", "").strip()
        if not safe_image or ".." in safe_image or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._/\-:@]{0,199}$", safe_image):
            safe_image = HAYAMIMI_DEFAULT_IMAGE
        safe_port = max(1024, min(65535, int(port or HAYAMIMI_PORT)))

        async with self._hm_deploy_lock:
            self._hm_deploy_state = {
                "state": "pulling",
                "message": "Master から Hayamimi 構成を取得しています...",
                "error": "",
                "image_ref": safe_image,
                "port": safe_port,
                "started_at": time.time(),
                "finished_at": 0.0,
                "logs": [],
            }
            try:
                bundle_url = f"{get_master_url()}/api/worker/hayamimi/bundle"
                headers = {"X-Worker-Token": WORKER_TOKEN} if WORKER_TOKEN else {}
                sess = await self.get_session()
                async with sess.get(bundle_url, headers=headers, timeout=aiohttp.ClientTimeout(total=20.0)) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"バンドル取得失敗 (HTTP {resp.status})")
                    bundle = await resp.json()
                files = bundle.get("files") or {}
                compose_text = files.get("docker-compose.yml")
                if not isinstance(compose_text, str) or not compose_text.strip():
                    raise RuntimeError("バンドルに docker-compose.yml が含まれていません")

                work_dir = resolve_work_dir()
                target_dir = Path(work_dir) / "hayamimi_engine"
                target_dir.mkdir(parents=True, exist_ok=True)
                compose_path = target_dir / "docker-compose.yml"
                compose_path.write_text(compose_text, encoding="utf-8", newline="\n")

                env_path = target_dir / ".env"
                hm_secret = os.urandom(32).hex()
                env_content = (
                    f"HAYAMIMI_IMAGE={safe_image}\n"
                    f"HAYAMIMI_PORT={safe_port}\n"
                )
                env_tmp = target_dir / ".env.tmp"
                fd = os.open(str(env_tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as ef:
                    ef.write(env_content)
                env_tmp.replace(env_path)

                def _append_hm_sanitized_logs(raw_out: str, limit: int = 10) -> None:
                    _ctrl_re = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
                    cleaned_lines: List[str] = []
                    for raw_ln in str(raw_out or "").splitlines():
                        if len(raw_ln) >= 8 and ord(raw_ln[0]) in (0, 1, 2):
                            raw_ln = raw_ln[8:]
                        sanitized = _ctrl_re.sub("", raw_ln).strip()
                        if sanitized:
                            if hm_secret:
                                sanitized = sanitized.replace(hm_secret, "***")
                            cleaned_lines.append(sanitized[:200])
                    for ln in cleaned_lines[-limit:]:
                        self._hm_log(ln)

                compose_rel = "hayamimi_engine/docker-compose.yml"
                self._hm_log(f"Docker Hub イメージ取得 (pull) を実行中: {safe_image}", state="pulling")
                if shutil.which("docker"):
                    hm_env = os.environ.copy()
                    hm_env["HAYAMIMI_SESSION_SECRET"] = hm_secret
                    p_proc = await asyncio.to_thread(
                        subprocess.run,
                        ["docker", "compose", "-p", "ttsbot-hayamimi", "-f", str(compose_path), "pull"],
                        capture_output=True,
                        text=True,
                        env=hm_env,
                        timeout=900.0,
                    )
                    if p_proc.returncode != 0:
                        tail = ((p_proc.stderr or "") + "\n" + (p_proc.stdout or "")).strip()[-300:]
                        raise RuntimeError(f"docker compose pull 失敗: {tail}")
                    self._hm_log("イメージ取得完了。コンテナを起動中...", state="starting")
                    u_proc = await asyncio.to_thread(
                        subprocess.run,
                        ["docker", "compose", "-p", "ttsbot-hayamimi", "-f", str(compose_path), "up", "-d", "--no-build", "--force-recreate"],
                        capture_output=True,
                        text=True,
                        env=hm_env,
                        timeout=180.0,
                    )
                    if u_proc.returncode != 0:
                        tail = ((u_proc.stderr or "") + "\n" + (u_proc.stdout or "")).strip()[-300:]
                        raise RuntimeError(f"docker compose up 失敗: {tail}")
                elif docker_api.is_available():
                    self._hm_log("docker CLI 未搭載のため docker:cli ヘルパー経由で 2 段階 pull＆起動します...", state="pulling")
                    p_code, p_out = await asyncio.to_thread(
                        docker_api.run_compose_via_helper,
                        work_dir,
                        compose_rel,
                        ["pull"],
                        False,
                        900,
                        {"HAYAMIMI_SESSION_SECRET": hm_secret},
                    )
                    _append_hm_sanitized_logs(p_out)
                    if p_code != 0:
                        raise RuntimeError(f"ヘルパー経由 docker compose pull が終了コード {p_code} で失敗しました")
                    self._hm_log("イメージ取得完了。ヘルパー経由でコンテナを起動中...", state="starting")
                    u_code, u_out = await asyncio.to_thread(
                        docker_api.run_compose_via_helper,
                        work_dir,
                        compose_rel,
                        ["up", "-d", "--no-build", "--force-recreate"],
                        False,
                        180,
                        {"HAYAMIMI_SESSION_SECRET": hm_secret},
                    )
                    _append_hm_sanitized_logs(u_out)
                    if u_code != 0:
                        raise RuntimeError(f"ヘルパー経由 docker compose up が終了コード {u_code} で失敗しました")
                else:
                    raise RuntimeError("docker CLI / Docker Socket のどちらも利用できません")

                self._hm_log(f"コンテナ起動完了。初回モデル準備＆応答待機中 (最大300秒, port={safe_port})...", state="starting")
                ready = False
                for _ in range(100):
                    await asyncio.sleep(3.0)
                    st = await self.get_hayamimi_status(include_logs=False)
                    if not st.get("running"):
                        raise RuntimeError("Hayamimi コンテナが起動直後に停止しました。ログを確認してください。")
                    if (st.get("health") or {}).get("ready"):
                        ready = True
                        break

                self._hm_deploy_state["finished_at"] = time.time()
                if not ready:
                    self._hm_log("起動待機がタイムアウトしました（初回モデル取得中の可能性があります）。", state="starting_slow")
                    return {"success": True, "state": "starting_slow"}

                self._hm_log("Hayamimi Live の起動・疎通確認が完了しました！", state="running")
                return {"success": True, "state": "running"}
            except Exception as e:
                err_msg = str(e)[:300]
                self._hm_deploy_state["error"] = err_msg
                self._hm_deploy_state["finished_at"] = time.time()
                self._hm_log(f"エラー: {err_msg}", state="error")
                logger.error(f"[HayamimiDeploy] Failed: {err_msg}")
                return {"success": False, "state": "error", "error": err_msg}

    async def stop_hayamimi_engine(self, remove_volumes: bool = False) -> Dict[str, Any]:
        """独立コンテナ `ttsworker-hayamimi` を安全停止・削除する (既定でモデルボリューム保持、remove_volumes=True で全削除)。"""
        target_dir = Path(resolve_work_dir()) / "hayamimi_engine"
        compose_file = target_dir / "docker-compose.yml"
        removed_volumes: List[str] = []
        try:
            if shutil.which("docker") and compose_file.exists():
                down_cmd = ["docker", "compose", "-p", "ttsbot-hayamimi", "-f", str(compose_file), "down"]
                if remove_volumes:
                    down_cmd.append("-v")
                proc = await asyncio.to_thread(
                    subprocess.run,
                    down_cmd,
                    capture_output=True,
                    text=True,
                    timeout=60.0,
                )
                ok = proc.returncode == 0
                if ok and remove_volumes:
                    removed_volumes = ["ttsbot-hayamimi_hayamimi_models", "ttsbot-hayamimi_hayamimi_data"]
            elif docker_api.is_available():
                await asyncio.to_thread(docker_api.stop_container, HAYAMIMI_CONTAINER_NAME, 10)
                del_status, _ = await asyncio.to_thread(
                    docker_api.remove_container, HAYAMIMI_CONTAINER_NAME, True
                )
                ok = del_status in (200, 204, 404)
                if ok and remove_volumes:
                    for vol in ("ttsbot-hayamimi_hayamimi_models", "ttsbot-hayamimi_hayamimi_data"):
                        v_st, _ = await asyncio.to_thread(
                            docker_api.request,
                            "DELETE",
                            f"/volumes/{vol}?force=true",
                            None,
                            15,
                        )
                        if v_st in (200, 204):
                            removed_volumes.append(vol)
                    await asyncio.to_thread(
                        docker_api.request,
                        "DELETE",
                        "/networks/ttsbot-hayamimi_default",
                        None,
                        15,
                    )
            else:
                return {"success": False, "error": "docker CLI も docker.sock も利用できません"}

            if not ok:
                err_msg = "Hayamimi Live コンテナの停止・削除に失敗しました"
                self._hm_deploy_state["error"] = err_msg
                self._hm_log(f"停止エラー: {err_msg}", state="error")
                return {"success": False, "error": err_msg, "volumes_removed": False, "removed_volumes": removed_volumes}

            self._hm_deploy_state["error"] = ""
            if remove_volumes:
                self._hm_log("Hayamimi Live コンテナおよび関連ボリュームを停止・削除しました。", state="stopped")
            else:
                self._hm_log("Hayamimi Live コンテナを停止しました（モデルキャッシュは保持）。", state="stopped")
            return {
                "success": True,
                "state": "stopped",
                "volumes_removed": remove_volumes,
                "removed_volumes": removed_volumes,
            }
        except Exception as e:
            err_msg = str(e)[:200]
            self._hm_deploy_state["error"] = err_msg
            self._hm_log(f"停止エラー: {err_msg}", state="error")
            return {"success": False, "error": err_msg, "volumes_removed": False, "removed_volumes": removed_volumes}

    async def stop_voice_clone_engine(self) -> Dict[str, Any]:
        """独立コンテナ `ttsworker-voice-clone` のみを安全停止・削除する (他エンジン非干渉)。"""
        target_dir = Path(resolve_work_dir()) / "voice_clone_engine"
        compose_file = target_dir / "docker-compose.yml"
        try:
            if shutil.which("docker"):
                if compose_file.exists():
                    proc = await asyncio.to_thread(
                        subprocess.run,
                        ["docker", "compose", "-p", "ttsbot-voice-clone", "-f", str(compose_file), "down"],
                        capture_output=True,
                        text=True,
                        cwd=str(target_dir),
                        timeout=60.0,
                    )
                    ok = proc.returncode == 0
                else:
                    proc = await asyncio.to_thread(
                        subprocess.run,
                        ["docker", "rm", "-f", VOICE_CLONE_CONTAINER_NAME],
                        capture_output=True,
                        text=True,
                        timeout=30.0,
                    )
                    ok = proc.returncode == 0
            elif docker_api.is_available():
                await asyncio.to_thread(docker_api.stop_container, VOICE_CLONE_CONTAINER_NAME, 10)
                del_status, _ = await asyncio.to_thread(
                    docker_api.request,
                    "DELETE",
                    f"/containers/{VOICE_CLONE_CONTAINER_NAME}?force=1",
                    None,
                    15,
                )
                ok = del_status in (200, 204, 404)
            else:
                return {"success": False, "error": "docker CLI も docker.sock も利用できません"}
            self._vc_log("推論エンジンコンテナを停止しました", state="stopped")
            self._vc_deploy_state["finished_at"] = time.time()
            return {"success": ok, "state": "stopped"}
        except Exception as e:
            err_msg = str(e)[:200]
            self._vc_log(f"停止エラー: {err_msg}", state="error")
            return {"success": False, "error": err_msg}

    async def reconfigure_stack(self) -> Dict[str, Any]:
        """
        Master の /api/worker/manifest を取得し、Dockerfile / Compose を最新構成で書き出して再ビルド・再起動
        """
        result: Dict[str, Any] = {"success": False, "steps": []}
        session = await self.get_session()
        manifest_url = f"{get_master_url()}/api/worker/manifest"
        try:
            # トンネル / WAN 経由の Master は Worker トークンの無い要求を 403 で拒否する (LAN 直結時は不要だが常に付与)
            async with session.get(manifest_url, headers=worker_token_headers(), timeout=aiohttp.ClientTimeout(total=15.0)) as resp:
                if resp.status != 200:
                    err = f"Failed to get manifest: HTTP {resp.status}"
                    logger.error(f"❌ {err}")
                    result["error"] = err
                    return result
                manifest = await resp.json()
        except Exception as e:
            err = f"Manifest fetch error: {e}"
            logger.error(f"❌ {err}")
            result["error"] = err
            return result

        work_dir = resolve_work_dir()
        has_gpu = bool(self.specs.get("gpu"))
        thread_num = self.specs.get("thread_num", 2)
        alloc_cpus = self.specs.get("alloc_cpus", 2)

        ram_vv = self.specs.get("ram_vv", 1)
        ram_sv = self.specs.get("ram_sv", 1)
        ram_ci = self.specs.get("ram_ci", 4 if has_gpu else 2)

        # manifest_version を処理開始直後に先行保存 (KilledされてもWORK_DIRに残るため次回起動時にスキップ)
        manifest_ver = manifest.get("manifest_version", "")
        if manifest_ver:
            mf_path = os.path.join(work_dir, ".manifest_version")
            try:
                with open(mf_path, "w", encoding="utf-8") as f:
                    f.write(manifest_ver)
                logger.info(f"📌 manifest_version を先行保存しました: {manifest_ver}")
            except Exception as e:
                logger.warning(f"⚠️ manifest_version 保存失敗: {e}")

        logger.info(f"⚙️ [Reconfigure] 構成適用を開始します (work_dir={work_dir}, GPU={has_gpu})")

        stack = render_worker_stack(
            manifest, has_gpu, thread_num=thread_num, alloc_cpus=alloc_cpus,
            ram_vv=ram_vv, ram_sv=ram_sv, ram_ci=ram_ci,
            gpu_compute_cap=str(self.specs.get("gpu_compute_cap") or ""),
            gpu_driver_version=str(self.specs.get("gpu_driver_version") or ""),
            gpu_name=str(self.specs.get("gpu_name") or ""),
        )
        logger.info(
            f"🎯 [Reconfigure] COEIROINK 選定: edition={stack.get('coeiroink_edition')}, "
            f"dir={stack.get('coeiroink_dir')} (gpu={self.specs.get('gpu_name') or 'none'}, "
            f"cc={self.specs.get('gpu_compute_cap') or '?'}, driver={self.specs.get('gpu_driver_version') or '?'})"
        )
        vv_image = stack["vv_image"]
        compose_content = stack["compose"]

        # 1. SHAREVOX Dockerfile 生成
        sv_dir = os.path.join(work_dir, "docker", "sharevox")
        os.makedirs(sv_dir, exist_ok=True)
        with open(os.path.join(sv_dir, "Dockerfile"), "w", encoding="utf-8", newline="\n") as f:
            f.write(stack["sharevox_dockerfile"])
        result["steps"].append({"step": "sharevox_dockerfile", "success": True})

        # 2. COEIROINK Dockerfile & entrypoint.sh 生成
        ci_dir = os.path.join(work_dir, "docker", "coeiroink")
        os.makedirs(ci_dir, exist_ok=True)
        with open(os.path.join(ci_dir, "Dockerfile"), "w", encoding="utf-8", newline="\n") as f:
            f.write(stack["coeiroink_dockerfile"])
        with open(os.path.join(ci_dir, "entrypoint.sh"), "w", encoding="utf-8", newline="\n") as f:
            f.write(stack["coeiroink_entrypoint"])
        try:
            os.chmod(os.path.join(ci_dir, "entrypoint.sh"), 0o755)
        except Exception:
            pass
        result["steps"].append({"step": "coeiroink_dockerfile", "success": True})

        # 3. docker-compose.worker.yml 生成 (内容は render_worker_stack で描画済み)
        # ホスト側作業ディレクトリの解決と、COEIROINK ハイブリッドRAMDiskマウントパスの正規化
        # (ヘルパーコンテナ経由起動時に相対パスが /work/coeiroink_models に誤解決され空マウントされる不具合を防止)
        host_work = docker_api.get_host_work_dir() or work_dir
        if len(host_work) >= 2 and host_work[0].isalpha() and host_work[1] == ":":
            norm_work = host_work.replace("\\", "/").rstrip("/")
        elif host_work.startswith("/"):
            norm_work = host_work.rstrip("/")
        else:
            norm_work = "."

        hybrid_mount_src = f"{norm_work}/coeiroink_hybrid"
        ssd_mount_src = f"{norm_work}/coeiroink_models"
        ram_mount_src = f"{norm_work}/coeiroink_ram"

        compose_content = normalize_coeiroink_compose_volumes(compose_content, hybrid_mount_src, ssd_mount_src, ram_mount_src)

        compose_path = os.path.join(work_dir, "docker-compose.worker.yml")
        # 再構成前のイメージ情報 (版上げ・再ビルド成功後に旧イメージだけを削除する)
        prev_vv_image = read_compose_service_image(compose_path, "worker-voicevox")
        prev_built_ids = {
            "sharevox": await asyncio.to_thread(get_local_image_id, "ttsbot-worker-engines-worker-sharevox:latest"),
            "coeiroink": await asyncio.to_thread(get_local_image_id, "ttsbot-worker-engines-worker-coeiroink:latest"),
        }
        with open(compose_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(compose_content)
        result["steps"].append({"step": "compose_generate", "success": True, "path": compose_path, "hybrid_mount_src": hybrid_mount_src, "ssd_mount_src": ssd_mount_src, "ram_mount_src": ram_mount_src})

        # 4. COEIROINK モデル同期
        await self.sync_coeiroink_models(work_dir)
        result["steps"].append({"step": "models_sync", "success": True})

        # 既存の同名エンジンコンテナの Conflict を防止するために事前クリーンアップ
        logger.info("🧹 既存のエンジンコンテナをクリーンアップ中 (Conflict防止)...")
        for cname in ["ttsworker-voicevox", "ttsworker-sharevox", "ttsworker-coeiroink"]:
            try:
                await asyncio.to_thread(docker_api.remove_container, cname, force=True)
            except Exception as e:
                logger.debug(f"クリーンアップスキップ ({cname}): {e}")
        # CLI が利用可能な環境でも事前に同名コンテナを強制排除
        if shutil.which("docker"):
            try:
                await asyncio.to_thread(
                    subprocess.run,
                    ["docker", "rm", "-f", "ttsworker-voicevox", "ttsworker-sharevox", "ttsworker-coeiroink"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10
                )
            except Exception:
                pass

        # 5. docker compose up -d --build (※ --remove-orphans は Agent コンテナが誤削除されるため絶対に使用しない)
        compose_fname = os.path.basename(compose_path)
        has_docker_cli = bool(shutil.which("docker"))
        # 使わない設定のエンジンは作らない。次に使うときに新しい構成で作り直せるよう記録しておく
        active_engines = [e for e in ENGINES if e not in self.engine_states]
        up_args = ["up", "-d", "--build"] + [f"worker-{e}" for e in active_engines]
        if self.engine_states:
            self._outdated_engines.update(self.engine_states)
            self._save_engine_states()
        logger.info(f"🚀 docker compose {' '.join(up_args)} を実行します (work_dir={work_dir})...")

        if not active_engines:
            logger.info("ℹ️ [Engine State] すべてのエンジンを使わない設定のため、起動しません。")
            result["steps"].append({"step": "compose_up", "skipped": True, "reason": "all engines are turned off"})
        elif has_docker_cli:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "docker", "compose", "-f", compose_path, *up_args,
                    cwd=work_dir,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=1200)
                if proc.returncode != 0:
                    err_msg = stderr.decode(errors="replace")[-1000:]
                    logger.error(f"❌ docker compose 実行エラー (rc={proc.returncode}): {err_msg}")
                    result["steps"].append({"step": "compose_up", "success": False, "error": err_msg})
                    return result
                logger.info("✅ docker compose up -d --build 完了！")
                result["steps"].append({"step": "compose_up", "success": True})
            except Exception as e:
                logger.error(f"❌ docker compose 実行例外: {e}")
                result["steps"].append({"step": "compose_up", "success": False, "error": str(e)})
                return result
        else:
            # docker CLI がない場合は docker:cli ヘルパーコンテナを使用
            logger.info("ℹ️ docker CLI 未検出のため、docker:cli ヘルパーコンテナ経由で実行します")
            try:
                code, out = await asyncio.to_thread(
                    docker_api.run_compose_via_helper,
                    work_dir,
                    compose_fname,
                    up_args,
                    False,
                    1200
                )
                if code != 0:
                    logger.error(f"❌ ヘルパー経由 docker compose 実行エラー (rc={code}): {out[-1000:]}")
                    result["steps"].append({"step": "compose_up", "success": False, "error": out[-1000:]})
                    return result
                logger.info("✅ ヘルパー経由 docker compose up -d --build 完了！")
                result["steps"].append({"step": "compose_up", "success": True})
            except Exception as e:
                logger.error(f"❌ ヘルパー経由 docker compose 実行例外: {e}")
                result["steps"].append({"step": "compose_up", "success": False, "error": str(e)})
                return result

        # 6. ヘルスチェック待機 (最大90秒)
        logger.info("⏳ 各エンジンの起動完了を待機中...")
        healthy_engines = set()
        for eng_name in active_engines:
            meta = ENGINES[eng_name]
            port = meta["port"]
            health_path = meta.get("health_path", "/")
            for _ in range(90):
                try:
                    status, _body = await engine_request(
                        session, "GET", port, health_path, timeout=aiohttp.ClientTimeout(total=2.0)
                    )
                    if status in (200, 404):
                        logger.info(f"  ✅ {eng_name} ({port}) 正常稼働確認")
                        healthy_engines.add(eng_name)
                        break
                except Exception:
                    pass
                await asyncio.sleep(1.0)

        # 6.5 版を上げた・再ビルドした旧エンジンイメージを安全に削除 (新エンジンの起動確認後のみ・強制なし)
        if prev_vv_image and prev_vv_image != vv_image:
            # 使わない設定なら、次は新しい版で作り直すため旧イメージは要らない
            if "voicevox" in healthy_engines or "voicevox" not in active_engines:
                removed, detail = await asyncio.to_thread(remove_superseded_engine_image, prev_vv_image)
                result["steps"].append({"step": "old_voicevox_image_cleanup", "image": prev_vv_image, "success": removed, "detail": detail})
            else:
                logger.warning(f"⚠️ 新しい VOICEVOX ({vv_image}) の起動を確認できないため、旧イメージ {prev_vv_image} は残します。")
                result["steps"].append({"step": "old_voicevox_image_cleanup", "image": prev_vv_image, "skipped": True, "reason": "new engine not healthy"})

        for eng_key, img_ref in (
            ("sharevox", "ttsbot-worker-engines-worker-sharevox:latest"),
            ("coeiroink", "ttsbot-worker-engines-worker-coeiroink:latest"),
        ):
            old_id = prev_built_ids.get(eng_key, "")
            if not old_id or eng_key not in active_engines:
                continue
            new_id = await asyncio.to_thread(get_local_image_id, img_ref)
            if old_id == new_id:
                continue
            if eng_key in healthy_engines:
                removed, detail = await asyncio.to_thread(remove_superseded_built_image, old_id, new_id, img_ref)
                result["steps"].append({"step": f"old_{eng_key}_image_cleanup", "image_id": old_id, "success": removed, "detail": detail})
            else:
                logger.warning(f"⚠️ 新しい {eng_key.upper()} の起動を確認できないため、旧イメージ {old_id[:19]} は残します。")
                result["steps"].append({"step": f"old_{eng_key}_image_cleanup", "image_id": old_id, "skipped": True, "reason": "new engine not healthy"})

        # 7. Master へ再登録
        await self.register_to_master()

        # 8. マニフェストバージョン確認 (先行保存済みのため確認のみ)
        manifest_ver = manifest.get("manifest_version", "")
        logger.info(f"✅ manifest_version={manifest_ver} の処理が完了しました。")

        result["success"] = True
        logger.info(f"🎉 ノード完全再構成 (manifest_version={manifest_ver}) が完了しました！")
        return result

    async def self_update(self, update_agent: bool = True, update_engines: bool = True, full: bool = False) -> Dict[str, Any]:
        """
        自己アップデートまたは完全再構成を実行する。
        full=True の場合:
          Master からマニフェストを取得し、Dockerfile・Compose・モデル同期・再ビルドを一括自動実行
        """
        async with self._update_lock:
            logger.info(f"🔄 [Self Update] アップデートを開始します (full={full}, update_agent={update_agent})...")
            result: Dict[str, Any] = {"success": False, "steps": []}

            # ===== Step A: Agent 自身のコード更新 =====
            if update_agent:
                session = await self.get_session()
                agent_url = f"{get_master_url()}/static/agent.py"
                try:
                    async with session.get(agent_url, timeout=aiohttp.ClientTimeout(total=15.0)) as resp:
                        if resp.status == 200:
                            new_code = await resp.text()
                            new_version = "unknown"
                            for line in new_code.splitlines():
                                if line.strip().startswith("AGENT_VERSION"):
                                    new_version = line.split('=')[1].strip().strip('"\'')
                                    break

                            if new_version == AGENT_VERSION:
                                step_r = {"step": "agent_download", "skipped": True,
                                          "reason": f"already latest ({AGENT_VERSION})"}
                                result["steps"].append(step_r)
                                logger.info(f"✅ agent.py は最新版です (v{AGENT_VERSION})。")
                                if not python_is_outdated():
                                    update_agent = False
                                else:
                                    logger.info(f"ℹ️ 現在の Python は {sys.version.split()[0]} です。{AGENT_PYTHON_IMAGE} へのコンテナ再作成を継続します。")
                            else:
                                tmp_path = AGENT_SCRIPT_PATH + ".new"
                                with open(tmp_path, "w", encoding="utf-8") as f:
                                    f.write(new_code)
                                os.replace(tmp_path, AGENT_SCRIPT_PATH)
                                step_r = {"step": "agent_download", "success": True,
                                          "old_version": AGENT_VERSION, "new_version": new_version}
                                result["steps"].append(step_r)
                                logger.info(f"✅ agent.py を v{AGENT_VERSION} → v{new_version} に更新しました。")
                        else:
                            step_r = {"step": "agent_download", "success": False, "status": resp.status}
                            result["steps"].append(step_r)
                            logger.warning(f"⚠️ agent.py の取得に失敗しました (HTTP {resp.status})。")
                            update_agent = False
                except Exception as e:
                    result["steps"].append({"step": "agent_download", "error": str(e)})
                    logger.error(f"❌ agent.py ダウンロードエラー: {e}")
                    update_agent = False

            # ===== Step B: 完全再構成 (full=True) =====
            if full:
                recon_res = await self.reconfigure_stack()
                result["steps"].extend(recon_res.get("steps", []))
                result["success"] = recon_res.get("success", False)
                if not result["success"]:
                    result["error"] = recon_res.get("error", "Reconfiguration failed")

            # ===== Step C: 通常の engines 更新 (full=False かつ update_engines=True) =====
            elif update_engines:
                compose_file = WORKER_COMPOSE_FILE
                if not os.path.exists(compose_file):
                    msg = f"compose ファイルが見つかりません: {compose_file}"
                    logger.warning(f"⚠️ {msg}")
                    result["steps"].append({"step": "engines", "skipped": True, "reason": msg})
                else:
                    has_docker_cli = bool(shutil.which("docker"))
                    compose_fname = os.path.basename(compose_file)
                    work_dir = resolve_work_dir()
                    services = [f"worker-{e}" for e in ENGINES if e not in self.engine_states]

                    if not services:
                        result["success"] = True
                        result["steps"].append({"step": "engines", "skipped": True, "reason": "all engines are turned off"})
                    elif has_docker_cli:
                        try:
                            proc = await asyncio.create_subprocess_exec(
                                "docker", "compose", "-f", compose_file, "pull", *services,
                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                            )
                            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=300)
                            result["steps"].append({
                                "step": "engines_pull", "returncode": proc.returncode,
                                "stderr": stderr.decode(errors="replace")[-800:]
                            })
                            log_compose_result("docker compose pull", proc.returncode, stderr.decode(errors="replace"))
                        except asyncio.TimeoutError:
                            result["steps"].append({"step": "engines_pull", "error": "timeout"})

                        try:
                            proc = await asyncio.create_subprocess_exec(
                                "docker", "compose", "-f", compose_file, "up", "-d", *services,
                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                            )
                            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
                            result["steps"].append({
                                "step": "engines_up", "returncode": proc.returncode,
                                "stderr": stderr.decode(errors="replace")[-800:]
                            })
                            log_compose_result("docker compose up -d", proc.returncode, stderr.decode(errors="replace"))
                            result["success"] = proc.returncode == 0
                        except asyncio.TimeoutError:
                            result["steps"].append({"step": "engines_up", "error": "timeout"})
                    elif docker_api.is_available():
                        logger.info("ℹ️ docker CLI 未検出のため、docker:cli ヘルパーコンテナ経由で engines を更新します")
                        try:
                            code, out = await asyncio.to_thread(
                                docker_api.run_compose_via_helper,
                                work_dir,
                                compose_fname,
                                ["pull", *services],
                                False,
                                300
                            )
                            result["steps"].append({"step": "engines_pull", "returncode": code, "stderr": out[-800:]})
                            log_compose_result("ヘルパー経由 docker compose pull", code, out)
                        except Exception as e:
                            result["steps"].append({"step": "engines_pull", "error": str(e)})

                        try:
                            code, out = await asyncio.to_thread(
                                docker_api.run_compose_via_helper,
                                work_dir,
                                compose_fname,
                                ["up", "-d", *services],
                                False,
                                120
                            )
                            result["steps"].append({"step": "engines_up", "returncode": code, "stderr": out[-800:]})
                            log_compose_result("ヘルパー経由 docker compose up -d", code, out)
                            result["success"] = (code == 0)
                        except Exception as e:
                            result["steps"].append({"step": "engines_up", "error": str(e)})
                    else:
                        logger.error("❌ docker CLI も docker.sock も利用できません。")
                        result["steps"].append({"step": "engines", "error": "docker unavailable"})

            if not update_agent and not update_engines and not full:
                result["success"] = True

            # Agent コンテナの再起動 (ファイルを更新した場合のみ最後に実施)
            # docker restart だけではイメージが変わらないため、
            # docker compose pull + up -d でコンテナを再作成する
            if update_agent:
                try:
                    work_dir = resolve_work_dir()
                    agent_compose = AGENT_COMPOSE_FILE
                    # フォールバック: WORK_DIR 配下の docker-compose.agent.yml を検索
                    if not os.path.exists(agent_compose):
                        fallback = os.path.join(work_dir, "docker-compose.agent.yml")
                        if os.path.exists(fallback):
                            agent_compose = fallback
                        elif not (os.path.isdir(work_dir) and os.listdir(work_dir)):
                            # 作業ディレクトリが無い・空 = バインドマウント未準備の可能性。
                            # ここで標準構成を生成すると、ホスト側の本来の構成 (Windows はポート公開・GPU 情報・トークン) を失う
                            logger.warning(f"⚠️ {work_dir} が空に見えるため、agent compose の自動生成をスキップします (マウント未準備の可能性)")
                        elif "docker-desktop" in (socket.gethostname() or "").lower():
                            # Docker Desktop (Windows/macOS) では network_mode: host がホストへポートを公開しないため、
                            # Linux 用の標準構成は生成しない (セットアップスクリプトの再実行で復元する)
                            logger.warning("⚠️ docker-compose.agent.yml が見つかりません。Docker Desktop 環境のため自動生成せず、セットアップスクリプトでの復元を推奨します")
                        else:
                            # 存在しない場合は標準構成で自動生成
                            try:
                                minimal_agent_compose = (
                                    "services:\n"
                                    "  worker-agent:\n"
                                    f"    image: {AGENT_PYTHON_IMAGE}\n"
                                    "    container_name: ttsworker-agent\n"
                                    "    restart: unless-stopped\n"
                                    "    network_mode: host\n"
                                    "    volumes:\n"
                                    "      - /var/run/docker.sock:/var/run/docker.sock\n"
                                    "      - ./:/work\n"
                                    "      - ./docker/agent:/app\n"
                                    "      - ./coeiroink_models:/coeiroink_models\n"
                                    "      - ./coeiroink_ram:/coeiroink_ram\n"
                                    "      - ./docker-compose.worker.yml:/app/docker-compose.worker.yml\n"
                                    "    working_dir: /app\n"
                                    "    environment:\n"
                                    f"      - MASTER_URL={get_master_url()}\n"
                                    f"      - NODE_ID={NODE_ID}\n"
                                    "      - AGENT_PORT=50030\n"
                                    "      - WORK_DIR=/work\n"
                                    "      - WORKER_COMPOSE_FILE=/work/docker-compose.worker.yml\n"
                                    "    command: >\n"
                                    "      sh -c \"pip install --quiet --no-cache-dir --root-user-action=ignore aiohttp && python3 agent.py\"\n"
                                )
                                with open(fallback, "w", encoding="utf-8") as f:
                                    f.write(minimal_agent_compose)
                                agent_compose = fallback
                                logger.info(f"📝 {fallback} を自動生成しました。")
                            except Exception as e:
                                logger.warning(f"⚠️ agent compose 自動生成失敗: {e}")

                    # 1) docker-compose.agent.yml のイメージ指定を AGENT_PYTHON_IMAGE に自動更新
                    if os.path.exists(agent_compose):
                        ensure_agent_compose_runtime(agent_compose)

                    # 2) コンテナ再作成または Graceful Restart の実行
                    agent_container = os.getenv("AGENT_CONTAINER_NAME", "ttsworker-agent")

                    # 目標より古い Python の場合は、相対パスを絶対パス化した再作成用 compose を用意する。
                    # 用意できない (ホスト側パスを特定できない) 場合は誤ったマウントで壊さないよう再作成せず、再起動のみ行う
                    recreate_compose = None
                    if python_is_outdated() and os.path.exists(agent_compose):
                        host_work_for_recreate = docker_api.get_host_work_dir() if docker_api.is_available() else None
                        recreate_compose = build_agent_recreate_compose(agent_compose, host_work_for_recreate)
                        if not recreate_compose:
                            mark_python_upgrade_attempt()
                            logger.warning(
                                f"⚠️ [Agent Self-Update] ホスト側の作業ディレクトリを特定できないため、{AGENT_PYTHON_IMAGE} への再作成を見送り、"
                                f"現在の Python ({sys.version.split()[0]}) のまま再起動します。セットアップスクリプトの再実行で更新できます。"
                            )

                    # すでに目標 Python (AGENT_TARGET_PYTHON) 以上で動作している、または再作成できない場合:
                    # コンテナイメージの切り替えは不要であり、更新された agent.py はすでにマウント先に保存済み。
                    # ヘルパーコンテナや Compose 起動を行わず、コンテナ自身を Graceful Restart して
                    # 100% 確実に最新コードで再起動する (Docker の restart: unless-stopped により自動再開)
                    if not recreate_compose:
                        logger.info(f"🎉 [Agent Self-Update] Python {sys.version.split()[0]} 稼働中: コンテナを Graceful Restart して最新 agent.py を反映します")
                        async def _restart_self():
                            await asyncio.sleep(1.0)
                            if docker_api.is_available():
                                try:
                                    docker_api.restart_container(agent_container, 2)
                                    return
                                except Exception:
                                    pass
                            # フォールバック: プロセス終了 (restart ポリシーで自動再起動)
                            os._exit(0)

                        asyncio.create_task(_restart_self())
                        result["steps"].append({"step": "agent_restart", "success": True, "method": "graceful_restart"})
                        result["success"] = True
                        return result

                    async def _recreate_self(compose_path=recreate_compose, wd=work_dir, cfname=os.path.basename(recreate_compose), cname=agent_container):
                        await asyncio.sleep(1.5)
                        has_docker_cli = bool(shutil.which("docker"))

                        if has_docker_cli and os.path.exists(compose_path):
                            logger.info(f"🔄 [Agent Self-Update] 直接 docker compose pull & up -d を実行します")
                            try:
                                pull_proc = await asyncio.create_subprocess_exec(
                                    "docker", "compose", "-p", "ttsbot-worker-agent", "-f", compose_path, "pull",
                                    cwd=wd,
                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                                )
                                await asyncio.wait_for(pull_proc.communicate(), timeout=180)
                                await asyncio.create_subprocess_exec(
                                    "docker", "compose", "-p", "ttsbot-worker-agent", "-f", compose_path, "up", "-d", "--force-recreate",
                                    cwd=wd,
                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                                )
                                return
                            except Exception as e:
                                logger.warning(f"⚠️ 直接 docker compose 失敗、ヘルパーコンテナを試行: {e}")

                        # docker CLI がない場合、または直接実行失敗時はヘルパーコンテナ方式
                        if docker_api.is_available() and os.path.exists(compose_path):
                            logger.info(f"🔄 [Agent Self-Update] docker:cli ヘルパー経由で pull & up -d を実行します")
                            try:
                                code, out = await asyncio.to_thread(
                                    docker_api.run_compose_via_helper, wd, cfname, ["pull"], False, 180
                                )
                                logger.info(f"🔄 [Agent Self-Update] pull 完了 (code={code})")
                                code, out = await asyncio.to_thread(
                                    docker_api.run_compose_via_helper, wd, cfname, ["up", "-d"], True, 60
                                )
                                logger.info(f"🔄 [Agent Self-Update] up -d をバックグラウンド起動しました (code={code})")
                                return
                            except Exception as e:
                                logger.warning(f"⚠️ ヘルパーコンテナ実行失敗: {e}")

                        # 最終フォールバック: コンテナ再起動
                        logger.warning("⚠️ compose による再作成が利用できないため、コンテナ再起動にフォールバックします")
                        if docker_api.is_available():
                            await asyncio.to_thread(docker_api.restart_container, cname, 5)
                        elif has_docker_cli:
                            await asyncio.to_thread(subprocess.run, ["docker", "restart", cname], timeout=30)

                    # 再作成が失敗して旧 Python のまま戻った場合に、Master へ繰り返し更新要求しないよう試行時刻を記録
                    mark_python_upgrade_attempt()
                    asyncio.create_task(_recreate_self())
                    result["steps"].append({"step": "agent_recreate", "scheduled": True,
                                            "compose": agent_compose})
                    logger.info(f"🔄 Agent コンテナを 1.5秒後に pull + 再作成します (compose={recreate_compose})")
                except Exception as e:
                    result["steps"].append({"step": "agent_restart", "error": str(e)})
                    logger.error(f"❌ Agent 再起動に失敗: {e}")

            return result

    async def auto_version_check_loop(self):
        """
        定期的に Master の manifest & agent.py バージョンをチェックし、新版があれば自動アップデート。
        """
        await asyncio.sleep(120)
        logger.info(f"🔍 [AutoUpdate] 定期構成チェックを開始します (間隔={AUTO_UPDATE_CHECK_INTERVAL}分)")

        while True:
            # Master がハートビートで更新を調停している場合は、全台同時更新を避けるため本ループでは更新しない
            if getattr(self, "_master_coordinates_updates", False):
                logger.debug("[AutoUpdate] Master 調停モードのため定期チェックをスキップします。")
                await asyncio.sleep(AUTO_UPDATE_CHECK_INTERVAL * 60)
                continue
            try:
                session = await self.get_session()
                manifest_url = f"{get_master_url()}/api/worker/manifest"
                async with session.get(manifest_url, headers=worker_token_headers(), timeout=aiohttp.ClientTimeout(total=10.0)) as resp:
                    if resp.status == 200:
                        manifest = await resp.json()
                        remote_manifest_ver = manifest.get("manifest_version")
                        remote_agent_ver = manifest.get("agent_version")

                        work_dir = resolve_work_dir()
                        mf_path = os.path.join(work_dir, ".manifest_version")
                        local_manifest_ver = ""
                        if os.path.exists(mf_path):
                            try:
                                with open(mf_path, "r", encoding="utf-8") as f:
                                    local_manifest_ver = f.read().strip()
                            except Exception:
                                pass

                        def _is_newer(remote: str, local: str) -> bool:
                            try:
                                r_parts = [int(x) for x in remote.split(".")]
                                l_parts = [int(x) for x in local.split(".")]
                                return r_parts > l_parts
                            except Exception:
                                return False

                        need_reconfigure = bool(remote_manifest_ver and remote_manifest_ver != local_manifest_ver)
                        need_agent_update = bool(remote_agent_ver and _is_newer(remote_agent_ver, AGENT_VERSION)) or python_upgrade_pending()

                        if need_agent_update or need_reconfigure:
                            logger.info(
                                f"🆕 [AutoUpdate] 構成更新を検出！ (Manifest: {local_manifest_ver} → {remote_manifest_ver}, Agent: {AGENT_VERSION} → {remote_agent_ver})"
                            )
                            if not self._update_lock.locked():
                                asyncio.create_task(
                                    self.self_update(
                                        update_agent=need_agent_update,
                                        update_engines=False,
                                        full=need_reconfigure
                                    )
                                )
                        else:
                            logger.debug(f"[AutoUpdate] 最新構成です (Manifest={local_manifest_ver}, Agent=v{AGENT_VERSION})")
                            # 定期監査: エンジンスタックが欠損していないか確認・自動修復
                            try:
                                await self.ensure_engine_stack_exists()
                            except Exception as e_st:
                                logger.debug(f"[AutoUpdate] スタック定期監査例外: {e_st}")
            except Exception as e:
                logger.debug(f"[AutoUpdate] バージョンチェック失敗: {e}")

            await asyncio.sleep(AUTO_UPDATE_CHECK_INTERVAL * 60)



# --- Web API ハンドラー ---

AGENT_APP_KEY = web.AppKey("agent", WorkerAgent)

async def handle_engine_start(request: web.Request) -> web.Response:
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    eng = request.query.get("engine", "").lower()
    voice = ""
    if not eng:
        try:
            body = await request.json()
            eng = body.get("engine", "").lower()
            voice = body.get("voice", "")
        except Exception:
            pass
    if eng not in ENGINES:
        return web.json_response({"error": f"Unknown engine: {eng}"}, status=400)
    if eng == "coeiroink":
        agent.remember_coeiroink_voice(voice)
    if agent._update_lock.locked():
        # 構成再適用中に旧イメージからエンジンを作らないよう、更新完了まで起動要求は受け付けない
        return web.json_response({"success": False, "engine": eng, "error": "アップデート実行中のためエンジンを起動できません。"}, status=409)
    if eng in agent.engine_states:
        return web.json_response({"success": False, "engine": eng, "error": "WebUI の設定で使わないエンジンになっています。"})
    ok = await agent.start_engine(eng)
    return web.json_response({"success": ok, "engine": eng})


async def handle_engine_stop(request: web.Request) -> web.Response:
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    eng = request.query.get("engine", "").lower()
    if not eng:
        try:
            body = await request.json()
            eng = body.get("engine", "").lower()
        except Exception:
            pass
    if eng == "all" or not eng:
        results = {}
        for e in ENGINES:
            results[e] = await agent.stop_engine_async(e)
        logger.info(f"🛑 [Remote Stop] Master requested stopping all engines: {results}")
        return web.json_response({"success": True, "engines": results})

    if eng not in ENGINES:
        return web.json_response({"error": f"Unknown engine: {eng}"}, status=400)
    ok = await agent.stop_engine_async(eng)
    return web.json_response({"success": ok, "engine": eng})


async def handle_status(request: web.Request) -> web.Response:
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    now = time.time()

    # リソース情報は最大 5秒キャッシュ (頻繁な nvidia-smi 呼び出しを防ぐ)
    if now - agent._last_resource_time > 5.0:
        agent._last_resource_usage = await asyncio.to_thread(get_resource_usage)
        agent._last_resource_time = now

    work_dir = resolve_work_dir()
    mf_path = os.path.join(work_dir, ".manifest_version")
    local_manifest_ver = ""
    if os.path.exists(mf_path):
        try:
            with open(mf_path, "r", encoding="utf-8") as f:
                local_manifest_ver = f.read().strip()
        except Exception:
            pass

    res = {
        "node_id": agent.node_id,
        "ip": agent.local_ip,
        "master_registered": agent.registered_to_master,
        "agent_version": AGENT_VERSION,
        "manifest_version": local_manifest_ver,
        "specs": agent.specs,
        "resources": agent._last_resource_usage,
        "engines": {
            eng: {
                "running": is_container_running(meta["container_name"]),
                "port": meta["port"],
                "last_used_seconds_ago": round(now - agent.last_used_time.get(eng, 0)) if agent.last_used_time.get(eng, 0) > 0 else None
            }
            for eng, meta in ENGINES.items()
        },
        "ram_status": agent.ram_manager.get_status() if agent.ram_manager else None,
        "voice_clone": {
            "running": is_container_running(VOICE_CLONE_CONTAINER_NAME),
            "port": VOICE_CLONE_PORT,
            "deploy_state": agent._vc_deploy_state.get("state", "idle"),
        },
        "hayamimi": {
            "running": is_container_running(HAYAMIMI_CONTAINER_NAME),
            "port": HAYAMIMI_PORT,
            "deploy_state": agent._hm_deploy_state.get("state", "idle"),
        },
    }
    return web.json_response(res)


async def handle_voice_clone_status(request: web.Request) -> web.Response:
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    include_logs = request.query.get("include_logs", "").lower() in ("1", "true")
    return web.json_response(await agent.get_voice_clone_status(include_logs=include_logs))


async def handle_voice_clone_deploy(request: web.Request) -> web.Response:
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    if agent._vc_deploy_lock.locked():
        return web.json_response({"success": False, "message": "ボイスクローンエンジンのデプロイが既に実行中です。"}, status=409)
    try:
        body = await request.json()
    except Exception:
        body = {}
    engine_secret = str(body.get("engine_secret") or "").strip() or None
    deploy_mode = str(body.get("deploy_mode") or "pull").strip().lower()
    compute_mode = str(body.get("compute_mode") or "gpu").strip().lower()
    image_ref = str(body.get("image_ref") or "").strip() or None
    try:
        vram_fraction = float(body.get("vram_fraction", 0.33))
    except (TypeError, ValueError):
        vram_fraction = 0.33
    try:
        cpu_limit = float(body.get("cpu_limit", 4.0))
    except (TypeError, ValueError):
        cpu_limit = 4.0
    try:
        cpu_threads = int(body.get("cpu_threads", 4))
    except (TypeError, ValueError):
        cpu_threads = 4
    asyncio.create_task(
        agent.deploy_voice_clone_engine(
            engine_secret=engine_secret,
            vram_fraction=vram_fraction,
            deploy_mode=deploy_mode,
            compute_mode=compute_mode,
            image_ref=image_ref,
            cpu_limit=cpu_limit,
            cpu_threads=cpu_threads,
        )
    )
    return web.json_response({
        "success": True,
        "state": "downloading",
        "message": "ボイスクローン推論エンジンのデプロイを開始しました。",
        "port": VOICE_CLONE_PORT,
    }, status=202)


async def handle_voice_clone_start(request: web.Request) -> web.Response:
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    if agent._vc_deploy_lock.locked():
        return web.json_response({"success": False, "error": "デプロイ処理中のため起動できません。"}, status=409)
    return web.json_response(await agent.wake_voice_clone_engine())


async def handle_voice_clone_stop(request: web.Request) -> web.Response:
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    if agent._vc_deploy_lock.locked():
        return web.json_response({"success": False, "message": "デプロイ処理中のため停止できません。"}, status=409)
    res = await agent.stop_voice_clone_engine()
    return web.json_response(res)


async def handle_hayamimi_status(request: web.Request) -> web.Response:
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    include_logs = request.query.get("include_logs", "").lower() in ("1", "true")
    return web.json_response(await agent.get_hayamimi_status(include_logs=include_logs))


async def handle_hayamimi_deploy(request: web.Request) -> web.Response:
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    if agent._hm_deploy_lock.locked():
        return web.json_response({"success": False, "message": "Hayamimi Live のデプロイが既に実行中です。"}, status=409)
    try:
        body = await request.json()
    except Exception:
        body = {}
    image_ref = str(body.get("image_ref") or "").strip() or None
    try:
        port = int(body.get("port", HAYAMIMI_PORT))
    except (TypeError, ValueError):
        port = HAYAMIMI_PORT
    asyncio.create_task(agent.deploy_hayamimi_engine(image_ref=image_ref, port=port))
    return web.json_response({
        "success": True,
        "state": "pulling",
        "message": "Hayamimi Live のデプロイを開始しました。",
        "port": port,
    }, status=202)


async def handle_hayamimi_stop(request: web.Request) -> web.Response:
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    if agent._hm_deploy_lock.locked():
        return web.json_response({"success": False, "message": "デプロイ処理中のため停止できません。"}, status=409)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            body = {}
    except Exception:
        body = {}
    remove_volumes = bool(body.get("remove_volumes", False))
    res = await agent.stop_hayamimi_engine(remove_volumes=remove_volumes)
    return web.json_response(res)


async def handle_update(request: web.Request) -> web.Response:
    """Master または管理者からの自己アップデート・完全再構成トリガー"""
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    if agent._update_lock.locked():
        return web.json_response({"success": False, "message": "アップデートが既に実行中です。"}, status=409)
    try:
        body = await request.json()
    except Exception:
        body = {}
    update_agent   = bool(body.get("update_agent",   True))
    update_engines = bool(body.get("update_engines", True))
    full           = bool(body.get("full",           False))

    asyncio.create_task(agent.self_update(update_agent=update_agent, update_engines=update_engines, full=full))
    return web.json_response({
        "success": True,
        "message": "完全再構成・アップデートを開始しました。" if full else "アップデートを開始しました。",
        "current_agent_version": AGENT_VERSION,
        "update_agent": update_agent,
        "update_engines": update_engines,
        "full": full,
    })


async def handle_logs(request: web.Request) -> web.Response:
    """直近の Worker ログおよび各エンジンコンテナのログを返却 (デバッグ・稼働監視用)"""
    lines = int(request.query.get("lines", request.query.get("tail", "100")))
    target = request.query.get("target", "all").lower()

    res_data: Dict[str, Any] = {
        "node_id": NODE_ID,
        "agent_version": AGENT_VERSION,
        "python_version": sys.version,
        "target": target,
        "timestamp": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
    }

    # 1. Agent 自身のログ
    agent_logs = list(_LOG_BUFFER)[-lines:]
    if target in ("agent", "all"):
        res_data["agent_logs"] = agent_logs
        if target == "agent":
            res_data["logs"] = agent_logs
            res_data["log_count"] = len(agent_logs)
            return web.json_response(res_data)

    # 2. 各エンジンコンテナのログ
    engine_logs = {}
    for eng_name, eng_info in ENGINES.items():
        if target != "all" and target != eng_name:
            continue
        cname = eng_info.get("container_name")
        if not cname:
            continue

        if docker_api.is_available():
            running = docker_api.is_running(cname)
            if running:
                raw_logs = await asyncio.to_thread(docker_api.get_container_logs, cname, tail=lines)
                engine_logs[eng_name] = {
                    "container_name": cname,
                    "running": True,
                    "logs": raw_logs.splitlines() if isinstance(raw_logs, str) else []
                }
            else:
                engine_logs[eng_name] = {
                    "container_name": cname,
                    "running": False,
                    "logs": ["(Container is stopped or idle)"]
                }
        else:
            engine_logs[eng_name] = {
                "container_name": cname,
                "running": False,
                "logs": ["(Docker API not available)"]
            }

    if target in ENGINES:
        eng_res = engine_logs.get(target, {})
        res_data["logs"] = eng_res.get("logs", [])
        res_data["log_count"] = len(res_data["logs"])
        res_data["running"] = eng_res.get("running", False)
        return web.json_response(res_data)

    # target == "all"
    res_data["engines"] = engine_logs
    res_data["logs"] = agent_logs  # 後方互換性
    res_data["log_count"] = len(agent_logs)
    return web.json_response(res_data)


async def handle_health(request: web.Request) -> web.Response:
    """シンプルな生存確認エンドポイント (updating: 更新処理中か / Master のローリング更新完了判定に使用)"""
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    return web.json_response({
        "status": "ok",
        "node_id": NODE_ID,
        "agent_version": AGENT_VERSION,
        "manifest_version": read_local_manifest_version(),
        "updating": agent._update_lock.locked(),
        "started_at": AGENT_STARTED_AT,
    })


async def handle_restart(request: web.Request) -> web.Response:
    """稼働中の TTS エンジンコンテナと Agent コンテナ自身を再起動する (レスポンス返却後に実行)"""
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    if agent._update_lock.locked():
        return web.json_response({"success": False, "message": "アップデート実行中のため再起動できません。"}, status=409)
    running = [meta["container_name"] for meta in ENGINES.values() if is_container_running(meta["container_name"])]
    agent_container = os.getenv("AGENT_CONTAINER_NAME", "ttsworker-agent")

    async def _do_restart():
        async with agent._update_lock:
            await asyncio.sleep(1.0)
            for cname in running:
                logger.info(f"🔄 [Remote Restart] エンジンコンテナを再起動します: {cname}")
                code, out = await asyncio.to_thread(run_docker_cmd, "restart", "-t", "5", cname)
                if code != 0:
                    logger.warning(f"⚠️ [Remote Restart] {cname} の再起動に失敗 (code={code}): {str(out)[-300:]}")
            logger.info(f"🔄 [Remote Restart] Agent コンテナを再起動します: {agent_container}")
        # 自コンテナ再起動 (このプロセスはここで終了する)
        await asyncio.to_thread(run_docker_cmd, "restart", "-t", "5", agent_container)

    asyncio.create_task(_do_restart())
    return web.json_response({"success": True, "engines": running, "agent_container": agent_container,
                              "message": "エンジンとAgentの再起動を開始しました。"})


async def handle_diagnostics(request: web.Request) -> web.Response:
    """ノード内の詳細診断情報（コンテナマウント、モデルディレクトリ、コンテナ内ファイル）を返却"""
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    work_dir = resolve_work_dir()
    models_dir = resolve_agent_data_dir(work_dir, "coeiroink_models")

    # 1. ホスト側 models ディレクトリの調査 (高速)
    models_on_disk = []
    if os.path.exists(models_dir):
        try:
            for item in sorted(os.listdir(models_dir)):
                ipath = os.path.join(models_dir, item)
                if os.path.isdir(ipath):
                    has_metas = os.path.exists(os.path.join(ipath, "metas.json"))
                    models_on_disk.append({"folder": item, "has_metas": has_metas})
        except Exception as e:
            models_on_disk.append({"error": str(e)})

    # 2. コンテナの inspect
    ci_data = docker_api.inspect_container("ttsworker-coeiroink") or {}
    mounts = ci_data.get("Mounts", [])
    env = ci_data.get("Config", {}).get("Env", [])
    ag_data = docker_api.inspect_container("ttsworker-agent") or {}
    ag_mounts = ag_data.get("Mounts", [])

    # 3. コンテナ内でのコマンド実行 (オプショナル)
    out_ls_opt = "skipped"
    out_ls_spk = "skipped"
    out_find = "skipped"
    if request.query.get("exec", "0") in ("1", "true"):
        _, out_ls_opt = await asyncio.to_thread(docker_api.exec_cmd, "ttsworker-coeiroink", ["ls", "-la", "/opt/coeiroink"], timeout=5)
        _, out_ls_spk = await asyncio.to_thread(docker_api.exec_cmd, "ttsworker-coeiroink", ["sh", "-c", "ls -la /opt/coeiroink/*/speaker_info 2>&1 || true"], timeout=5)
        _, out_find = await asyncio.to_thread(docker_api.exec_cmd, "ttsworker-coeiroink", ["sh", "-c", "find /opt -name metas.json 2>&1 || true"], timeout=5)

    return web.json_response({
        "node_id": agent.node_id,
        "work_dir": work_dir,
        "host_work_dir": docker_api.get_host_work_dir(),
        "models_dir_path": models_dir,
        "models_dir_exists": os.path.exists(models_dir),
        "models_on_disk_count": len(models_on_disk),
        "models_on_disk": models_on_disk,
        "container_running": docker_api.is_running("ttsworker-coeiroink"),
        "container_mounts": mounts,
        "agent_mounts": ag_mounts,
        "container_env": [e for e in env if "TOKEN" not in e and "KEY" not in e],
        "container_ls_opt": out_ls_opt,
        "container_ls_speaker_info": out_ls_spk,
        "container_find_metas": out_find,
        "container_logs": await asyncio.to_thread(docker_api.get_container_logs, "ttsworker-coeiroink", tail=30)
    })


async def handle_sync_models(request: web.Request) -> web.Response:
    """手動またはMasterからモデル同期のみを即座に実行"""
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    work_dir = resolve_work_dir()
    clean_model = request.query.get("clean_model")
    if clean_model:
        # パストラバーサル防止 (CWE-22): 英数字識別子チェックおよび実在ディレクトリホワイトリスト照合
        if not re.match(r'^[a-zA-Z0-9_\-]+$', clean_model):
            return web.Response(text="Invalid clean_model identifier", status=400)
        models_base = Path(resolve_agent_data_dir(work_dir, "coeiroink_models")).resolve()
        if models_base.exists() and models_base.is_dir():
            valid_dirs = {p.name: p for p in models_base.iterdir() if p.is_dir()}
            if clean_model in valid_dirs:
                target_dir = valid_dirs[clean_model]
                await asyncio.to_thread(shutil.rmtree, target_dir, ignore_errors=True)
                logger.info(f"🗑️ 指定モデル '{clean_model}' をクリーン削除しました: {target_dir}")
    asyncio.create_task(agent.sync_coeiroink_models(work_dir))
    return web.json_response({"success": True, "message": f"COEIROINK モデル同期を開始しました (clean_model={clean_model})。"})


async def handle_fix_coeiroink(request: web.Request) -> web.Response:
    """COEIROINK のバインドマウント元を即時修復して再作成"""
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    res = await agent.fix_coeiroink_mount()
    return web.json_response(res)


async def handle_ram_promote(request: web.Request) -> web.Response:
    """指定モデルをRAMDiskへ昇格 (Pre-warm / ピン留め)"""
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    if not agent.ram_manager:
        return web.json_response({"success": False, "error": "RamManager not initialized"}, status=500)
    try:
        data = await request.json()
    except Exception:
        data = {}
    model = data.get("model") or request.query.get("model")
    pinned = bool(data.get("pinned", False))
    if not model:
        return web.json_response({"error": "model is required"}, status=400)
    if "coeiroink" in agent.engine_states:
        return web.json_response({"success": False, "model": model, "pinned": pinned, "reason": "turned_off"})
    if pinned:
        agent.ram_manager.pin_model(model)
    ok = await agent.ram_manager.promote_model(model)
    refusal = {} if ok else agent.ram_manager.get_promote_refusal(model)
    return web.json_response({"success": ok, "model": model, "pinned": pinned, **refusal})


async def handle_ram_status(request: web.Request) -> web.Response:
    """RAMDisk状態サマリーの取得"""
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    if not agent.ram_manager:
        return web.json_response({"success": False, "error": "RamManager not initialized"}, status=500)
    status = agent.ram_manager.get_status()
    return web.json_response(status)


async def handle_ram_demote(request: web.Request) -> web.Response:
    """指定モデルのRAMDisk解放"""
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    if not agent.ram_manager:
        return web.json_response({"success": False, "error": "RamManager not initialized"}, status=500)
    try:
        data = await request.json()
    except Exception:
        data = {}
    model = data.get("model") or request.query.get("model")
    force = bool(data.get("force", False))
    if not model:
        return web.json_response({"error": "model is required"}, status=400)
    ok = await agent.ram_manager.demote_model(model, force=force)
    return web.json_response({"success": ok, "model": model})


async def handle_ram_flush(request: web.Request) -> web.Response:
    """緊急全解放のトリガー"""
    agent: WorkerAgent = request.app[AGENT_APP_KEY]
    if not agent.ram_manager:
        return web.json_response({"success": False, "error": "RamManager not initialized"}, status=500)
    await agent.ram_manager.emergency_flush()
    return web.json_response({"success": True, "message": "Emergency flush triggered"})


_model_download_semaphore: Optional[asyncio.Semaphore] = None

def _get_model_download_semaphore() -> asyncio.Semaphore:
    global _model_download_semaphore
    if _model_download_semaphore is None:
        _model_download_semaphore = asyncio.Semaphore(2)
    return _model_download_semaphore


async def handle_model_download(request: web.Request) -> web.StreamResponse:
    """Master からの要請に応じて、Worker 保有の COEIROINK モデルを tar ストリームで高速配信 (項目⑲)"""
    model_name = request.match_info.get("model_name", "")
    clean_model_name = sanitize_filename(model_name)
    if not clean_model_name or not is_safe_identifier(clean_model_name):
        return web.Response(text="Invalid model name", status=400)

    work_dir = Path(resolve_work_dir())
    model_dir = Path(resolve_agent_data_dir(str(work_dir), "coeiroink_models")).resolve()
    agent = request.app.get("agent")
    if agent and getattr(agent, "ram_manager", None):
        model_dir = Path(agent.ram_manager.persistent_dir).resolve()

    if not model_dir.exists() or not model_dir.is_dir():
        return web.Response(text="Model directory not found", status=404)

    # ディスク上の実在ディレクトリ名と照合し Taint を完全に切断 (CWE-22 / CodeQL py/path-injection 対策)
    matched_dir_name: Optional[str] = None
    try:
        for entry in model_dir.iterdir():
            if entry.is_dir() and entry.name == clean_model_name:
                matched_dir_name = entry.name
                break
    except Exception as e:
        logger.error(f"Error scanning model directory: {e}")
        return web.Response(text="Error accessing model directory", status=500)

    if not matched_dir_name:
        return web.Response(text="Model not found", status=404)

    target_path = validate_safe_path(model_dir, matched_dir_name)
    if not target_path or not target_path.exists() or not target_path.is_dir() or not (target_path / "metas.json").exists():
        return web.Response(text="Model not found", status=404)

    safe_filename_header = sanitize_filename(matched_dir_name)
    response = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "application/x-tar",
            "Content-Disposition": f'attachment; filename="{safe_filename_header}.tar"',
        }
    )
    await response.prepare(request)

    sem = _get_model_download_semaphore()
    async with sem:
        if shutil.which("tar"):
            proc = await asyncio.create_subprocess_exec(
                "tar", "-cf", "-", "-C", str(model_dir), matched_dir_name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL
            )
            try:
                while True:
                    chunk = await proc.stdout.read(64 * 1024)
                    if not chunk:
                        break
                    await response.write(chunk)
                await proc.wait()
                await response.write_eof()
            except (ConnectionResetError, aiohttp.ClientConnectionResetError, asyncio.CancelledError) as disconn_err:
                logger.info(f"ℹ️ [ModelDownload] クライアント切断検知のためモデル配信を中断・クリーン終了しました: {matched_dir_name} ({disconn_err})")
            except Exception as stream_err:
                logger.warning(f"⚠️ [ModelDownload] モデル配信中にエラー発生: {matched_dir_name} ({stream_err})")
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                        await asyncio.shield(proc.wait())
                    except Exception:
                        pass
        else:
            import tempfile
            with tempfile.NamedTemporaryFile(prefix=MODEL_TAR_PREFIX, suffix=".tar", delete=False) as tf:
                tmp_tar = Path(tf.name)
            try:
                with tarfile.open(tmp_tar, "w") as tar:
                    tar.add(str(target_path), arcname=matched_dir_name)
                with open(tmp_tar, "rb") as f:
                    while True:
                        chunk = f.read(64 * 1024)
                        if not chunk:
                            break
                        await response.write(chunk)
                await response.write_eof()
            except (ConnectionResetError, aiohttp.ClientConnectionResetError, asyncio.CancelledError) as disconn_err:
                logger.info(f"ℹ️ [ModelDownload] クライアント切断検知のためモデル配信を中断・クリーン終了しました: {matched_dir_name} ({disconn_err})")
            except Exception as stream_err:
                logger.warning(f"⚠️ [ModelDownload] モデル配信中にエラー発生: {matched_dir_name} ({stream_err})")
            finally:
                if tmp_tar.exists():
                    try:
                        tmp_tar.unlink()
                    except Exception:
                        pass

    return response


AGENT_AUTH_EXEMPT_PATHS = ("/health",)


@web.middleware
async def agent_auth_middleware(request: web.Request, handler):
    """共有ワーカートークン設定時は /health 以外を X-Worker-Token (または Bearer) で認証する"""
    if WORKER_TOKEN and request.path not in AGENT_AUTH_EXEMPT_PATHS:
        auth = request.headers.get("Authorization", "")
        token = request.headers.get("X-Worker-Token") or (auth[7:].strip() if auth.startswith("Bearer ") else "")
        if not token or not hmac.compare_digest(token.strip(), WORKER_TOKEN):
            logger.warning(f"🚫 [AgentAuth] Rejected unauthenticated request to {request.path} from {request.remote}")
            return web.json_response({"error": "Unauthorized"}, status=401)
    return await handler(request)


def cleanup_stale_model_tars() -> int:
    """前回の起動時に、モデル転送の途中で終了して残った一時 tar (数 GB になることがある) を削除する"""
    import tempfile
    removed = 0
    for path in Path(tempfile.gettempdir()).glob(f"{MODEL_TAR_PREFIX}*.tar"):
        try:
            size = path.stat().st_size
            path.unlink()
            removed += 1
            logger.info(f"🧹 [ModelSync] 前回の転送で残った一時ファイルを削除しました: {path.name} ({size / 1024 / 1024:.1f} MB)")
        except OSError as e:
            logger.warning(f"⚠️ [ModelSync] 一時ファイルを削除できませんでした: {path.name} ({e})")
    return removed


async def main():
    cleanup_stale_model_tars()
    agent = WorkerAgent()
    agent.start_rsync_daemon()

    app = web.Application(middlewares=[agent_auth_middleware])
    app[AGENT_APP_KEY] = agent
    app.router.add_post("/engine/start", handle_engine_start)
    app.router.add_post("/engine/stop", handle_engine_stop)
    app.router.add_get("/status", handle_status)
    app.router.add_post("/update", handle_update)
    app.router.add_get("/health", handle_health)
    app.router.add_post("/restart", handle_restart)
    app.router.add_get("/logs", handle_logs)
    app.router.add_get("/diagnostics", handle_diagnostics)
    app.router.add_post("/models/sync", handle_sync_models)
    app.router.add_post("/engine/fix_coeiroink", handle_fix_coeiroink)
    app.router.add_post("/models/ram_promote", handle_ram_promote)
    app.router.add_get("/models/ram_status", handle_ram_status)
    app.router.add_post("/models/ram_demote", handle_ram_demote)
    app.router.add_post("/models/ram_flush", handle_ram_flush)
    app.router.add_get("/models/download/{model_name}", handle_model_download)
    app.router.add_get("/voice_clone/status", handle_voice_clone_status)
    app.router.add_post("/voice_clone/deploy", handle_voice_clone_deploy)
    app.router.add_post("/voice_clone/start", handle_voice_clone_start)
    app.router.add_post("/voice_clone/stop", handle_voice_clone_stop)
    app.router.add_get("/hayamimi/status", handle_hayamimi_status)
    app.router.add_post("/hayamimi/deploy", handle_hayamimi_deploy)
    app.router.add_post("/hayamimi/stop", handle_hayamimi_stop)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", AGENT_PORT)

    # ポートバインド (一時的なソケット競合やTIME_WAITに備えて自動リトライ)
    max_bind_retries = 10
    bind_retry_interval = 3.0
    for attempt in range(1, max_bind_retries + 1):
        try:
            await site.start()
            break
        except OSError as e:
            if getattr(e, "errno", None) == 98 or "address already in use" in str(e).lower():
                if attempt < max_bind_retries:
                    logger.warning(
                        f"⚠️ [PortConflict] ポート {AGENT_PORT} が既に使用されています "
                        f"(試行 {attempt}/{max_bind_retries})。{bind_retry_interval:.1f}秒後に再試行します... "
                        f"(ヒント: ホスト側で 'lsof -i :{AGENT_PORT}' または 'ss -tanp | grep {AGENT_PORT}' を確認してください)"
                    )
                    await asyncio.sleep(bind_retry_interval)
                    continue
                else:
                    logger.error(
                        f"❌ [PortConflict] ポート {AGENT_PORT} のバインドに {max_bind_retries} 回失敗しました。詳細: {e}"
                    )
            raise

    logger.info(f"🚀 Worker Agent API サーバー起動: http://0.0.0.0:{AGENT_PORT}  node_id={NODE_ID}")

    # 起動時シーケンス (1. 同一サブネットテスト ➔ 2. アップデートチェック ➔ 3. ローカルモデル同期) を開始
    asyncio.create_task(agent.startup_sequence())

    # 定常バックグラウンドループ開始 (heartbeat_loop / watchdog / monitoring)
    asyncio.create_task(agent.auto_idle_monitor())
    asyncio.create_task(agent.heartbeat_loop())
    asyncio.create_task(agent.engine_watchdog_loop())
    asyncio.create_task(agent.auto_version_check_loop())
    asyncio.create_task(agent.ensure_coeiroink_mount_healthy())
    # 起動時スタック保証 (欠落コンテナがあればComposeから自動復元)
    asyncio.create_task(agent.ensure_engine_stack_exists())

    # WAN/NAT越え WebSocket トンネルクライアント (MASTER_WS_URL 設定時)
    if MASTER_WS_URL:
        logger.info(f"🌐 [WS-Tunnel] Remote WAN/NAT-traversal mode enabled -> {MASTER_WS_URL}")
        asyncio.create_task(ws_client_loop(MASTER_WS_URL, WORKER_TOKEN, NODE_ID))

    # 永続待機
    while True:
        await asyncio.sleep(3600)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
