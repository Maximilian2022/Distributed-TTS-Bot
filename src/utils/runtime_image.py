"""
Docker イメージ (Python ランタイム・依存ライブラリ) の識別と、HA Standby Slave のイメージ自動追従用ヘルパー。

ソースコード (/app/src) は Master から自動同期されるが、Python 本体やライブラリはイメージに焼き込まれているため、
Slave は Master と同じイメージを取得し直さない限り古いランタイムのまま残る。
イメージ構築時に Dockerfile と requirements.txt / requirements-optional.txt から「ランタイム指紋」を計算して /app/.runtime_fingerprint に保存し、
Master と Slave で指紋を比べてイメージの更新要否を判定する。
"""
import functools
import os
import re
import shlex
import socket
import sys
from typing import Optional

RUNTIME_FINGERPRINT_PATH = os.getenv("TTSBOT_RUNTIME_FINGERPRINT_PATH", "/app/.runtime_fingerprint")

# Slave イメージ更新ヘルパーが結果を書き込むファイル (Slave の data ディレクトリ直下)
IMAGE_UPDATE_RESULT_NAME = "ha_image_update_result.json"


def read_runtime_fingerprint(path: Optional[str] = None) -> str:
    """このコンテナのイメージに焼き込まれたランタイム指紋 (無ければ空文字 = 指紋導入前の旧イメージ)"""
    try:
        with open(path or RUNTIME_FINGERPRINT_PATH, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


@functools.cache
def current_runtime_fingerprint() -> str:
    """このプロセスが動いているイメージの指紋 (イメージは稼働中に変わらないためキャッシュする)"""
    return read_runtime_fingerprint()


def own_container_ref(mountinfo_path: str = "/proc/self/mountinfo") -> str:
    """Docker API で自分のコンテナを引くための ID。

    ホスト名は、作り直しのときに以前のコンテナの値が引き継がれ、ID と一致しないことがある。
    そのため Docker が /etc/hostname などに割り当てたファイルのパスから ID を読み、読めないときだけホスト名を返す。
    """
    try:
        with open(mountinfo_path, encoding="utf-8", errors="replace") as f:
            found = re.search(r"/containers/([0-9a-f]{64})/\S+ /etc/(?:hostname|hosts|resolv\.conf) ", f.read())
        if found:
            return found.group(1)
    except OSError:
        pass
    return socket.gethostname()


def python_version_str() -> str:
    return sys.version.split()[0]


def is_posix_host_path(path: str) -> bool:
    """ヘルパーコンテナへ同じパスでマウントできる Linux ホストの絶対パスか (Windows の C:\\... は対象外)"""
    return bool(path) and path.startswith("/") and "\\" not in path and path not in ("/", "/work") and not path.startswith("/work/")


def build_slave_image_update_script(
    image: str,
    expected_fingerprint: str,
    project: str,
    work_dir: str,
    config_files: str,
    app_service: str = "app",
    watchdog_service: str = "standby-watchdog",
) -> str:
    """docker:cli ヘルパーコンテナで実行する Slave イメージ更新スクリプト (POSIX sh)。

    1. イメージを pull し、中の指紋が Master と一致するか確認 (Docker Hub 側の更新待ちなら何も変えずに終了)
    2. 待機中 (停止中) の app コンテナを、起動せずに新しいイメージで作り直す (稼働中なら中止)
    3. 最後に watchdog 自身を新しいイメージで作り直し、使われなくなった更新前のイメージを削除する
    結果は <work_dir>/data/ha_image_update_result.json に書き込み、作り直された watchdog が読んでログに出す。
    """
    q = shlex.quote
    file_args = " ".join(f"-f {q(f)}" for f in config_files.split(",") if f.strip())
    compose = f"docker compose -p {q(project)} --project-directory {q(work_dir)} {file_args}"
    result_path = f"{work_dir.rstrip('/')}/data/{IMAGE_UPDATE_RESULT_NAME}"
    return "\n".join([
        "set -u",
        f"IMAGE={q(image)}",
        f"EXPECTED={q(expected_fingerprint)}",
        f"RESULT={q(result_path)}",
        'result() { printf \'{"status":"%s","fingerprint":"%s","detail":"%s","ts":%s}\\n\' "$1" "$EXPECTED" "$2" "$(date +%s)" > "$RESULT.tmp" && mv "$RESULT.tmp" "$RESULT"; }',
        *[f'[ -f {q(f.strip())} ] || {{ result compose_file_missing "compose file not found"; exit 7; }}' for f in config_files.split(",") if f.strip()],
        'OLD_ID=$(docker image inspect -f "{{.Id}}" "$IMAGE" 2>/dev/null || true)',
        'docker pull "$IMAGE" >/dev/null 2>&1 || { result pull_failed "docker pull failed"; exit 1; }',
        'GOT=$(docker run --rm --entrypoint cat "$IMAGE" /app/.runtime_fingerprint 2>/dev/null | tr -d \'\\r\\n \')',
        '[ "$GOT" = "$EXPECTED" ] || { result image_mismatch "pulled image fingerprint: ${GOT:-none}"; exit 3; }',
        f'RUNNING=$(docker ps -q --filter label=com.docker.compose.project={q(project)} --filter label=com.docker.compose.service={q(app_service)})',
        '[ -z "$RUNNING" ] || { result skipped_active "app container is running"; exit 4; }',
        f'{compose} --profile active up --no-start --no-deps --force-recreate {q(app_service)} >/dev/null 2>&1 || {{ result app_recreate_failed "compose up --no-start app failed"; exit 5; }}',
        'result ok "image updated"',
        f'{compose} up -d --no-deps --force-recreate {q(watchdog_service)} >/dev/null 2>&1 || {{ result watchdog_recreate_failed "compose up watchdog failed"; exit 6; }}',
        # 更新前のイメージだけを削除 (他プロジェクトの不要イメージには触れない。使用中のコンテナが残っていれば Docker が削除を拒否する)
        'NEW_ID=$(docker image inspect -f "{{.Id}}" "$IMAGE" 2>/dev/null || true)',
        'if [ -n "$OLD_ID" ] && [ "$OLD_ID" != "$NEW_ID" ]; then docker image rm "$OLD_ID" >/dev/null 2>&1 || true; fi',
    ])
