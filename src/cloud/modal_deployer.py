"""
Modal サーバーレス GPU 自動デプロイ / モデル差分同期 / Proxy Token ライフサイクル管理
- ~/.modal.toml を一切読み書きせず、一時 HOME + MODAL_TOKEN_ID/MODAL_TOKEN_SECRET 環境変数で完全隔離
- shell=False の asyncio.create_subprocess_exec(sys.executable, "-m", "modal", ...) のみ使用
- ログ・エラー出力からシークレット文字列 (ak-/as-/wk-/ws-) を必ずマスク
- Proxy Auth トークンの自動発行 (create --json) -> 環境許可 (allow <id> main) -> 撤去削除 (delete --yes)
"""

import asyncio
import json
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from src.cloud.modal_app_template import (
    MODAL_APP_TEMPLATE_SUMMARY,
    MODAL_APP_TEMPLATE_VERSION,
    build_modal_deploy_bundle,
    normalize_modal_engines,
    validate_modal_name,
)
from src.tts.modal_node import validate_modal_endpoint_url
from src.utils.security import is_safe_model_name, validate_safe_path

logger = logging.getLogger(__name__)

_SECRET_PATTERN_RE = re.compile(r"\b(?:ak|as|wk|ws)-[A-Za-z0-9_\-]{6,}\b")
_MODAL_URL_RE = re.compile(r"https://[a-z0-9][a-z0-9\-\.]*\.modal\.run")
_SAFE_PROXY_TOKEN_ID_RE = re.compile(r"^wk-[A-Za-z0-9_\-]{4,64}$")
_SAFE_TOKEN_FORMAT_RE = re.compile(r"^[A-Za-z0-9_\-\.]{8,160}$")
_MAX_LOG_BYTES = 8192


def sanitize_modal_output(
    text: str,
    secrets_to_mask: Sequence[str] = (),
    max_bytes: Optional[int] = _MAX_LOG_BYTES,
) -> str:
    """Modal CLI 出力からトークン・シークレットを完全マスクし、必要に応じて末尾 8KB に制限"""
    cleaned = str(text or "")
    for sec in secrets_to_mask:
        if sec and len(sec) >= 4:
            cleaned = cleaned.replace(sec, "[REDACTED]")
    cleaned = _SECRET_PATTERN_RE.sub("[REDACTED]", cleaned)
    if max_bytes is not None and len(cleaned) > max_bytes:
        cleaned = "...(先頭省略)...\n" + cleaned[-max_bytes:]
    return cleaned


def format_friendly_modal_error(raw_output: str) -> str:
    """Modal の英語エラーをユーザー向けの親切な日本語メッセージへ変換"""
    low = str(raw_output or "").lower()
    if "please add a payment method" in low or "payment method" in low:
        return (
            "Modal の支払い方法が未登録です。"
            "Modal の Settings → Billing で支払い方法を登録すると、毎月 $30 の無料クレジットで GPU を利用できます。"
        )
    if any(k in low for k in ("token missing", "invalid token", "unauthorized", "authentication failed", "401")):
        return "Modal API トークンが無効です。Token ID (ak-...) と Token Secret (as-...) を確認してください。"
    if "quota" in low or "billing limit" in low or "spend limit" in low:
        return "Modal アカウントの上限または無料枠を超過しました。Modal の Billing 設定を確認してください。"
    if "no module named 'modal'" in low or "no module named modal" in low:
        return "サーバーに modal パッケージが導入されていません。管理者にコンテナ更新を依頼してください。"
    return "Modal CLI の実行に失敗しました。詳細ログを確認してください。"


