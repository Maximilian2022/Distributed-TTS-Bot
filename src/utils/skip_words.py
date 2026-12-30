"""読み上げキャンセル用ショートカットワード (「；：」など) の正規化と判定。"""

import unicodedata
from typing import Any, Dict, List

DEFAULT_SKIP_WORDS = ("；：",)
MAX_SKIP_WORDS = 10
MAX_SKIP_WORD_LENGTH = 20


def _key(word: str) -> str:
    return unicodedata.normalize("NFKC", word.strip()).casefold()


def normalize_skip_words(words: Any) -> List[str]:
    """設定値を整える。全角・半角や大文字・小文字だけが違う語は 1 つにまとめる。"""
    out: Dict[str, str] = {}
    for w in words if isinstance(words, (list, tuple)) else []:
        w = w.strip()[:MAX_SKIP_WORD_LENGTH] if isinstance(w, str) else ""
        if w:
            out.setdefault(_key(w), w)
    return list(out.values())[:MAX_SKIP_WORDS]


def is_skip_word(content: str, words: Any) -> bool:
    """投稿全体がキャンセル用ワードと一致するか (文中に含まれるだけでは一致しない)。"""
    if not content or len(content) > MAX_SKIP_WORD_LENGTH * 2:
        return False
    key = _key(content)
    return bool(key) and key in {_key(w) for w in words or []}
