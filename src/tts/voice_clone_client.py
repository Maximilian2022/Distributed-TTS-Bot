"""ボイスクローン推論エンジン・分散プール＆クライアント (Phase 3a / 3b 対応)。

特徴:
- `pykakasi` (GPL-3.0) および `spacy-pkuseg` に依存せず、SudachiPy + NFKD で日本語前処理を実施。
- 単一 `Semaphore(1)` をエンジン別 `VoiceCloneEnginePool` へ拡張し、複数 LAN GPU の並列負荷分散を実現。
- 選択優先順位: LAN GPU → Modal 専用 App（owner がクラウド同意済み & 管理者 Worker 限定）→ LAN CPU（40字以内・実験）。
- 同じ種類の中では「待ち件数 × 実測の合成時間」が最も短いエンジンを選ぶ。1 文は分割せず 1 台で合成する。
- 応答が普段より大幅に遅いときは、次の LAN エンジンにも同じ文を送り、先に完成した音声を使う。
- 定期連絡が途絶えた Worker は候補から外す。HTTP 429 は即座に次エンジンへ切替、5xx / 接続障害は指数バックオフで隔離。
- 使われそうな声は、`prewarm_reference` で各 Irodori エンジンへ先に読み込ませる。
- VC が無人の間は Worker Agent がコンテナを止める。声を使う人が入室したときと、合成を頼まれたときに起動する。
- 参照音声はメモリ復号して都度送信し、推論前後で `epoch` / `share_epoch` を厳密検証する。
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import logging
import re
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import aiohttp

from src.cache_manager import validate_wav_bytes
from src.tts.emotion import CURRENT_MOOD, apply_mood
from src.tts.laugh import CURRENT_LAUGH_PLAN, LAUGH_SOURCE_TYPE, render_laugh_marks
from src.tts.node_pool import voice_clone_host_busy_context
from src.tts.style_marks import apply_styles, has_style_mark, strip_style_marks
from src.utils.async_task import safe_create_task
from src.utils.text_cleaner import get_sudachi_tokenizer
from src.utils.voice_clone_composite import append_laugh_clips
from src.utils.voice_clone_crypto import VoiceCloneCrypto
from src.utils.voice_clone_storage import load_encrypted_audio_blob
from src.utils.worker_auth import agent_auth_headers

logger = logging.getLogger(__name__)

# 正規表現事前コンパイル (ホットパス保護)
_RE_HAS_KANJI = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF々]")
_RE_HAS_ASCII_ALPHA = re.compile(r"[A-Za-z]")
_RE_HAS_DIGIT = re.compile(r"[0-9０-９]")
_RE_TRAILING_PUNCT = re.compile(r"([、。！？!?,]+)\s*$")
_RE_KATAKANA_ONLY = re.compile(r"^[ァ-ヶー・]+$")
_TRAILING_W_PUNCT = frozenset("、。！？!?,.")
_RE_MULTI_SPACE = re.compile(r"\s{2,}")
_RE_TAG_BRACKETS = re.compile(r"[\[\]<>]")
_LAUGH_MARK = "\ue100"  # 笑い声の位置を示す内部用の私用領域文字
_ENGINE_MAX_TEXT_LEN = 300
_ENGINE_MODEL_TTL_SEC = 300.0
_MANUAL_NODE_ID = "manual_default"

# 発言ごとに、合成を担当したマシン名を受け取る辞書 (同時に進むほかの発言と混ざらないようにする)
CURRENT_CLONE_ENGINE: contextvars.ContextVar[Optional[Dict[str, str]]] = contextvars.ContextVar(
    "voice_clone_engine", default=None
)


def _strip_trailing_laugh_w(text: str) -> str:
    """末尾の笑い表現 (w/ｗ) を線形時間 O(n) で除去する (英単語末尾は保持)。"""
    s = text.rstrip()
    if not s:
        return ""
    end = len(s)
    i = end
    while i > 0 and s[i - 1] in ("w", "ｗ"):
        i -= 1
    if i == end:
        return s
    if i == 0:
        return ""
    prev = s[i - 1]
    if prev.isspace() or prev in _TRAILING_W_PUNCT:
        return s[: i - 1].rstrip()
    if ord(prev) > 0x7F:
        return s[:i].rstrip()
    return s

CPU_EXPERIMENT_MAX_CHARS = 40
_ENGINE_BACKOFF_STEPS = (25.0, 60.0, 180.0, 600.0)
_HEARTBEAT_STALE_SEC = 90.0  # Worker の定期連絡は 25 秒間隔
_REMEASURE_AFTER_SEC = 60.0  # しばらく使っていないエンジンは、過去の最速値で評価して再び試す
_LAN_CONNECT_TIMEOUT_SEC = 3.0
_HEDGE_MIN_SEC = 1.0
_HEDGE_COLD_MIN_SEC = 3.0  # 初めて使う声は、エンジン側の読み込みに時間がかかる
_HEDGE_MAX_SEC = 10.0
_HEDGE_FACTOR = 3.0
_AGENT_PORT = 50030
_WAKE_READY_TIMEOUT_SEC = 300.0  # コンテナの起動から準備完了まで。CPU では 2 分ほどかかる
_WAKE_POLL_SEC = 2.0
_WAKE_RETRY_SEC = 120.0  # 起動できなかったエンジンを、次に試すまでの間隔
_MAX_WARM_REFS = 32  # エンジン側の参照音声キャッシュと同じ件数
_PREWARM_TEXTS = ("はい", "今日の夜、何時から始める？")


def _katakana_to_hiragana(text: str) -> str:
    out = []
    for ch in text:
        code = ord(ch)
        if 0x30A1 <= code <= 0x30F6:
            out.append(chr(code - 0x60))
        else:
            out.append(ch)
    return "".join(out)


def _normalize_with_sudachi(text: str) -> str:
    """SudachiPy タプル戻り値 `(tokenizer, split_mode)` を安全に展開して漢字・数字をかな変換する。"""
    raw_tok = get_sudachi_tokenizer()
    if isinstance(raw_tok, tuple):
        tokenizer = raw_tok[0] if len(raw_tok) >= 1 else None
        split_mode = raw_tok[1] if len(raw_tok) >= 2 else None
    else:
        tokenizer = raw_tok
        split_mode = None
    if tokenizer is None:
        return text

    try:
        if split_mode is None:
            from sudachipy import SplitMode

            split_mode = SplitMode.C
        morphemes = tokenizer.tokenize(text, split_mode)
        parts: List[str] = []
        for m in morphemes:
            surface = m.surface()
            if not surface:
                continue
            if _RE_KATAKANA_ONLY.match(surface):
                parts.append(surface)
            elif _RE_HAS_KANJI.search(surface) or _RE_HAS_DIGIT.search(surface):
                reading = m.reading_form() or ""
                if reading and reading != "*" and reading != "キゴウ":
                    parts.append(_katakana_to_hiragana(reading))
                else:
                    parts.append(surface)
            else:
                parts.append(surface)
        return "".join(parts)
    except Exception as e:
        logger.warning(f"[VoiceClone] Sudachi normalization failed; keeping text as-is: {e}")
        return text


def normalize_for_chatterbox_ja(text: str) -> str:
    """Chatterbox Multilingual 日本語向け前処理 (Mecari 優先 + SudachiPy フォールバック + NFKD)。"""
    cleaned = strip_style_marks(str(text or "").strip())
    if not cleaned:
        return ""
    cleaned = _strip_trailing_laugh_w(cleaned).strip()
    if not cleaned:
        return ""

    joined = cleaned
    needs_kanji_or_digit = bool(_RE_HAS_KANJI.search(cleaned) or _RE_HAS_DIGIT.search(cleaned))
    has_ascii_alpha = bool(_RE_HAS_ASCII_ALPHA.search(cleaned))

    # 1. 第 1 優先: Mecari ハイブリッド解析 (英字を含まない漢字・数字混在文は文脈依存の読み・長音が最良)
    if needs_kanji_or_digit and not has_ascii_alpha:
        try:
            from src.utils.mecari_bridge import analyze_hybrid

            h_res = analyze_hybrid(cleaned)
            phrases = getattr(h_res, "phrases", None) if h_res is not None else None
            if phrases:
                out_parts: List[str] = []
                for p in phrases:
                    src_txt = str(p.get("text") or "")
                    pron = str(p.get("pron_hira") or src_txt).strip()
                    if not pron:
                        continue
                    m_punc = _RE_TRAILING_PUNCT.search(src_txt)
                    if m_punc and not _RE_TRAILING_PUNCT.search(pron):
                        pron += m_punc.group(1)
                    out_parts.append(pron)
                if out_parts:
                    joined = "".join(out_parts)
        except Exception as e:
            logger.warning(f"[VoiceClone] Mecari normalization fallback to SudachiPy: {e}")
            joined = cleaned

    # 2. 第 2 優先: SudachiPy (英字混在文・Mecari 未使用/失敗・漢字残存時)
    if _RE_HAS_KANJI.search(joined) or (needs_kanji_or_digit and joined == cleaned):
        joined = _normalize_with_sudachi(joined)

    out = _RE_MULTI_SPACE.sub(" ", unicodedata.normalize("NFKD", joined)).strip()
    if _RE_HAS_KANJI.search(out):
        logger.warning(f"[VoiceClone] Kanji remained after normalization: {out!r} (src={cleaned!r})")
    return out


def prepare_raw_text_ja(text: str) -> str:
    """漢字かな混じり文を直接読むエンジン (Irodori-TTS) 向けの原文整形。

    `[...]` / `<...>` は演技指示タグとして解釈されるため、発言内の括弧は記号だけ取り除く。
    `CURRENT_LAUGH_PLAN` があれば「笑」「w」を笑い声のタグに置き換え、`CURRENT_MOOD` の話し方タグを付ける。
    「（小声）」などの印があるときは、自動の話し方より印を優先する。
    """
    plan = CURRENT_LAUGH_PLAN.get()
    marked = render_laugh_marks(str(text or "").replace(_LAUGH_MARK, "").strip(), plan, _LAUGH_MARK)
    cleaned = _RE_MULTI_SPACE.sub(" ", _RE_TAG_BRACKETS.sub(" ", _strip_trailing_laugh_w(marked))).strip()
    result = cleaned
    if plan is not None and _LAUGH_MARK in cleaned:
        tagged = cleaned.replace(_LAUGH_MARK, plan.tag)
        # エンジンの文字数上限を超える場合は、本文を優先して笑い声を諦める
        result = tagged if len(tagged) <= _ENGINE_MAX_TEXT_LEN else cleaned.replace(_LAUGH_MARK, "").strip()
    if has_style_mark(result) and (styled := apply_styles(result, _ENGINE_MAX_TEXT_LEN)) != result:
        return styled
    return apply_mood(result, CURRENT_MOOD.get(), _ENGINE_MAX_TEXT_LEN)


def has_laugh_tag(prepared_text: str) -> bool:
    """`prepare_raw_text_ja` の結果に笑いのタグが入っているか (発言内の `[` は除去済み)。"""
    plan = CURRENT_LAUGH_PLAN.get()
    return plan is not None and plan.tag in prepared_text


VOICE_CLONE_STARTING_MESSAGE = "声を合成するエンジンを起動しています。1〜2 分ほどたってから、もう一度お試しください。"


class VoiceCloneStartingError(RuntimeError):
    """自動停止していたエンジンを起動している途中で、まだ合成できない。"""


@dataclass
class VoiceCloneEngine:
    """分散プール内の単一ボイスクローン推論エンジン定義。"""

    node_id: str
    url: str
    secret: str
    kind: str = "lan_gpu"  # "lan_gpu" | "modal" | "lan_cpu"
    label: str = ""
    healthy: bool = True
    running: bool = True
    sleeping: bool = False  # VC が無人のため、Worker Agent がコンテナを止めている
    wake_retry_at: float = 0.0
    ready_at: float = 0.0  # この Master が準備完了を確認した時刻
    active: int = 0
    waiting: int = 0
    pending: int = 0  # この Master が割り当て済みで、まだ終わっていない件数 (順番待ちを含む)
    ewma_ms: float = 4000.0
    best_ms: float = 0.0
    last_sample_at: float = 0.0
    fail_count: int = 0
    backoff_until: float = 0.0
    last_heartbeat: float = 0.0
    image_tag: str = ""
    image_digest: str = ""
    # Modal 専用フィールド (シークレットは status に一切出力しない)
    worker_id: str = ""
    proxy_key: str = ""
    proxy_secret: str = ""
    gpu_type: str = "T4"
    budget_paused: bool = False
    _sem: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1), repr=False)
    _warm_refs: "OrderedDict[str, None]" = field(default_factory=OrderedDict, repr=False)

    def is_selectable(self, now: float) -> bool:
        if not self.url or not self.secret or not self.running or not self.healthy:
            return False
        if self.kind == "modal" and self.budget_paused:
            return False
        if self.is_stale():
            return False
        return now >= self.backoff_until

    def is_stale(self) -> bool:
        """定期連絡で登録された Worker からの連絡が途絶えているか。"""
        if self.kind == "modal" or self.node_id == _MANUAL_NODE_ID or self.last_heartbeat <= 0:
            return False
        return time.time() - self.last_heartbeat > _HEARTBEAT_STALE_SEC

    def expected_ms(self) -> float:
        """いま依頼した場合に完成するまでの見込み時間。"""
        ms = self.ewma_ms
        if self.best_ms > 0 and time.monotonic() - self.last_sample_at > _REMEASURE_AFTER_SEC:
            ms = min(ms, self.best_ms)
        return (self.pending + self.active + self.waiting + 1) * ms

    def record_latency(self, elapsed_ms: float) -> None:
        ms = max(10.0, float(elapsed_ms))
        # 初回の実測は、仮の初期値と混ぜずにそのまま採用する
        self.ewma_ms = ms if self.last_sample_at <= 0 else 0.7 * self.ewma_ms + 0.3 * ms
        self.best_ms = min(self.best_ms or ms, ms)
        self.last_sample_at = time.monotonic()

    def record_slow(self, elapsed_ms: float) -> None:
        """完成前に打ち切った依頼。少なくともこの時間はかかったことだけを反映する。"""
        if elapsed_ms > self.ewma_ms:
            self.ewma_ms = 0.7 * self.ewma_ms + 0.3 * float(elapsed_ms)
            self.last_sample_at = time.monotonic()

    def record_success(self, elapsed_ms: float, cold: bool = False) -> None:
        """`cold` は声の読み込みを含む回。普段の速さではないため平均に入れない。"""
        self.fail_count = 0
        self.backoff_until = 0.0
        if not cold:
            self.record_latency(elapsed_ms)

    def has_warm_ref(self, ref_key: str) -> bool:
        return ref_key in self._warm_refs

    def mark_warm_ref(self, ref_key: str) -> None:
        self._warm_refs[ref_key] = None
        self._warm_refs.move_to_end(ref_key)
        while len(self._warm_refs) > _MAX_WARM_REFS:
            self._warm_refs.popitem(last=False)

    def record_failure(self, is_rate_limited: bool = False) -> None:
        if is_rate_limited:
            return
        self.fail_count += 1
        self._warm_refs.clear()  # 再起動していれば、読み込み済みの声は失われている
        idx = min(self.fail_count - 1, len(_ENGINE_BACKOFF_STEPS) - 1)
        self.backoff_until = time.monotonic() + _ENGINE_BACKOFF_STEPS[idx]

    def to_status_dict(self) -> Dict[str, Any]:
        now = time.monotonic()
        return {
            "node_id": self.node_id,
            "url": self.url,
            "kind": self.kind,
            "label": self.label or self.node_id,
            "healthy": self.healthy,
            "running": self.running,
            "sleeping": self.sleeping,
            "starting": self.running and not self.healthy,
            "active": self.active + min(1, self.pending),
            "waiting": self.waiting + max(0, self.pending - 1),
            "ewma_ms": round(self.ewma_ms, 1),
            "measured": self.last_sample_at > 0,
            "fail_count": self.fail_count,
            "in_backoff": now < self.backoff_until,
            "stale": self.is_stale(),
            "manual": self.node_id == _MANUAL_NODE_ID,
            "image_tag": self.image_tag,
            "image_digest": self.image_digest,
            "gpu_type": self.gpu_type if self.kind == "modal" else "",
            "budget_paused": self.budget_paused if self.kind == "modal" else False,
            "worker_id": self.worker_id if self.kind == "modal" else "",
        }


class VoiceCloneEnginePool:
    """LAN GPU / Modal 専用 App / LAN CPU の統合ルーティングプール。"""

    def __init__(self) -> None:
        self._engines: Dict[str, VoiceCloneEngine] = {}

    def sync_lan_engine(
        self,
        node_id: str,
        url: str,
        secret: str,
        running: bool,
        healthy: bool = True,
        sleeping: bool = False,
        compute_mode: str = "gpu",
        active: int = 0,
        waiting: int = 0,
        label: str = "",
        image_tag: str = "",
        image_digest: str = "",
    ) -> Optional[VoiceCloneEngine]:
        nid = str(node_id or "").strip()
        clean_url = str(url or "").strip().rstrip("/")
        clean_secret = str(secret or "").strip()
        if not nid or not clean_url or not clean_secret:
            return None
        kind = "lan_cpu" if str(compute_mode or "gpu").lower() == "cpu" else "lan_gpu"
        eng = self._engines.get(nid)
        if eng is None:
            eng = VoiceCloneEngine(
                node_id=nid,
                url=clean_url,
                secret=clean_secret,
                kind=kind,
                label=label or f"VoiceClone ({nid})",
            )
            self._engines[nid] = eng
        else:
            eng.url = clean_url
            eng.secret = clean_secret
            eng.kind = kind
            if label:
                eng.label = label
        if not running:
            eng._warm_refs.clear()
        eng.running = bool(running)
        eng.sleeping = bool(sleeping) and not eng.running
        # 準備完了を確認した直後は、それより前に作られた定期連絡が届くことがある
        eng.healthy = bool(healthy) or (eng.running and time.monotonic() - eng.ready_at < 30.0 and eng.ready_at > 0)
        eng.active = max(0, int(active or 0))
        eng.waiting = max(0, int(waiting or 0))
        eng.last_heartbeat = time.time()
        if image_tag:
            eng.image_tag = str(image_tag)
        if image_digest:
            eng.image_digest = str(image_digest)
        return eng

    def register_modal_engine(self, worker_record: Dict[str, Any]) -> Optional[VoiceCloneEngine]:
        """管理者専用 VoiceClone Modal App のみを安全にプール登録する。"""
        if not bool(worker_record.get("is_admin_worker", False)):
            logger.warning("[VoiceClonePool] Refused non-admin Modal worker for voice_clone.")
            return None
        if str(worker_record.get("app_kind") or "tts").strip().lower() != "voice_clone":
            return None
        from src.tts.modal_node import validate_modal_endpoint_url

        endpoint = str(worker_record.get("endpoint_url") or "").strip().rstrip("/")
        if not validate_modal_endpoint_url(endpoint):
            return None
        proxy_key = str(worker_record.get("proxy_key") or "").strip()
        proxy_secret = str(worker_record.get("proxy_secret") or "").strip()
        if not proxy_key or not proxy_secret:
            return None
        wid = str(worker_record.get("worker_id") or "").strip()
        if not wid:
            return None
        nid = f"modal_vc_{wid}"
        eng = self._engines.get(nid)
        if eng is None:
            eng = VoiceCloneEngine(
                node_id=nid,
                url=endpoint,
                secret=proxy_secret,
                kind="modal",
                label=str(worker_record.get("label") or f"VoiceClone Modal ({wid})"),
                worker_id=wid,
                proxy_key=proxy_key,
                proxy_secret=proxy_secret,
                gpu_type=str(worker_record.get("gpu_type") or "T4").upper(),
            )
            self._engines[nid] = eng
        else:
            eng.url = endpoint
            eng.secret = proxy_secret
            eng.proxy_key = proxy_key
            eng.proxy_secret = proxy_secret
            eng.gpu_type = str(worker_record.get("gpu_type") or "T4").upper()
            eng.label = str(worker_record.get("label") or eng.label)
        eng.running = bool(worker_record.get("enabled", True)) and str(worker_record.get("status") or "") == "deployed"
        eng.healthy = eng.running
        eng.budget_paused = bool(worker_record.get("usage_budget_paused", False)) or str(worker_record.get("status") or "") == "budget_paused"
        return eng

    def unregister_engine(self, node_id: str) -> None:
        self._engines.pop(str(node_id or "").strip(), None)

    def unregister_modal_engine(self, worker_id: str) -> None:
        self._engines.pop(f"modal_vc_{str(worker_id or '').strip()}", None)

    def is_manual_redundant(self) -> bool:
        """URL 欄のエンジンが、定期連絡で自動登録された Worker と同じものか (その場合は自動登録側だけを使う)。"""
        manual = self._engines.get(_MANUAL_NODE_ID)
        return manual is not None and any(
            e.url == manual.url and e.kind != "modal" for e in self._engines.values() if e is not manual
        )

    def pick_candidates(
        self,
        norm_text_len: int,
        allow_cloud: bool = False,
        allow_cpu: bool = False,
        pool_enabled: bool = True,
    ) -> List[VoiceCloneEngine]:
        now = time.monotonic()
        if not pool_enabled:
            manual = self._engines.get(_MANUAL_NODE_ID)
            if not (manual and manual.url and manual.secret):
                return []
            twin = self.worker_engine_at(manual.url)
            return [] if twin and not (twin.running and twin.healthy) else [manual]

        manual_redundant = self.is_manual_redundant()
        lan_gpus = [
            e
            for e in self._engines.values()
            if e.kind == "lan_gpu"
            and e.is_selectable(now)
            and not (e.node_id == _MANUAL_NODE_ID and manual_redundant)
        ]
        lan_gpus.sort(key=lambda e: (1 if e.node_id == _MANUAL_NODE_ID else 0, e.expected_ms(), e.node_id))

        candidates: List[VoiceCloneEngine] = list(lan_gpus)
        if allow_cloud:
            modals = [e for e in self._engines.values() if e.kind == "modal" and e.is_selectable(now)]
            modals.sort(key=lambda e: (e.expected_ms(), e.node_id))
            candidates.extend(modals)
        if allow_cpu and norm_text_len <= CPU_EXPERIMENT_MAX_CHARS:
            cpus = [e for e in self._engines.values() if e.kind == "lan_cpu" and e.is_selectable(now)]
            cpus.sort(key=lambda e: (e.expected_ms(), e.node_id))
            candidates.extend(cpus)
        return candidates

    def worker_engine_at(self, url: str) -> Optional[VoiceCloneEngine]:
        """同じ接続先の、Worker から自動登録されたエンジン。"""
        return next((e for e in self._engines.values() if e.url == url and e.last_heartbeat > 0
                     and e.node_id != _MANUAL_NODE_ID and not e.is_stale()), None)

    def engines_to_wake(self, allow_cpu: bool, manual_url: str = "") -> List[VoiceCloneEngine]:
        """
        合成に必要だが、止まっているか準備中のエンジン。GPU を優先し、CPU は使える GPU が無いときだけ起動する。
        manual_url: 接続先を 1 台に固定しているときの URL
        """
        now = time.monotonic()
        waiting = [
            e for e in self._engines.values()
            if e.kind != "modal" and e.node_id != _MANUAL_NODE_ID and e.secret and not e.is_stale()
            and (e.sleeping or (e.running and not e.healthy)) and now >= e.wake_retry_at
        ]
        if manual_url:
            return [e for e in waiting if e.url == manual_url]
        gpus = [e for e in waiting if e.kind == "lan_gpu"]
        if gpus or not allow_cpu or any(e.kind == "lan_gpu" and e.is_selectable(now) for e in self._engines.values()):
            return gpus
        return [e for e in waiting if e.kind == "lan_cpu"]

    def get_status(self) -> List[Dict[str, Any]]:
        return [e.to_status_dict() for e in sorted(self._engines.values(), key=lambda x: (x.kind, x.node_id))]


class VoiceCloneClient:
    """分散推論プール統合型 HTTP ボイスクローンクライアント。"""

    def __init__(self, config: Any, session: Optional[aiohttp.ClientSession] = None):
        self.config = config
        self._external_session = session
        self._session: Optional[aiohttp.ClientSession] = session
        self.pool = VoiceCloneEnginePool()
        self.on_modal_synth_usage: Optional[Callable[[str, str, float], Any]] = None
        self.last_worker_label: str = "VoiceClone"
        self._engine_models: Dict[str, Tuple[float, str]] = {}
        self._prewarming: Set[Tuple[str, str]] = set()
        self._waking: Dict[str, "asyncio.Task[bool]"] = {}
        self._sync_manual_default()

    def _sync_manual_default(self) -> None:
        url = self.engine_url
        secret = self.engine_secret
        if url and secret:
            self.pool.sync_lan_engine(
                node_id=_MANUAL_NODE_ID,
                url=url,
                secret=secret,
                running=True,
                healthy=True,
                compute_mode="gpu",
                label="手動で設定したエンジン",
            )
        else:
            self.pool.unregister_engine(_MANUAL_NODE_ID)

    @property
    def engine_url(self) -> str:
        return str(getattr(self.config, "voice_clone_engine_url", "") or "").strip().rstrip("/")

    @property
    def engine_secret(self) -> str:
        # クラスタ全権鍵 worker_shared_secret へのフォールバックを禁止 (専用シークレット必須)
        return str(getattr(self.config, "voice_clone_engine_secret", "") or "").strip()

    def _get_data_dir(self) -> str:
        data_dir = getattr(self.config, "data_dir", None)
        if data_dir:
            return str(data_dir)
        return str(Path(getattr(self.config, "db_path", "data/bot.db")).parent)

    @property
    def timeout_seconds(self) -> float:
        try:
            return max(10.0, float(getattr(self.config, "voice_clone_timeout_seconds", 60.0) or 60.0))
        except (TypeError, ValueError):
            return 60.0

    def is_available(self) -> bool:
        self._sync_manual_default()
        if not VoiceCloneCrypto(data_dir=self._get_data_dir()).is_enabled():
            return False
        pool_enabled = bool(getattr(self.config, "voice_clone_pool_enabled", True))
        if not pool_enabled:
            return bool(self.engine_url and self.engine_secret)
        return bool(self.pool.get_status())

    def sync_lan_engine(self, **kwargs: Any) -> Optional[VoiceCloneEngine]:
        return self.pool.sync_lan_engine(**kwargs)

    def register_modal_engine(self, worker_record: Dict[str, Any]) -> Optional[VoiceCloneEngine]:
        return self.pool.register_modal_engine(worker_record)

    def unregister_modal_engine(self, worker_id: str) -> None:
        self.pool.unregister_modal_engine(worker_id)

    def get_pool_status(self) -> List[Dict[str, Any]]:
        """実際に使うエンジンの一覧。"""
        self._sync_manual_default()
        if not bool(getattr(self.config, "voice_clone_pool_enabled", True)):
            return [e for e in self.pool.get_status() if e["manual"]]
        hide_manual = self.pool.is_manual_redundant()
        return [e for e in self.pool.get_status() if not (hide_manual and e["manual"])]

    def running_engine_count(self) -> int:
        """稼働中のエンジンの台数。停止中のものと、連絡が途絶えたものは数えない。"""
        return sum(1 for e in self.get_pool_status() if e["running"] and not e["starting"] and not e["stale"])

    def engine_summary(self) -> Tuple[bool, str]:
        """(使える状態か, 画面に出す説明)。自動停止中のものは、使うときに起動するため使える状態に含める。"""
        status = [e for e in self.get_pool_status() if not e["stale"]]
        starting = sum(1 for e in status if e["starting"] or e["node_id"] in self._waking)
        sleeping = sum(1 for e in status if e["sleeping"] and e["node_id"] not in self._waking)
        parts = [f"{label} {n} 台" for label, n in (
            ("稼働中", self.running_engine_count()), ("起動中", starting), ("待機中", sleeping)) if n]
        return bool(parts), "・".join(parts) or "稼働中のエンジンなし"

    def is_manual_url_unused(self) -> bool:
        """URL 欄に値があっても、自動登録された Worker と同じため使われていないか。"""
        self._sync_manual_default()
        return bool(getattr(self.config, "voice_clone_pool_enabled", True)) and self.pool.is_manual_redundant()

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.timeout_seconds, connect=10.0)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed and self._session is not self._external_session:
            await self._session.close()
        self._session = None

    async def health_check(self) -> Dict[str, Any]:
        self._sync_manual_default()
        if not self.engine_url:
            return {"status": "unconfigured", "available": False}
        session = self._get_session()
        try:
            async with session.get(
                f"{self.engine_url}/health",
                timeout=aiohttp.ClientTimeout(total=5.0),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return {"available": True, **data}
                return {"status": "error", "http_status": resp.status, "available": False}
        except Exception as e:
            return {"status": "unreachable", "error": str(e), "available": False}

    async def _is_irodori(self, eng: VoiceCloneEngine) -> bool:
        """エンジンの種類を /health で確認する (5 分間保持)。分からない場合は False。"""
        if eng.kind == "modal":
            return False
        cached = self._engine_models.get(eng.url)
        now = time.monotonic()
        if eng.sleeping or not eng.healthy:
            return cached[1] == "irodori" if cached else "irodori" in eng.image_tag
        if cached is None or now - cached[0] > _ENGINE_MODEL_TTL_SEC:
            try:
                async with self._get_session().get(
                    f"{eng.url}/health", timeout=aiohttp.ClientTimeout(total=2.0), allow_redirects=False
                ) as resp:
                    body = await resp.json()
                cached = (now, str(body.get("engine_model") or ""))
                self._engine_models[eng.url] = cached
            except Exception as e:
                logger.debug(f"[VoiceClone] Engine model lookup failed for {eng.node_id}: {e}")
                return False
        return cached[1] == "irodori"

    async def has_irodori_engine(self) -> bool:
        """テンション設定が効くエンジン (Irodori) が、使える LAN エンジンの中にあるか。"""
        self._sync_manual_default()
        pool_enabled = bool(getattr(self.config, "voice_clone_pool_enabled", True))
        engines = self.pool.pick_candidates(norm_text_len=1, pool_enabled=pool_enabled)
        # 自動停止中でも、使うときに起動するエンジンは含める
        engines += self.pool.engines_to_wake(allow_cpu=False, manual_url="" if pool_enabled else self.engine_url)
        return any(await asyncio.gather(*(self._is_irodori(e) for e in engines)))

    async def _load_laugh_reference(
        self,
        db: Any,
        crypto: VoiceCloneCrypto,
        data_dir: str,
        dek: bytes,
        owner_id: int,
        ref_wav: bytes,
    ) -> Optional[bytes]:
        """通常の参照音声の後ろに、本人の笑い声サンプルをつないだものを返す。"""
        plan = CURRENT_LAUGH_PLAN.get()
        if plan is None or not plan.sample_ids or plan.owner_id != owner_id:
            return None
        try:
            rows = {int(r["id"]): r for r in await db.list_voice_clone_samples(owner_id)}
            clips = [
                await asyncio.to_thread(
                    load_encrypted_audio_blob, crypto, data_dir, owner_id, dek, "sample_audio", str(rows[i]["rel_path"])
                )
                for i in plan.sample_ids
                if i in rows and str(rows[i].get("source_type") or "") == LAUGH_SOURCE_TYPE
            ]
            return await asyncio.to_thread(append_laugh_clips, ref_wav, clips) if clips else None
        except Exception as e:
            logger.warning(f"[VoiceClone] Laugh reference unavailable for user {owner_id}: {e}")
            return None

    async def synthesize_for_user(
        self,
        db: Any,
        data_dir: str,
        user_id: int,
        text: str,
        speed: float = 1.0,
        expected_epoch: Optional[int] = None,
        owner_id: Optional[int] = None,
        allow_cloud: bool = False,
    ) -> Tuple[bytes, int]:
        """参照音声をメモリ復号して分散プール（LAN GPU → Modal → LAN CPU）で推論し WAV を返す。"""
        self._sync_manual_default()
        pool_enabled = bool(getattr(self.config, "voice_clone_pool_enabled", True))
        allow_cpu = bool(getattr(self.config, "voice_clone_cpu_fallback_enabled", True))

        crypto = VoiceCloneCrypto(data_dir=data_dir or self._get_data_dir())
        if not crypto.is_enabled():
            raise PermissionError("VOICE_CLONE_DATA_KEY is not configured")

        effective_owner = int(owner_id if owner_id is not None else user_id)
        profile = await db.get_voice_clone_profile(effective_owner)
        if not profile:
            raise PermissionError("Voice clone profile not found")

        cur_epoch = int(profile.get("epoch") or 0)
        if profile.get("status") != "active" or not profile.get("wrapped_dek"):
            raise PermissionError("Voice clone profile is not active")
        if expected_epoch is not None and cur_epoch != int(expected_epoch):
            raise PermissionError("Voice clone profile epoch mismatch")

        ref_rel = str(profile.get("reference_rel_path") or "").strip()
        if not ref_rel:
            raise FileNotFoundError("Voice clone reference audio is missing")

        norm_text = normalize_for_chatterbox_ja(text)
        if not norm_text:
            raise ValueError("Text is empty after normalization")

        effective_allow_cloud = bool(allow_cloud and profile.get("cloud_inference_allowed", 0))
        candidates = self.pool.pick_candidates(
            norm_text_len=len(norm_text),
            allow_cloud=effective_allow_cloud,
            allow_cpu=allow_cpu,
            pool_enabled=pool_enabled,
        )
        dek = crypto.unwrap_dek(str(profile["wrapped_dek"]), effective_owner)
        ref_wav = await asyncio.to_thread(
            load_encrypted_audio_blob,
            crypto,
            data_dir,
            effective_owner,
            dek,
            "reference_audio",
            ref_rel,
        )

        payload = {
            "text": norm_text,
            "raw_text": prepare_raw_text_ja(text),
            "reference_wav_b64": base64.b64encode(ref_wav).decode("ascii"),
            "language_id": "ja",
            "speed": float(speed or 1.0),
            "exaggeration": 0.5,
            "cfg_weight": 0.5,
        }
        if not candidates:
            self._schedule_prewarm(payload["reference_wav_b64"], pool_enabled=pool_enabled, allow_cpu=allow_cpu)
            if self.is_starting():
                raise VoiceCloneStartingError("Voice clone engine is starting")
            raise RuntimeError("No available voice clone engine in pool")

        laugh_ref: Optional[bytes] = None
        if has_laugh_tag(payload["raw_text"]):
            laugh_ref = await self._load_laugh_reference(db, crypto, data_dir, dek, effective_owner, ref_wav)
        laugh_payload = (
            {**payload, "reference_wav_b64": base64.b64encode(laugh_ref).decode("ascii")} if laugh_ref else payload
        )

        async def _payload_for(eng: VoiceCloneEngine) -> Dict[str, Any]:
            # 笑い声を加えた参照音声は Irodori だけに使う (Chatterbox では声質が崩れるため)
            return laugh_payload if laugh_ref and await self._is_irodori(eng) else payload

        try:
            wav_bytes, eng, _wm_tag = await self._synthesize_on_best(candidates, _payload_for)
        except RuntimeError as e:
            # 定期連絡が届く前に自動停止していた場合は、ここで停止に気づく
            if self._wake_engines(allow_cpu, pool_enabled) and not self.running_engine_count():
                raise VoiceCloneStartingError("Voice clone engine is starting") from e
            raise
        self.last_worker_label = eng.label
        own = CURRENT_CLONE_ENGINE.get()
        if own is not None:
            own["label"] = eng.label

        ok, reason = validate_wav_bytes(wav_bytes)
        if not ok:
            raise RuntimeError(f"Invalid WAV from voice clone engine: {reason}")

        # 合成完了直後に epoch を再検証 (同意撤回競合防御)
        still_active, latest_epoch = await db.is_voice_clone_active_for_epoch(effective_owner, expected_epoch=cur_epoch)
        if not still_active:
            raise PermissionError("Voice clone was revoked during synthesis")
        self._schedule_prewarm(payload["reference_wav_b64"], pool_enabled=pool_enabled, allow_cpu=allow_cpu)
        return wav_bytes, latest_epoch

    # ------------------------------------------------------------------ 振り分け

    async def _synthesize_on_best(
        self,
        candidates: List[VoiceCloneEngine],
        payload_for: Callable[[VoiceCloneEngine], Any],
    ) -> Tuple[bytes, VoiceCloneEngine, str]:
        """先頭の候補に依頼し、失敗または大幅な遅れがあれば次の候補にも依頼して、先に完成した音声を返す。"""
        queue = list(candidates)
        running: Dict[asyncio.Task, Tuple[VoiceCloneEngine, float, bool]] = {}
        hedge_at = 0.0
        last_err: Optional[BaseException] = None

        async def _launch() -> float:
            eng = queue.pop(0)
            payload = await payload_for(eng)
            cold = not eng.has_warm_ref(_ref_key(payload["reference_wav_b64"]))
            floor = _HEDGE_COLD_MIN_SEC if cold else _HEDGE_MIN_SEC
            wait = min(_HEDGE_MAX_SEC, max(floor, _HEDGE_FACTOR * eng.expected_ms() / 1000.0))
            now = time.monotonic()
            running[asyncio.ensure_future(self._request_engine(eng, payload))] = (eng, now, cold)
            return now + wait

        try:
            while queue or running:
                if not running:
                    hedge_at = await _launch()
                # 二重の依頼は 2 台まで。課金が発生する Modal は、失敗時の切り替え先としてだけ使う
                can_hedge = bool(queue) and len(running) < 2 and queue[0].kind != "modal"
                timeout = max(0.0, hedge_at - time.monotonic()) if can_hedge else None
                done, _ = await asyncio.wait(running, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    slow = next(iter(running.values()))[0]
                    logger.info(f"[VoiceClonePool] {slow.node_id} is slow; also asking {queue[0].node_id}.")
                    hedge_at = await _launch()
                    continue
                for task in done:
                    eng = running.pop(task)[0]
                    err = task.exception()
                    if err is None:
                        wav_bytes, wm_tag = task.result()
                        return wav_bytes, eng, wm_tag
                    last_err = err
        finally:
            for task, (eng, started, cold) in running.items():
                task.cancel()
                if not cold:
                    eng.record_slow((time.monotonic() - started) * 1000.0)
            if running:
                await asyncio.gather(*running, return_exceptions=True)
        raise RuntimeError(f"All voice clone engines failed: {last_err}")

    async def _request_engine(self, eng: VoiceCloneEngine, payload: Dict[str, Any]) -> Tuple[bytes, str]:
        """1 台のエンジンに合成を依頼し、(WAV, 透かしの種類) を返す。失敗は記録して送出する。"""
        headers = {"Authorization": f"Bearer {eng.secret}", "Content-Type": "application/json"}
        is_modal = eng.kind == "modal"
        if is_modal and eng.proxy_key and eng.proxy_secret:
            headers["Modal-Key"] = eng.proxy_key
            headers["Modal-Secret"] = eng.proxy_secret
        timeout = aiohttp.ClientTimeout(
            total=max(self.timeout_seconds, 120.0) if is_modal else self.timeout_seconds,
            connect=10.0 if is_modal else _LAN_CONNECT_TIMEOUT_SEC,
        )
        ref_key = _ref_key(payload["reference_wav_b64"])
        eng.pending += 1
        try:
            async with eng._sem:
                cold = not eng.has_warm_ref(ref_key)
                t0 = time.monotonic()
                with _NullCtx() if is_modal else voice_clone_host_busy_context(eng.url):
                    async with self._get_session().post(
                        f"{eng.url}/v1/synthesize", json=payload, headers=headers, timeout=timeout, allow_redirects=False
                    ) as resp:
                        if resp.status == 429:
                            raise _EngineBusyError(f"Voice clone engine {eng.node_id} HTTP 429")
                        if resp.status != 200:
                            body_txt = (await resp.text())[:200]
                            raise RuntimeError(f"Voice clone engine {eng.node_id} HTTP {resp.status}: {body_txt}")
                        wav_bytes = await resp.read()
                        wm_tag = resp.headers.get("X-VoiceClone-Watermarked", "")
                if not wav_bytes:
                    raise RuntimeError(f"Voice clone engine {eng.node_id} returned no audio")
                elapsed_ms = (time.monotonic() - t0) * 1000.0
        except Exception as err:
            eng.record_failure(is_rate_limited=isinstance(err, _EngineBusyError))
            if isinstance(err, aiohttp.ClientConnectorError) and eng.last_heartbeat > 0 and not is_modal:
                worker = eng if eng.node_id != _MANUAL_NODE_ID else self.pool.worker_engine_at(eng.url)
                if worker is not None:
                    worker.running, worker.sleeping = False, True
            raise
        finally:
            eng.pending = max(0, eng.pending - 1)
        eng.record_success(elapsed_ms, cold=cold)
        eng.mark_warm_ref(ref_key)
        if is_modal and self.on_modal_synth_usage and eng.worker_id:
            try:
                res_cb = self.on_modal_synth_usage(eng.worker_id, eng.gpu_type, elapsed_ms / 1000.0)
                if asyncio.iscoroutine(res_cb):
                    await res_cb
            except Exception as cb_err:
                logger.debug(f"[VoiceClonePool] modal usage callback failed: {cb_err}")
        return wav_bytes, wm_tag

    # ------------------------------------------------------------------ 声の事前読み込み

    async def prewarm_reference(self, db: Any, data_dir: str, owner_id: int) -> None:
        """声の持ち主の参照音声を、LAN 内の各 Irodori エンジンへ先に読み込ませる。クラウドへは送らない。"""
        self._sync_manual_default()
        crypto = VoiceCloneCrypto(data_dir=data_dir or self._get_data_dir())
        if not crypto.is_enabled():
            return
        profile = await db.get_voice_clone_profile(int(owner_id))
        if not profile or profile.get("status") != "active" or not profile.get("wrapped_dek"):
            return
        ref_rel = str(profile.get("reference_rel_path") or "").strip()
        if not ref_rel:
            return
        dek = crypto.unwrap_dek(str(profile["wrapped_dek"]), int(owner_id))
        ref_wav = await asyncio.to_thread(
            load_encrypted_audio_blob, crypto, data_dir, int(owner_id), dek, "reference_audio", ref_rel
        )
        self._schedule_prewarm(
            base64.b64encode(ref_wav).decode("ascii"),
            pool_enabled=bool(getattr(self.config, "voice_clone_pool_enabled", True)),
            allow_cpu=bool(getattr(self.config, "voice_clone_cpu_fallback_enabled", True)),
        )

    def _wake_engines(self, allow_cpu: bool, pool_enabled: bool) -> List[Tuple[VoiceCloneEngine, "asyncio.Task[bool]"]]:
        """止まっている、または準備中のエンジンを起動し、準備完了を待つタスクを返す。"""
        out = []
        for eng in self.pool.engines_to_wake(allow_cpu, manual_url="" if pool_enabled else self.engine_url):
            out.append((eng, self._wake_task(eng)))
        return out

    def _wake_task(self, eng: VoiceCloneEngine) -> "asyncio.Task[bool]":
        """起動を待つタスク。すでに起動中なら同じものを返す。"""
        if eng.node_id not in self._waking:
            self._waking[eng.node_id] = safe_create_task(self._wake_engine(eng), name=f"vc_wake_{eng.node_id}")
        return self._waking[eng.node_id]

    def is_starting(self) -> bool:
        """自動停止していたエンジンを起動している途中か。"""
        return bool(self._waking)

    async def _wake_engine(self, eng: VoiceCloneEngine) -> bool:
        """Worker Agent にコンテナの起動を依頼し、モデルの読み込みが終わるまで待つ。"""
        t0 = time.monotonic()
        try:
            session = self._get_session()
            host = urlparse(eng.url).hostname
            async with session.post(
                f"http://{host}:{_AGENT_PORT}/voice_clone/start", json={}, headers=agent_auth_headers(),
                timeout=aiohttp.ClientTimeout(total=75.0, connect=5.0), allow_redirects=False,
            ) as resp:
                body = await resp.json(content_type=None)
            if not (isinstance(body, dict) and body.get("success")):
                raise RuntimeError(str((body or {}).get("error") or f"HTTP {resp.status}"))
            logger.info(f"[VoiceClonePool] Starting voice clone engine on {eng.node_id}...")
            while time.monotonic() - t0 < _WAKE_READY_TIMEOUT_SEC:
                try:
                    async with session.get(
                        f"{eng.url}/health", timeout=aiohttp.ClientTimeout(total=3.0), allow_redirects=False
                    ) as resp:
                        health = await resp.json()
                    if health.get("load_error"):
                        raise RuntimeError(f"model load failed: {health['load_error']}")
                    if health.get("warmed_up", True):
                        eng.running, eng.healthy, eng.sleeping = True, True, False
                        eng.ready_at = time.monotonic()
                        eng.fail_count, eng.backoff_until = 0, 0.0
                        logger.info(f"[VoiceClonePool] {eng.node_id} is ready ({time.monotonic() - t0:.0f}s).")
                        return True
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    pass  # まだ応答できない
                await asyncio.sleep(_WAKE_POLL_SEC)
            raise RuntimeError(f"not ready within {_WAKE_READY_TIMEOUT_SEC:.0f}s")
        except Exception as e:
            eng.wake_retry_at = time.monotonic() + _WAKE_RETRY_SEC
            logger.warning(f"[VoiceClonePool] Could not start voice clone engine on {eng.node_id}: {type(e).__name__}: {e}")
            return False
        finally:
            self._waking.pop(eng.node_id, None)

    def _schedule_prewarm(self, ref_b64: str, pool_enabled: bool, allow_cpu: bool) -> None:
        ref_key = _ref_key(ref_b64)
        for eng, wake in self._wake_engines(allow_cpu, pool_enabled):
            key = (eng.node_id, ref_key)
            if key not in self._prewarming:
                self._prewarming.add(key)
                safe_create_task(self._prewarm_engine(eng, ref_b64, key, wake), name=f"vc_prewarm_{eng.node_id}")
        for eng in self.pool.pick_candidates(norm_text_len=1, allow_cpu=allow_cpu, pool_enabled=pool_enabled):
            key = (eng.node_id, ref_key)
            if eng.has_warm_ref(ref_key) or key in self._prewarming:
                continue
            self._prewarming.add(key)
            safe_create_task(self._prewarm_engine(eng, ref_b64, key), name=f"vc_prewarm_{eng.node_id}")

    async def _prewarm_engine(
        self, eng: VoiceCloneEngine, ref_b64: str, key: Tuple[str, str], wake: Optional["asyncio.Task[bool]"] = None
    ) -> None:
        """短い文を 2 回合成する。1 回目で声を読み込み、2 回目で普段の速さを測る。音声は捨てる。"""
        try:
            if wake is not None and not await asyncio.shield(wake):
                return
            if not await self._is_irodori(eng):
                return
            for text in _PREWARM_TEXTS:
                body = {"text": text, "raw_text": text, "reference_wav_b64": ref_b64, "language_id": "ja", "speed": 1.0}
                try:
                    await self._request_engine(eng, body)
                except aiohttp.ClientConnectorError:
                    # 定期連絡が届く前に自動停止していた場合は、起動してからやり直す
                    if not eng.sleeping or not await asyncio.shield(self._wake_task(eng)):
                        raise
                    await self._request_engine(eng, body)
            logger.info(f"[VoiceClonePool] Voice preloaded on {eng.node_id} ({eng.ewma_ms:.0f}ms).")
        except Exception as e:
            logger.info(f"[VoiceClonePool] Voice preload failed on {eng.node_id}: {e}")
        finally:
            self._prewarming.discard(key)


class _EngineBusyError(RuntimeError):
    """エンジンの順番待ちが上限に達している (HTTP 429)。"""


def _ref_key(ref_b64: str) -> str:
    return hashlib.sha256(ref_b64.encode("ascii")).hexdigest()[:24]


class _NullCtx:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_args: Any) -> None:
        return None