class ModalDeployer:
    """複数アカウント同時操作に安全な Modal デプロイ・管理エンジン"""

    def __init__(self) -> None:
        self._locks: Dict[str, asyncio.Lock] = {}

    def get_worker_lock(self, worker_id: str) -> asyncio.Lock:
        lock = self._locks.get(worker_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[worker_id] = lock
        return lock

    async def _run_modal_cli(
        self,
        args: List[str],
        token_id: str,
        token_secret: str,
        *,
        cwd: Optional[str] = None,
        timeout: float = 120.0,
    ) -> Tuple[int, str]:
        """完全隔離された一時 HOME + 環境変数のみで python -m modal を実行 (shell=False)"""
        tid = str(token_id or "").strip()
        tsec = str(token_secret or "").strip()
        if not _SAFE_TOKEN_FORMAT_RE.match(tid) or not _SAFE_TOKEN_FORMAT_RE.match(tsec):
            return 2, "Invalid Modal API token format."

        with tempfile.TemporaryDirectory(prefix="ttsbot-modal-env-") as iso_home:
            env = {
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "HOME": iso_home,
                "XDG_CONFIG_HOME": iso_home,
                "MODAL_TOKEN_ID": tid,
                "MODAL_TOKEN_SECRET": tsec,
                "MODAL_ENVIRONMENT": "main",
                "PYTHONUNBUFFERED": "1",
                "NO_COLOR": "1",
                "COLUMNS": "400",
            }
            if "PYTHONPATH" in os.environ:
                env["PYTHONPATH"] = os.environ["PYTHONPATH"]

            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "modal",
                *args,
                cwd=cwd,
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
                rc = int(proc.returncode or 0)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
                return 124, f"Modal CLI timed out after {timeout:.0f}s."
            except asyncio.CancelledError:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
                raise
            raw_text = (stdout_bytes or b"").decode("utf-8", errors="replace")
            return rc, sanitize_modal_output(
                raw_text,
                secrets_to_mask=(tid, tsec),
                max_bytes=None,
            )

    async def verify_credentials(self, token_id: str, token_secret: str) -> Dict[str, Any]:
        """Modal API トークンの接続テストを実施"""
        tid = str(token_id or "").strip()
        tsec = str(token_secret or "").strip()
        if not _SAFE_TOKEN_FORMAT_RE.match(tid) or not _SAFE_TOKEN_FORMAT_RE.match(tsec):
            return {"ok": False, "message": "Token ID / Token Secret の形式が不正です。"}

        rc, out = await self._run_modal_cli(["app", "list", "--json"], tid, tsec, timeout=45.0)
        if rc == 0:
            workspace = ""
            try:
                parsed = json.loads(out)
                if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                    workspace = str(parsed[0].get("Workspace") or parsed[0].get("workspace") or "")
            except Exception:
                pass
            return {
                "ok": True,
                "workspace": workspace,
                "message": "Modal アカウントへの接続に成功しました。",
            }
        safe_out = sanitize_modal_output(out, secrets_to_mask=(tid, tsec))
        return {
            "ok": False,
            "message": format_friendly_modal_error(safe_out),
            "detail": safe_out[-500:],
        }

    async def ensure_proxy_token(
        self,
        token_id: str,
        token_secret: str,
        worker_id: str,
        existing_proxy_token_id: str = "",
        existing_proxy_key: str = "",
        existing_proxy_secret: str = "",
    ) -> Dict[str, str]:
        """Proxy Auth トークンを作成し main 環境へのアクセスを許可する"""
        if (
            existing_proxy_token_id
            and _SAFE_PROXY_TOKEN_ID_RE.match(existing_proxy_token_id)
            and existing_proxy_key
            and existing_proxy_secret
        ):
            # 既存トークンの main 環境許可を再適用。失敗 = 別アカウントへ切り替えた等で無効なので発行し直す
            rc_existing, out_existing = await self._run_modal_cli(
                ["workspace", "proxy-tokens", "allow", existing_proxy_token_id, "main"],
                token_id,
                token_secret,
                timeout=30.0,
            )
            if rc_existing == 0:
                return {
                    "proxy_token_id": existing_proxy_token_id,
                    "proxy_key": existing_proxy_key,
                    "proxy_secret": existing_proxy_secret,
                }
            logger.warning(f"⚠️ [Modal] Existing proxy token is not usable, issuing a new one: {out_existing[-200:]}")

        short = re.sub(r"[^a-z0-9]", "", str(worker_id).lower())[-10:] or "worker"
        tok_name = f"ttsbot-{short}"
        # JSON 出力には wk-/ws- が含まれるため、_run_modal_cli ではなく生出力をパースして即マスクする
        tid = str(token_id or "").strip()
        tsec = str(token_secret or "").strip()
        if not _SAFE_TOKEN_FORMAT_RE.match(tid) or not _SAFE_TOKEN_FORMAT_RE.match(tsec):
            raise RuntimeError("Modal API トークンの形式が不正です。")

        with tempfile.TemporaryDirectory(prefix="ttsbot-modal-env-") as iso_home:
            env = {
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "HOME": iso_home,
                "XDG_CONFIG_HOME": iso_home,
                "MODAL_TOKEN_ID": tid,
                "MODAL_TOKEN_SECRET": tsec,
                "MODAL_ENVIRONMENT": "main",
                "PYTHONUNBUFFERED": "1",
                "NO_COLOR": "1",
                "COLUMNS": "400",
            }
            if "PYTHONPATH" in os.environ:
                env["PYTHONPATH"] = os.environ["PYTHONPATH"]
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "modal",
                "workspace",
                "proxy-tokens",
                "create",
                "--name",
                tok_name,
                "--json",
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=45.0)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
                raise RuntimeError("Proxy Auth トークン発行がタイムアウトしました。")
            except asyncio.CancelledError:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
                raise
            rc = int(proc.returncode or 0)
            raw_out = (stdout_bytes or b"").decode("utf-8", errors="replace")

        if rc != 0:
            safe_err = sanitize_modal_output(raw_out, secrets_to_mask=(tid, tsec))
            raise RuntimeError(f"Proxy Auth トークン発行失敗: {format_friendly_modal_error(safe_err)}")

        try:
            data = json.loads(raw_out)
        except Exception as e:
            raise RuntimeError(f"Proxy Auth トークン応答の JSON 解析に失敗しました: {e}")

        proxy_key = str(data.get("Modal-Key") or data.get("token_id") or "").strip()
        proxy_secret = str(data.get("Modal-Secret") or data.get("token_secret") or "").strip()
        if not _SAFE_PROXY_TOKEN_ID_RE.match(proxy_key) or not proxy_secret:
            raise RuntimeError("発行された Proxy Auth トークンに有効な Modal-Key / Modal-Secret が含まれていません。")

        rc_allow, out_allow = await self._run_modal_cli(
            ["workspace", "proxy-tokens", "allow", proxy_key, "main"],
            tid,
            tsec,
            timeout=30.0,
        )
        if rc_allow != 0:
            logger.warning(f"⚠️ [Modal] proxy-tokens allow failed for {proxy_key}: {out_allow}")
            # 使えないトークンを Modal 側に残さない
            await self.delete_proxy_token(tid, tsec, proxy_key)
            raise RuntimeError(f"Proxy Auth トークンの環境許可 (allow main) に失敗しました: {format_friendly_modal_error(out_allow)}")

        return {
            "proxy_token_id": proxy_key,
            "proxy_key": proxy_key,
            "proxy_secret": proxy_secret,
        }

    async def delete_proxy_token(self, token_id: str, token_secret: str, proxy_token_id: str) -> bool:
        """自動発行した Proxy Auth トークンを削除"""
        pid = str(proxy_token_id or "").strip()
        if not pid or not _SAFE_PROXY_TOKEN_ID_RE.match(pid):
            return False
        rc, out = await self._run_modal_cli(
            ["workspace", "proxy-tokens", "delete", pid, "--yes"],
            token_id,
            token_secret,
            timeout=30.0,
        )
        if rc != 0:
            logger.warning(f"⚠️ [Modal] Failed to delete proxy token {pid}: {out}")
            return False
        return True

    @staticmethod
    def select_coeiroink_models_to_sync(
        local_model_dir: Path,
        sync_mode: str = "all",
        pinned_models: Optional[Sequence[str]] = None,
    ) -> List[Tuple[str, Path]]:
        """同期対象の COEIROINK モデルディレクトリ (安全な名前検証済み) を列挙"""
        if not local_model_dir.exists() or not local_model_dir.is_dir():
            return []
        discovered: List[Tuple[str, Path]] = []
        for entry in sorted(local_model_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if not is_safe_model_name(entry.name):
                continue
            safe_path = validate_safe_path(local_model_dir, entry.name)
            if safe_path is None:
                continue
            discovered.append((entry.name, safe_path))

        if sync_mode != "pinned":
            return discovered

        pin_set = {str(p).strip().lower() for p in (pinned_models or []) if str(p).strip()}
        if not pin_set:
            # ピン留め未指定時は軽量同期として先頭 3 モデルのみ選択
            return discovered[:3]

        selected: List[Tuple[str, Path]] = []
        for name, path in discovered:
            n_low = name.lower()
            meta_uuid = ""
            meta_file = path / "metas.json"
            if meta_file.exists():
                try:
                    meta_uuid = str(json.loads(meta_file.read_text(encoding="utf-8")).get("speakerUuid", "")).lower()
                except Exception:
                    pass
            def _match_pin(p: str) -> bool:
                if p == n_low or p.startswith(f"{n_low}_"):
                    return True
                if not meta_uuid:
                    return False
                p_clean = p[3:] if p.startswith("ci_") else p
                p_head = p_clean.split("_", 1)[0]
                if p_clean == meta_uuid or p_head == meta_uuid:
                    return True
                # ci_<uuid8>_<styleId> 形式 (短縮 UUID 8 文字) の前方一致にも対応
                if len(p_head) >= 8 and meta_uuid.startswith(p_head):
                    return True
                return False

            if any(_match_pin(p) for p in pin_set):
                selected.append((name, path))
        return selected if selected else discovered[:3]

    @staticmethod
    def _extract_volume_entry_names(json_text: str) -> set:
        """modal volume ls --json の出力からエントリ名集合 (filename / Filename / name 両対応) を抽出"""
        names = set()
        try:
            ls_data = json.loads(json_text)
        except Exception:
            return names
        if not isinstance(ls_data, list):
            return names
        for item in ls_data:
            raw_name = (
                (item or {}).get("filename")
                or (item or {}).get("Filename")
                or (item or {}).get("name")
                or ""
            )
            cleaned = str(raw_name).strip("/")
            if cleaned:
                names.add(cleaned.rsplit("/", 1)[-1])
        return names

    async def sync_coeiroink_models(
        self,
        token_id: str,
        token_secret: str,
        volume_name: str,
        sync_mode: str,
        local_model_dir: Path,
        pinned_models: Optional[Sequence[str]] = None,
        known_synced_models: Optional[Sequence[str]] = None,
        progress_cb: Optional[Callable[[str], Awaitable[None]]] = None,
        on_model_synced: Optional[Callable[[List[str]], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        """COEIROINK モデルを Modal Volume へ差分同期 (逐次保存・途中再開・--force 修復対応)"""
        safe_vol = validate_modal_name(volume_name, "volume_name")
        logs: List[str] = []

        async def _log(msg: str) -> None:
            logs.append(msg)
            if progress_cb is not None:
                await progress_cb(msg)

        rc_create, out_create = await self._run_modal_cli(["volume", "create", safe_vol], token_id, token_secret, timeout=45.0)
        if rc_create != 0 and "already exists" not in out_create.lower():
            detail = sanitize_modal_output(out_create, secrets_to_mask=(token_id, token_secret))[-500:]
            raise RuntimeError(f"Modal Volume 作成に失敗しました: {format_friendly_modal_error(out_create)}\n{detail}")

        existing_names = set()
        rc_ls, out_ls = await self._run_modal_cli(["volume", "ls", safe_vol, "/", "--json"], token_id, token_secret, timeout=45.0)
        if rc_ls == 0:
            existing_names = self._extract_volume_entry_names(out_ls)

        known_synced = {str(m).strip() for m in (known_synced_models or []) if str(m).strip()}
        synced_set = set(known_synced & existing_names)

        targets = self.select_coeiroink_models_to_sync(local_model_dir, sync_mode=sync_mode, pinned_models=pinned_models)
        total = len(targets)
        uploaded: List[str] = []
        skipped: List[str] = []

        for idx, (model_name, model_path) in enumerate(targets, start=1):
            if model_name in existing_names:
                if model_name in known_synced:
                    skipped.append(model_name)
                    synced_set.add(model_name)
                    continue
                # 前回途中中断等で DB に未記録の既存ディレクトリは metas.json + model の存在を検証
                rc_sub, out_sub = await self._run_modal_cli(
                    ["volume", "ls", safe_vol, f"/{model_name}", "--json"],
                    token_id,
                    token_secret,
                    timeout=45.0,
                )
                sub_entries = self._extract_volume_entry_names(out_sub) if rc_sub == 0 else set()
                if "metas.json" in sub_entries and "model" in sub_entries:
                    skipped.append(model_name)
                    synced_set.add(model_name)
                    if on_model_synced is not None:
                        await on_model_synced(sorted(synced_set))
                    await _log(f"既存モデル確認済みスキップ ([{idx}/{total}]): {model_name}")
                    continue
                await _log(f"COEIROINK モデル不完全のため再同期 ([{idx}/{total}]): {model_name}")
            else:
                await _log(f"COEIROINK モデル同期中 ([{idx}/{total}]): {model_name}")

            rc_put, out_put = await self._run_modal_cli(
                ["volume", "put", "--force", safe_vol, str(model_path), f"/{model_name}"],
                token_id,
                token_secret,
                timeout=600.0,
            )
            if rc_put != 0:
                detail = sanitize_modal_output(out_put, secrets_to_mask=(token_id, token_secret))[-500:]
                raise RuntimeError(
                    f"モデル '{model_name}' の同期に失敗しました: {format_friendly_modal_error(out_put)}\n{detail}"
                )
            uploaded.append(model_name)
            synced_set.add(model_name)
            if on_model_synced is not None:
                await on_model_synced(sorted(synced_set))

        synced_names = sorted(synced_set)
        await _log(f"モデル差分同期完了 (新規転送: {len(uploaded)}件 / 既存スキップ: {len(skipped)}件 / 合計: {len(synced_names)}件)")
        return {
            "synced_models": synced_names,
            "uploaded": uploaded,
            "skipped": skipped,
            "log": "\n".join(logs),
        }

    async def resolve_endpoint_url(
        self,
        token_id: str,
        token_secret: str,
        app_name: str,
        timeout: float = 45.0,
    ) -> str:
        """Modal SDK 経由でデプロイ済み TTSBotModalNode.api の完全な .modal.run URL を取得する (80桁切り詰め回避)"""
        safe_app = validate_modal_name(app_name, "app_name")
        tid = str(token_id or "").strip()
        tsec = str(token_secret or "").strip()
        if not _SAFE_TOKEN_FORMAT_RE.match(tid) or not _SAFE_TOKEN_FORMAT_RE.match(tsec):
            raise RuntimeError("Invalid Modal API token format.")

        script = (
            "import sys, modal\n"
            "cls = modal.Cls.from_name(sys.argv[1], 'TTSBotModalNode')\n"
            "print(cls().api.get_web_url() or '')\n"
        )
        with tempfile.TemporaryDirectory(prefix="ttsbot-modal-env-") as iso_home:
            env = {
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "HOME": iso_home,
                "XDG_CONFIG_HOME": iso_home,
                "MODAL_TOKEN_ID": tid,
                "MODAL_TOKEN_SECRET": tsec,
                "MODAL_ENVIRONMENT": "main",
                "PYTHONUNBUFFERED": "1",
                "NO_COLOR": "1",
            }
            if "PYTHONPATH" in os.environ:
                env["PYTHONPATH"] = os.environ["PYTHONPATH"]
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                script,
                safe_app,
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
                rc = int(proc.returncode or 0)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
                return ""
            except asyncio.CancelledError:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
                raise
        if rc != 0:
            err = sanitize_modal_output((stderr_bytes or b"").decode("utf-8", errors="replace"), secrets_to_mask=(tid, tsec))
            logger.warning(f"⚠️ [Modal] resolve_endpoint_url failed for '{safe_app}': {err[:200]}")
            return ""
        candidate = (stdout_bytes or b"").decode("utf-8", errors="replace").strip().splitlines()
        for line in reversed(candidate):
            url = line.strip().rstrip("/")
            if validate_modal_endpoint_url(url):
                return url
        return ""

    async def deploy_worker(
        self,
        worker_record: Dict[str, Any],
        pinned_models: Optional[Sequence[str]] = None,
        log_cb: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        """選択エンジンの相乗り Modal アプリをビルド・デプロイし、検証済みエンドポイント URL を返却"""
        token_id = str(worker_record.get("token_id") or "")
        token_secret = str(worker_record.get("token_secret") or "")
        app_name = validate_modal_name(str(worker_record.get("app_name") or ""), "app_name")
        app_kind = str(worker_record.get("app_kind") or "tts").strip().lower()
        gpu_type = str(worker_record.get("gpu_type") or "T4").upper()
        scaledown = int(worker_record.get("scaledown_seconds") or 90)
        max_c = int(worker_record.get("max_containers") or 1)

        if app_kind == "voice_clone":
            if not bool(worker_record.get("is_admin_worker", False)):
                raise PermissionError("VoiceClone Modal deployment is restricted to admin workers.")
            from src.cloud.voice_clone_modal_template import (
                VOICE_CLONE_MODAL_TEMPLATE_VERSION,
                build_voice_clone_modal_bundle,
            )
            bundle = build_voice_clone_modal_bundle(
                app_name=app_name,
                gpu_type=gpu_type,
                scaledown_seconds=scaledown,
                max_containers=max_c,
                image_ref=str(worker_record.get("voice_clone_image") or "madpiero/ttsbot-voice-clone:cu124-v1.0.1"),
            )
            tpl_ver = VOICE_CLONE_MODAL_TEMPLATE_VERSION
            if log_cb is not None:
                await log_cb(
                    f"VoiceClone 専用 Modal アプリデプロイ開始: template=v{tpl_ver}, app={app_name}, gpu={gpu_type} (Volumeなし・ゼロ永続)"
                )
        else:
            volume_name = validate_modal_name(str(worker_record.get("volume_name") or ""), "volume_name")
            engines = normalize_modal_engines(worker_record.get("engines"))
            bundle = build_modal_deploy_bundle(
                app_name=app_name,
                volume_name=volume_name,
                engines=engines,
                gpu_type=gpu_type,
                scaledown_seconds=scaledown,
                max_containers=max_c,
                pinned_coeiroink_models=pinned_models,
                synced_models=worker_record.get("synced_models"),
            )
            tpl_ver = MODAL_APP_TEMPLATE_VERSION
            if log_cb is not None:
                pin_info = f", nvme_pins={len(pinned_models)}" if ("coeiroink" in engines and pinned_models) else ""
                await log_cb(
                    f"Modal アプリデプロイ開始: template=v{tpl_ver} ({MODAL_APP_TEMPLATE_SUMMARY}), "
                    f"app={app_name}, gpu={gpu_type}, engines={','.join(engines)}{pin_info}"
                )

        with tempfile.TemporaryDirectory(prefix="ttsbot-modal-deploy-") as deploy_dir:
            for fname, content in bundle.items():
                # ファイル名は固定テンプレート生成キー ("modal_app.py" / "Dockerfile") のみ
                if fname not in ("modal_app.py", "Dockerfile"):
                    continue
                Path(deploy_dir, fname).write_text(content, encoding="utf-8")

            rc, out = await self._run_modal_cli(
                ["deploy", "modal_app.py"],
                token_id,
                token_secret,
                cwd=deploy_dir,
                timeout=900.0,
            )

        safe_out = sanitize_modal_output(out, secrets_to_mask=(token_id, token_secret))
        if rc != 0:
            friendly = format_friendly_modal_error(safe_out)
            raise RuntimeError(f"{friendly}\n{safe_out[-1200:]}")

        endpoint_url = ""
        for match in _MODAL_URL_RE.findall(out):
            cand = match.rstrip("/")
            if validate_modal_endpoint_url(cand):
                endpoint_url = cand
                break
        if not endpoint_url:
            # Rich 出力の桁切り詰め等で CLI ログから取れなかった場合は SDK 経由で完全 URL を取得
            endpoint_url = await self.resolve_endpoint_url(token_id, token_secret, app_name)
        if not endpoint_url:
            raise RuntimeError(f"デプロイは完了しましたが、有効な .modal.run エンドポイント URL を検出できませんでした。\n{safe_out[-1000:]}")

        if log_cb is not None:
            await log_cb(f"Modal デプロイ成功 (template=v{MODAL_APP_TEMPLATE_VERSION}): {endpoint_url}")

        return {
            "endpoint_url": endpoint_url,
            "template_version": MODAL_APP_TEMPLATE_VERSION,
            "log": safe_out,
        }

    async def stop_worker(self, token_id: str, token_secret: str, app_name: str) -> Tuple[bool, str]:
        """Modal アプリを停止 (非対話環境必須の --yes 付き)"""
        safe_app = validate_modal_name(app_name, "app_name")
        rc, out = await self._run_modal_cli(["app", "stop", safe_app, "--yes"], token_id, token_secret, timeout=60.0)
        safe_out = sanitize_modal_output(out, secrets_to_mask=(token_id, token_secret))
        if rc == 0:
            return True, safe_out
        if any(m in safe_out.lower() for m in ("not found", "already stopped", "could not find", "no app with")):
            return True, safe_out
        return False, format_friendly_modal_error(safe_out)

    async def fetch_billing_summary(
        self,
        token_id: str,
        token_secret: str,
        year_month: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Modal 公式 `billing summary --json` からワークスペースの実消費・請求サマリーを取得"""
        args = ["billing", "summary"]
        if year_month:
            ym = str(year_month).strip()
            if not re.match(r"^\d{4}-\d{2}$", ym):
                raise ValueError(f"不正な year_month 形式: {year_month!r}")
            args.extend(["--for", ym])
        args.append("--json")

        rc, out = await self._run_modal_cli(args, token_id, token_secret, timeout=45.0)
        if rc != 0:
            detail = sanitize_modal_output(out, secrets_to_mask=(token_id, token_secret))[-400:]
            raise RuntimeError(f"Modal 請求サマリー取得失敗: {format_friendly_modal_error(out)}\n{detail}")
        try:
            data = json.loads(out)
        except Exception as e:
            raise RuntimeError(f"Modal 請求サマリー応答の JSON 解析に失敗しました: {e}")

        def _to_float(val: Any) -> float:
            try:
                return float(val)
            except (TypeError, ValueError):
                return 0.0

        adjustments = data.get("adjustments") if isinstance(data.get("adjustments"), dict) else {}
        breakdown = data.get("metered_cost_breakdown") if isinstance(data.get("metered_cost_breakdown"), dict) else {}
        return {
            "metered_cost_usd": max(0.0, _to_float(data.get("metered_cost"))),
            "billed_cost_usd": max(0.0, _to_float(data.get("billed_cost"))),
            "credits_usd": abs(_to_float(adjustments.get("credits"))),
            "breakdown": {str(k): _to_float(v) for k, v in breakdown.items()},
        }

    async def teardown_worker(self, worker_record: Dict[str, Any]) -> Dict[str, Any]:
        """完全撤去: アプリ停止 + 自動発行 Proxy Auth トークン削除"""
        token_id = str(worker_record.get("token_id") or "")
        token_secret = str(worker_record.get("token_secret") or "")
        app_name = str(worker_record.get("app_name") or "")
        proxy_token_id = str(worker_record.get("proxy_token_id") or "")

        result = {"app_stopped": False, "proxy_deleted": False, "warnings": []}
        if token_id and token_secret and app_name:
            try:
                ok, msg = await self.stop_worker(token_id, token_secret, app_name)
                result["app_stopped"] = ok
                if not ok:
                    result["warnings"].append(f"アプリ停止失敗: {msg}")
            except Exception as e:
                result["warnings"].append(f"アプリ停止例外: {e}")

        if token_id and token_secret and proxy_token_id:
            try:
                deleted = await self.delete_proxy_token(token_id, token_secret, proxy_token_id)
                result["proxy_deleted"] = deleted
                if not deleted:
                    result["warnings"].append("Proxy Auth トークン削除失敗 (手動確認推奨)")
            except Exception as e:
                result["warnings"].append(f"Proxy Auth トークン削除例外: {e}")
        return result
