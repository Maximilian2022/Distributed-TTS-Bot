"""
google/mecari C++ 共有ライブラリ (libmecari_bridge.so) の ctypes ラッパーおよび
SudachiPy × 辞書の制約付きハイブリッド日本語発音・アクセント句境界解析モジュール。

特徴:
- libmecari_bridge.so / モデルファイルが存在しない環境では is_available() == False とし、
  既存の SudachiPy / 正規表現パスへ安全にフォールバックする。
- ctypes 呼び出し時は C 側で GIL が自動解放されるため asyncio イベントループの ThreadPool と相性が良い。
- 原則「漢字を残したまま」英数字混在 (例: 5s -> ゴエス) や OOV 難読漢字のみを局所補助し、
  mecari のアクセント句境界 (^) を分割候補として提供する。
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

_BRIDGE_LOCK = threading.RLock()
_BRIDGE_INSTANCE: Optional["MecariBridge"] = None
_BRIDGE_INIT_ATTEMPTED = False
_HYBRID_CACHE_LOCK = threading.Lock()
_HYBRID_CACHE: "OrderedDict[Tuple[str, bool], HybridAnalysisResult]" = OrderedDict()
_HYBRID_CACHE_MAX = 256
_ANALYZE_ERROR_LOGGED = False

# 事前コンパイル済み正規表現 (ttsbot-latency-guard 準拠)
_RE_CONTAINS_KANJI = re.compile(r"[\u4e00-\u9fff々]")
_RE_VALID_KATAKANA = re.compile(r"^[ァ-ヶー]+$")
_RE_VOICED_START = re.compile(r"^[がぎぐげござじずぜぞだぢづでどばびぶべぼ]")
_RE_HAS_ASCII_ALPHA = re.compile(r"[A-Za-z]")
_RE_IS_DIGITS_ONLY = re.compile(r"^[0-9０-９]+$")
_RE_IS_PUNCT_OR_SPACE = re.compile(r"^[\s、。！？…,.!?()（）「」『』【】・〜ー\-]+$")

_RE_NON_MORA_KANA = re.compile(r"[^ぁ-ゖァ-ヺー]")
_SMALL_KANA_CHARS = frozenset("ぁぃぅぇぉゃゅょゎァィゥェォャュョヮ")


def count_kana_moras(kana: str) -> int:
    """ひらがな/カタカナ読みからモーラ数を算出する (拗音などの小書き文字は直前と合わせて 1 モーラ)。

    TextCleaner (細粒度分割) と TTSManager (プロソディ照合) で共通に使う単一実装。
    """
    cleaned = _RE_NON_MORA_KANA.sub("", kana or "")
    moras = 0
    for ch in cleaned:
        if ch in _SMALL_KANA_CHARS and moras > 0:
            continue
        moras += 1
    return moras


_KATA_TO_HIRA = str.maketrans(
    "アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヲンガギグゲゴザジズゼゾダヂヅデドバビブベボパピプペポァィゥェォャュョッヴ",
    "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをんがぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽぁぃぅぇぉゃゅょっゔ",
)
_HIRA_TO_KATA = str.maketrans(
    "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをんがぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽぁぃぅぇぉゃゅょっゔ",
    "アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヲンガギグゲゴザジズゼゾダヂヅデドバビブベボパピプペポァィゥェォャュョッヴ",
)

_RE_QUES_END = re.compile(r"[?？]+$")
_RE_PAUSE_END = re.compile(r"[、。!！,.\s]+$")

_VOWEL_ROW_MAP: Dict[str, str] = {}
for _v_ch, _v_chars in (
    ("ア", "アカガサザタダナハバパマヤラワァャヵ"),
    ("イ", "イキギシジチヂニヒビピミリィ"),
    ("ウ", "ウクグスズツヅヌフブプムユルヴゥュ"),
    ("エ", "エケゲセゼテデネヘベペメレェヶ"),
    ("オ", "オコゴソゾトドノホボポモヨロヲォョ"),
):
    for _c in _v_chars:
        _VOWEL_ROW_MAP[_c] = _v_ch

_VALID_VV_MORAS: Set[str] = set(
    "アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヲンッ"
    "ガギグゲゴザジズゼゾダヂヅデドバビブベボパピプペポヴ"
) | {
    "キャ", "キュ", "キョ", "ギャ", "ギュ", "ギョ",
    "シャ", "シュ", "ショ", "ジャ", "ジュ", "ジョ",
    "チャ", "チュ", "チョ", "ニャ", "ニュ", "ニョ",
    "ヒャ", "ヒュ", "ヒョ", "ビャ", "ビュ", "ビョ", "ピャ", "ピュ", "ピョ",
    "ミャ", "ミュ", "ミョ", "リャ", "リュ", "リョ",
    "ファ", "フィ", "フェ", "フォ",
    "ティ", "ディ", "トゥ", "ドゥ", "テュ", "デュ",
    "ウィ", "ウェ", "ウォ",
    "ヴァ", "ヴィ", "ヴェ", "ヴォ", "ヴャ", "ヴュ", "ヴョ",
    "シェ", "ジェ", "チェ", "イェ", "クァ",
    "ツァ", "ツィ", "ツェ", "ツォ", "スィ", "ズィ",
}

_COEIROINK_PHONEME_MAP: Dict[str, str] = {
    "あ": "a", "い": "i", "う": "u", "え": "e", "お": "o",
    "か": "k-a", "き": "k-i", "く": "k-u", "け": "k-e", "こ": "k-o",
    "きゃ": "ky-a", "きゅ": "ky-u", "きょ": "ky-o",
    "が": "g-a", "ぎ": "g-i", "ぐ": "g-u", "げ": "g-e", "ご": "g-o",
    "ぎゃ": "gy-a", "ぎゅ": "gy-u", "ぎょ": "gy-o",
    "さ": "s-a", "し": "sh-i", "す": "s-u", "せ": "s-e", "そ": "s-o",
    "しゃ": "sh-a", "しゅ": "sh-u", "しょ": "sh-o", "しぇ": "sh-e", "すぃ": "s-i",
    "ざ": "z-a", "じ": "j-i", "ず": "z-u", "ぜ": "z-e", "ぞ": "z-o",
    "じゃ": "j-a", "じゅ": "j-u", "じょ": "j-o", "じぇ": "j-e", "ずぃ": "z-i",
    "た": "t-a", "ち": "ch-i", "つ": "ts-u", "て": "t-e", "と": "t-o",
    "ちゃ": "ch-a", "ちゅ": "ch-u", "ちょ": "ch-o", "ちぇ": "ch-e",
    "つぁ": "ts-a", "つぃ": "ts-i", "つぇ": "ts-e", "つぉ": "ts-o",
    "てぃ": "t-i", "てゅ": "ty-u", "とぅ": "t-u",
    "だ": "d-a", "ぢ": "j-i", "づ": "z-u", "で": "d-e", "ど": "d-o",
    "でぃ": "d-i", "でゅ": "dy-u", "どぅ": "d-u",
    "な": "n-a", "に": "n-i", "ぬ": "n-u", "ね": "n-e", "の": "n-o",
    "にゃ": "ny-a", "にゅ": "ny-u", "にょ": "ny-o",
    "は": "h-a", "ひ": "h-i", "ふ": "f-u", "へ": "h-e", "ほ": "h-o",
    "ひゃ": "hy-a", "ひゅ": "hy-u", "ひょ": "hy-o",
    "ふぁ": "f-a", "ふぃ": "f-i", "ふぇ": "f-e", "ふぉ": "f-o",
    "ば": "b-a", "び": "b-i", "ぶ": "b-u", "べ": "b-e", "ぼ": "b-o",
    "びゃ": "by-a", "びゅ": "by-u", "びょ": "by-o",
    "ぱ": "p-a", "ぴ": "p-i", "ぷ": "p-u", "ぺ": "p-e", "ぽ": "p-o",
    "ぴゃ": "py-a", "ぴゅ": "py-u", "ぴょ": "py-o",
    "ま": "m-a", "み": "m-i", "む": "m-u", "め": "m-e", "も": "m-o",
    "みゃ": "my-a", "みゅ": "my-u", "みょ": "my-o",
    "や": "y-a", "ゆ": "y-u", "よ": "y-o", "いぇ": "y-e",
    "ら": "r-a", "り": "r-i", "る": "r-u", "れ": "r-e", "ろ": "r-o",
    "りゃ": "ry-a", "りゅ": "ry-u", "りょ": "ry-o",
    "わ": "w-a", "を": "o", "うぃ": "w-i", "うぇ": "w-e", "うぉ": "w-o",
    "ゔぁ": "v-a", "ゔぃ": "v-i", "ゔ": "v-u", "ゔぇ": "v-e", "ゔぉ": "v-o",
    "っ": "cl", "ん": "N",
}


def expand_long_vowels_katakana(kana: str) -> str:
    """ひらがな/カタカナを全角カタカナに正規化し、長音「ー」を直前モーラの母音へ展開する。"""
    if not kana:
        return ""
    kata = kana.translate(_HIRA_TO_KATA).replace("ヵ", "カ").replace("ヶ", "ケ").replace("ゎ", "ワ").replace("ヮ", "ワ")
    out: List[str] = []
    for ch in kata:
        if ch == "ー":
            if out:
                v = _VOWEL_ROW_MAP.get(out[-1])
                if v:
                    out.append(v)
        elif ch not in "/／" and not _RE_IS_PUNCT_OR_SPACE.match(ch):
            out.append(ch)
    return "".join(out)


def split_katakana_moras(kana: str) -> Optional[List[str]]:
    """長音展開済みカタカナ文字列を VOICEVOX/SHAREVOX 受理可能な 1 モーラ単位へ分割する。"""
    if not kana:
        return None
    moras: List[str] = []
    i = 0
    n = len(kana)
    while i < n:
        if i + 2 <= n and kana[i:i + 2] in _VALID_VV_MORAS:
            moras.append(kana[i:i + 2])
            i += 2
        elif kana[i] in _VALID_VV_MORAS:
            moras.append(kana[i])
            i += 1
        else:
            return None
    return moras


def build_voicevox_kana_from_chunks(
    chunk_texts: List[str],
    get_sudachi_fn: Optional[Callable[[], Tuple[Any, Any]]] = None,
) -> Optional[Tuple[str, List[int]]]:
    """
    チャンク列ごとに Mecari で読み・アクセント・句境界を解析し、
    VOICEVOX/SHAREVOX `/accent_phrases?is_kana=true` 用の AquesTalk カナ文字列と
    チャンク別アクセント句数リスト `(full_kana_str, chunk_phrase_counts)` を返す。
    """
    if not chunk_texts:
        return None
    chunk_kana_segments: List[str] = []
    chunk_phrase_counts: List[int] = []
    chunk_has_pause: List[bool] = []

    for raw_text in chunk_texts:
        t = (raw_text or "").strip()
        if not t:
            return None
        h_res = analyze_hybrid(t, get_sudachi_fn, apply_reading_assist=False)
        if h_res is None or not h_res.phrases:
            return None

        phrase_strs: List[str] = []
        for p in h_res.phrases:
            pron = (p.get("pron_hira") or "").strip()
            if not pron:
                continue
            expanded = expand_long_vowels_katakana(pron)
            if not expanded:
                continue
            moras = split_katakana_moras(expanded)
            if not moras:
                return None
            n = len(moras)
            acc = int(p.get("accent_type") or 0)
            pos = n if (acc <= 0 or acc > n) else acc
            if pos >= 1 and moras[pos - 1] == "ッ":
                pos = max(1, pos - 1)
            phrase_strs.append("".join(moras[:pos]) + "'" + "".join(moras[pos:]))

        if not phrase_strs:
            return None

        seg = "/".join(phrase_strs)
        if _RE_QUES_END.search(t):
            seg += "？"
        chunk_kana_segments.append(seg)
        chunk_phrase_counts.append(len(phrase_strs))
        chunk_has_pause.append(bool(_RE_PAUSE_END.search(t)) and not bool(_RE_QUES_END.search(t)))

    parts: List[str] = []
    for idx, seg in enumerate(chunk_kana_segments):
        if idx > 0:
            parts.append("、" if chunk_has_pause[idx - 1] else "/")
        parts.append(seg)
    return "".join(parts), chunk_phrase_counts


def build_coeiroink_prosody_from_chunks(
    chunk_texts: List[str],
    get_sudachi_fn: Optional[Callable[[], Tuple[Any, Any]]] = None,
) -> Optional[List[List[List[Dict[str, Any]]]]]:
    """
    チャンク列ごとに Mecari で読み・アクセント・句境界を解析し、
    COEIROINK `/v1/synthesis` 用 `prosodyDetail` をチャンク別に構築して返す。
    """
    if not chunk_texts:
        return None
    out: List[List[List[Dict[str, Any]]]] = []

    for raw_text in chunk_texts:
        t = (raw_text or "").strip()
        if not t:
            return None
        h_res = analyze_hybrid(t, get_sudachi_fn, apply_reading_assist=False)
        if h_res is None or not h_res.phrases:
            return None

        chunk_detail: List[List[Dict[str, Any]]] = []
        for p in h_res.phrases:
            pron = (p.get("pron_hira") or "").strip()
            if not pron:
                continue
            expanded_kata = expand_long_vowels_katakana(pron)
            if not expanded_kata:
                continue
            moras_kata = split_katakana_moras(expanded_kata)
            if not moras_kata:
                return None

            n = len(moras_kata)
            acc = int(p.get("accent_type") or 0)
            if n == 1:
                accents = [1 if acc == 1 else 0]
            elif acc <= 0:
                accents = [0] + [1] * (n - 1)
            elif acc == 1:
                accents = [1] + [0] * (n - 1)
            else:
                k = min(acc, n)
                accents = [0] + [1] * (k - 1) + [0] * (n - k)

            phrase_items: List[Dict[str, Any]] = []
            for mk, a_val in zip(moras_kata, accents):
                hira_m = mk.translate(_KATA_TO_HIRA)
                ph = _COEIROINK_PHONEME_MAP.get(hira_m)
                if not ph:
                    return None
                phrase_items.append({"phoneme": ph, "hira": hira_m, "accent": int(a_val)})
            chunk_detail.append(phrase_items)

        if not chunk_detail:
            return None
        out.append(chunk_detail)

    return out


# 文脈によって読みが揺れる語 (例: 明日=あす/あした, 後=あと/のち) は制約を掛けず mecari に委ねる
_CONTEXT_SENSITIVE_SURFACES: Set[str] = {
    "明日", "今日", "昨日", "一日", "日本", "何", "方", "人", "中", "後", "前", "上", "下",
}


@dataclass
class HybridToken:
    """ハイブリッド解析で得られた元テキスト対応トークン。"""

    surface: str
    char_begin: int
    char_end: int
    pron_hira: str
    phrase_start: bool
    # トークン先頭から数えた下がり目の拍位置 (1 始まり)。0 = このトークン内に下がり目なし
    accent_type: int
    moras: int = 0
    is_semiotic: bool = False


@dataclass
class HybridAnalysisResult:
    """ハイブリッド解析結果 (漢字保持＋局所読み補助テキスト、アクセント句境界)。"""

    original_text: str
    local_text: str
    # original_text 上で分割しても自然なアクセント句境界文字インデックス
    orig_phrase_boundaries: List[int] = field(default_factory=list)
    # local_text 上で分割しても自然なアクセント句境界文字インデックス (0 と len(local_text) は除く昇順)
    phrase_boundaries: List[int] = field(default_factory=list)
    # local_text 上の各アクセント句メタ情報:
    #   {"text": str, "pron_hira": str, "moras": int, "accent_type": int}
    #   accent_type は句頭から数えた下がり目の拍位置 (1 始まり)。0 = 下がり目なし (平板)。
    #   ※ VOICEVOX の accent_phrases では平板を「accent = 句のモーラ数」で表す点に注意。
    phrases: List[Dict[str, Any]] = field(default_factory=list)
    constrained: bool = False


def _build_byte_to_char_map(text: str) -> Tuple[bytes, List[int]]:
    """UTF-8 バイトオフセット -> Python str 文字インデックスの高速変換テーブルを構築する。"""
    raw_bytes = text.encode("utf-8")
    b2c = [0] * (len(raw_bytes) + 1)
    b_idx = 0
    for c_idx, ch in enumerate(text):
        ch_len = len(ch.encode("utf-8"))
        for _ in range(ch_len):
            b2c[b_idx] = c_idx
            b_idx += 1
    b2c[len(raw_bytes)] = len(text)
    return raw_bytes, b2c


def _find_library_and_model() -> Tuple[Optional[Path], Optional[Path]]:
    """共有ライブラリとモデルファイルの配置パスを探索する。"""
    repo_root = Path(__file__).resolve().parent.parent.parent
    lib_candidates: List[Path] = []
    if os.getenv("MECARI_LIB_DIR"):
        lib_candidates.append(Path(os.getenv("MECARI_LIB_DIR", "")) / "libmecari_bridge.so")
    lib_candidates.extend([
        Path("/usr/local/lib/mecari/libmecari_bridge.so"),
        repo_root / "tools" / "mecari_bridge" / "dist" / "libmecari_bridge.so",
    ])
    lib_path = next((p for p in lib_candidates if p.is_file()), None)

    model_candidates: List[Path] = []
    if os.getenv("MECARI_MODEL_PATH"):
        model_candidates.append(Path(os.getenv("MECARI_MODEL_PATH", "")))
    model_candidates.extend([
        Path("/usr/local/share/mecari/mecari_prons_pitch.bin"),
        Path("/usr/local/lib/mecari/mecari_prons_pitch.bin"),
        repo_root / "tools" / "mecari_bridge" / "dist" / "mecari_prons_pitch.bin",
    ])
    model_path = next((p for p in model_candidates if p.is_file()), None)
    return lib_path, model_path


class MecariBridge:
    """libmecari_bridge.so のネイティブラッパー。"""

    def __init__(self, lib_path: Path, model_path: Path) -> None:
        self.lib_path = lib_path
        self.model_path = model_path
        lib_dir = lib_path.parent

        # LLVM libc++ ランタイムを事前ロード (同一フォルダに同梱されている場合)
        for dep_name in ("libunwind.so.1", "libc++abi.so.1", "libc++.so.1"):
            dep_file = lib_dir / dep_name
            if dep_file.is_file():
                ctypes.CDLL(str(dep_file), mode=ctypes.RTLD_GLOBAL)

        self._lib = ctypes.CDLL(str(lib_path))
        self._lib.mecari_bridge_create.argtypes = [ctypes.c_char_p]
        self._lib.mecari_bridge_create.restype = ctypes.c_void_p
        self._lib.mecari_bridge_destroy.argtypes = [ctypes.c_void_p]
        self._lib.mecari_bridge_destroy.restype = None
        self._lib.mecari_bridge_analyze.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
        ]
        self._lib.mecari_bridge_analyze.restype = ctypes.c_void_p
        self._lib.mecari_bridge_free_str.argtypes = [ctypes.c_void_p]
        self._lib.mecari_bridge_free_str.restype = None

        self._handle = self._lib.mecari_bridge_create(str(model_path).encode("utf-8"))
        if not self._handle:
            raise RuntimeError(f"Failed to load mecari model from {model_path}")

    def close(self) -> None:
        if getattr(self, "_handle", None):
            self._lib.mecari_bridge_destroy(self._handle)
            self._handle = None

    def analyze_raw(self, text: str, constraints_tsv: str = "") -> Dict[str, Any]:
        if not self._handle:
            return {"ok": False, "tokens": []}
        ptr = self._lib.mecari_bridge_analyze(
            self._handle,
            text.encode("utf-8"),
            constraints_tsv.encode("utf-8"),
        )
        if not ptr:
            return {"ok": False, "tokens": []}
        try:
            raw_json = ctypes.cast(ptr, ctypes.c_char_p).value
            if not raw_json:
                return {"ok": False, "tokens": []}
            return json.loads(raw_json.decode("utf-8"))
        finally:
            self._lib.mecari_bridge_free_str(ptr)


def get_mecari_bridge() -> Optional[MecariBridge]:
    """利用可能なら初期化済み MecariBridge シングルトンを返す。"""
    global _BRIDGE_INSTANCE, _BRIDGE_INIT_ATTEMPTED
    if _BRIDGE_INSTANCE is not None:
        return _BRIDGE_INSTANCE
    if _BRIDGE_INIT_ATTEMPTED:
        return None
    with _BRIDGE_LOCK:
        if _BRIDGE_INSTANCE is not None:
            return _BRIDGE_INSTANCE
        if _BRIDGE_INIT_ATTEMPTED:
            return None
        _BRIDGE_INIT_ATTEMPTED = True
        lib_path, model_path = _find_library_and_model()
        if not lib_path or not model_path:
            logger.debug(
                "Mecari bridge not found (lib=%s, model=%s). Falling back to Sudachi-only mode.",
                lib_path,
                model_path,
            )
            return None
        try:
            _BRIDGE_INSTANCE = MecariBridge(lib_path, model_path)
            logger.info("✨ [Mecari] ネイティブハイブリッド解析エンジンをロード完了 (%s)", model_path.name)
        except Exception as e:
            logger.warning("⚠️ [Mecari] ロードに失敗したため Sudachi 単独モードへフォールバックします: %s", e)
            _BRIDGE_INSTANCE = None
        return _BRIDGE_INSTANCE


def warmup_mecari() -> bool:
    """起動時のプリウォーム用。ロード成功時に True を返す。"""
    bridge = get_mecari_bridge()
    if bridge is None:
        return False
    try:
        bridge.analyze_raw("明日は天気です。")
        return True
    except Exception:
        return False


def is_mecari_available() -> bool:
    return get_mecari_bridge() is not None


def _build_sudachi_constraints(
    text: str,
    tokenize_fn: Optional[Callable[[], Tuple[Any, Any]]] = None,
) -> Tuple[str, List[Tuple[int, int]]]:
    """
    SudachiPy で高信頼な漢字読み制約 (begin_byte\tend_byte\thira_pron) と
    OOV 漢字スパン [(char_begin, char_end), ...] を生成する。
    - 1文字漢字の誤連濁 (例: 箱 -> バコ) や文脈語 (明日/後) は制約に含めない。
    """
    if not text or not _RE_CONTAINS_KANJI.search(text):
        return "", []
    if tokenize_fn is None:
        return "", []
    tokenizer, split_mode = tokenize_fn()
    if tokenizer is None or split_mode is None:
        return "", []

    try:
        tokens = tokenizer.tokenize(text, split_mode)
    except Exception:
        return "", []

    # 事前に各文字位置の累積 UTF-8 バイト長を計算 (O(N))
    byte_offsets = [0] * (len(text) + 1)
    b_acc = 0
    for idx, ch in enumerate(text):
        b_acc += len(ch.encode("utf-8"))
        byte_offsets[idx + 1] = b_acc

    lines: List[str] = []
    oov_kanji_spans: List[Tuple[int, int]] = []
    char_cursor = 0

    for tok in tokens:
        surf = tok.surface()
        pos_idx = text.find(surf, char_cursor)
        if pos_idx < 0:
            continue
        end_idx = pos_idx + len(surf)
        char_cursor = end_idx

        pos = tok.part_of_speech()
        pos0 = pos[0] if len(pos) > 0 else ""
        pos1 = pos[1] if len(pos) > 1 else ""

        if tok.is_oov():
            if _RE_CONTAINS_KANJI.search(surf):
                oov_kanji_spans.append((pos_idx, end_idx))
            continue

        if not _RE_CONTAINS_KANJI.search(surf):
            continue
        if pos0 in ("助詞", "助動詞", "記号", "補助記号", "空白", "接頭辞") or pos1 in ("数詞", "助数詞", "助数詞可能"):
            continue
        if surf in _CONTEXT_SENSITIVE_SURFACES:
            continue

        reading = tok.reading_form()
        if not reading or not _RE_VALID_KATAKANA.match(reading):
            continue
        hira = reading.translate(_KATA_TO_HIRA)

        # 1文字漢字かつ濁音始まり (箱 -> バコ等) は単漢字辞書側の連濁誤爆を防ぐため制約除外
        if len(surf) == 1 and _RE_VOICED_START.match(hira):
            continue

        if pos0 in ("名詞", "動詞", "形容詞", "形状詞", "副詞") and (len(surf) >= 2 or pos0 == "名詞"):
            lines.append(f"{byte_offsets[pos_idx]}\t{byte_offsets[end_idx]}\t{hira}")

    return "\n".join(lines), oov_kanji_spans


def _overlaps_any(cb: int, ce: int, spans: List[Tuple[int, int]]) -> bool:
    for sb, se in spans:
        if cb < se and ce > sb:
            return True
    return False


def analyze_hybrid(
    text: str,
    get_sudachi_fn: Optional[Callable[[], Tuple[Any, Any]]] = None,
    apply_reading_assist: bool = True,
) -> Optional[HybridAnalysisResult]:
    """
    Sudachi 制約付き mecari 解析を実行し、
    1) 原則漢字を保持しつつ英数字混在・OOV漢字のみを局所読み補助した local_text
    2) アクセント句境界 (^) に基づく分割可能位置 phrase_boundaries
    を返す。mecari 未導入時は None を返す。同一テキストは LRU キャッシュで O(1) 再利用する。
    """
    bridge = get_mecari_bridge()
    if bridge is None or not text:
        return None

    cache_key = (text, bool(apply_reading_assist))
    with _HYBRID_CACHE_LOCK:
        cached = _HYBRID_CACHE.get(cache_key)
        if cached is not None:
            _HYBRID_CACHE.move_to_end(cache_key)
            return cached

    # 解析中のどんな例外も呼び出し元 (チャンク分割・読み解決) へ漏らさず、従来経路へフォールバックさせる
    try:
        result = _analyze_hybrid_uncached(bridge, text, get_sudachi_fn, apply_reading_assist)
    except Exception as e:
        global _ANALYZE_ERROR_LOGGED
        if not _ANALYZE_ERROR_LOGGED:
            _ANALYZE_ERROR_LOGGED = True
            logger.warning("⚠️ [Mecari] 解析に失敗したため従来経路へフォールバックします (以降は debug 出力): %s", e)
        else:
            logger.debug("[Mecari] analyze failed: %s", e)
        return None
    if result is None:
        return None

    with _HYBRID_CACHE_LOCK:
        _HYBRID_CACHE[cache_key] = result
        _HYBRID_CACHE.move_to_end(cache_key)
        if len(_HYBRID_CACHE) > _HYBRID_CACHE_MAX:
            _HYBRID_CACHE.popitem(last=False)
    return result


def _analyze_hybrid_uncached(
    bridge: MecariBridge,
    text: str,
    get_sudachi_fn: Optional[Callable[[], Tuple[Any, Any]]],
    apply_reading_assist: bool,
) -> Optional[HybridAnalysisResult]:
    constraints_tsv, oov_kanji_spans = _build_sudachi_constraints(text, get_sudachi_fn)
    raw_res = bridge.analyze_raw(text, constraints_tsv)
    if not raw_res.get("ok"):
        return None

    raw_bytes, b2c = _build_byte_to_char_map(text)
    raw_tokens = raw_res.get("tokens") or []

    parsed_tokens: List[HybridToken] = []
    for rt in raw_tokens:
        ob = int(rt.get("orig_begin", 0))
        oe = int(rt.get("orig_end", 0))
        cb = b2c[min(ob, len(raw_bytes))]
        ce = b2c[min(oe, len(raw_bytes))]
        surf = text[cb:ce]
        parts = rt.get("parts") or []
        pron_hira = "".join(p.get("pron", "") for p in parts if p.get("pron") not in ("∅", "sil-m"))
        p_start = any(bool(p.get("phrase_start")) for p in parts)
        # mecari の accent type は「サブノード内で何拍目の後に下がるか」(0=下がり目なし)。
        # トークン先頭からの拍位置へ換算する (先行サブノードの拍数を足す)。
        acc_type = 0
        tok_moras = 0
        for p in parts:
            pr = p.get("pron", "")
            if pr in ("∅", "sil-m"):
                continue
            part_moras = count_kana_moras(pr)
            t = int(p.get("accent_type", 0) or 0)
            if t and acc_type == 0 and part_moras > 0:
                acc_type = tok_moras + min(t, part_moras)
            tok_moras += part_moras
        parsed_tokens.append(
            HybridToken(
                surface=surf,
                char_begin=cb,
                char_end=ce,
                pron_hira=pron_hira,
                phrase_start=p_start,
                accent_type=acc_type,
                moras=tok_moras,
                is_semiotic=bool(rt.get("semiotic", False)),
            )
        )

    # local_text 構築 (ギャップ・元表記を厳格維持しつつピンポイント読み補助のみ差し替え)
    out_pieces: List[str] = []
    raw_boundaries_on_out: List[int] = []
    raw_boundaries_on_orig: List[int] = []
    phrases_meta: List[Dict[str, Any]] = []
    cur_out_len = 0
    src_cursor = 0
    cur_phrase_surf: List[str] = []
    cur_phrase_pron: List[str] = []
    cur_phrase_acc = 0
    cur_phrase_moras = 0

    def _flush_phrase() -> None:
        nonlocal cur_phrase_acc, cur_phrase_moras
        if cur_phrase_surf:
            phrases_meta.append({
                "text": "".join(cur_phrase_surf),
                "pron_hira": "".join(cur_phrase_pron),
                "moras": cur_phrase_moras,
                "accent_type": cur_phrase_acc,
            })
            cur_phrase_surf.clear()
            cur_phrase_pron.clear()
            cur_phrase_acc = 0
            cur_phrase_moras = 0

    def _add_accent(t: HybridToken) -> None:
        # 句内で最初に現れた下がり目を「句頭からの拍位置」として採用する
        nonlocal cur_phrase_acc, cur_phrase_moras
        if t.accent_type and cur_phrase_acc == 0:
            cur_phrase_acc = cur_phrase_moras + t.accent_type
        cur_phrase_moras += t.moras

    n_tok = len(parsed_tokens)
    i = 0
    while i < n_tok:
        tok = parsed_tokens[i]

        # トークン前のギャップ (空白など) を維持
        if tok.char_begin > src_cursor:
            gap = text[src_cursor:tok.char_begin]
            out_pieces.append(gap)
            cur_out_len += len(gap)
            cur_phrase_surf.append(gap)

        # 直後のトークンと連続する「数字 + 半角英字」または「半角英字 + 数字」(例: 5s, 2D) を検出
        is_merged_alnum = False
        if (
            apply_reading_assist
            and i + 1 < n_tok
            and tok.char_end == parsed_tokens[i + 1].char_begin
            and (
                (_RE_IS_DIGITS_ONLY.match(tok.surface) and _RE_HAS_ASCII_ALPHA.search(parsed_tokens[i + 1].surface))
                or (_RE_HAS_ASCII_ALPHA.search(tok.surface) and _RE_IS_DIGITS_ONLY.match(parsed_tokens[i + 1].surface))
            )
        ):
            nxt = parsed_tokens[i + 1]
            if tok.phrase_start and cur_out_len > 0:
                _flush_phrase()
                raw_boundaries_on_out.append(cur_out_len)
                raw_boundaries_on_orig.append(tok.char_begin)
            combined_pron = (tok.pron_hira + nxt.pron_hira).strip()
            rep = combined_pron.translate(_HIRA_TO_KATA) if combined_pron else (tok.surface + nxt.surface)
            out_pieces.append(rep)
            cur_out_len += len(rep)
            cur_phrase_surf.append(rep)
            cur_phrase_pron.append(combined_pron)
            _add_accent(tok)
            _add_accent(nxt)
            src_cursor = nxt.char_end
            i += 2
            is_merged_alnum = True

        if is_merged_alnum:
            continue

        if tok.phrase_start and cur_out_len > 0:
            _flush_phrase()
            raw_boundaries_on_out.append(cur_out_len)
            raw_boundaries_on_orig.append(tok.char_begin)

        # 局所読み補助を適用するか判定 (原則: 漢字を残す)
        rep = tok.surface
        if apply_reading_assist and tok.pron_hira and not _RE_IS_PUNCT_OR_SPACE.match(tok.surface):
            has_ascii_alpha = bool(_RE_HAS_ASCII_ALPHA.search(tok.surface))
            is_oov_kanji = bool(
                _RE_CONTAINS_KANJI.search(tok.surface)
                and _overlaps_any(tok.char_begin, tok.char_end, oov_kanji_spans)
            )
            if has_ascii_alpha:
                # 5s -> エス / API 漏れ英字 -> カタカナ補助
                rep = tok.pron_hira.translate(_HIRA_TO_KATA)
            elif is_oov_kanji:
                # 辞書未登録の難読漢字のみひらがな補助
                rep = tok.pron_hira

        out_pieces.append(rep)
        cur_out_len += len(rep)
        cur_phrase_surf.append(rep)
        if tok.pron_hira:
            cur_phrase_pron.append(tok.pron_hira)
        _add_accent(tok)
        src_cursor = tok.char_end
        i += 1

    if src_cursor < len(text):
        tail = text[src_cursor:]
        out_pieces.append(tail)
        cur_out_len += len(tail)
        cur_phrase_surf.append(tail)

    _flush_phrase()

    local_text = "".join(out_pieces)
    # 昇順かつ重複・両端なしの境界位置リスト
    clean_boundaries = sorted({b for b in raw_boundaries_on_out if 0 < b < len(local_text)})
    clean_orig_boundaries = sorted({b for b in raw_boundaries_on_orig if 0 < b < len(text)})

    return HybridAnalysisResult(
        original_text=text,
        local_text=local_text,
        orig_phrase_boundaries=clean_orig_boundaries,
        phrase_boundaries=clean_boundaries,
        phrases=phrases_meta,
        constrained=bool(raw_res.get("constrained")),
    )
