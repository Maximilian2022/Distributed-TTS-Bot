"""マイボイスクローンの「テンション」設定。投稿の内容に合う話し方の指示を Irodori-TTS のタグで付ける。

- 既定は自動 (`auto`)。原文のはっきりした手がかり (「！！」「よっしゃ」「おやすみ」など) から話し方を選ぶ。
- 選んだ話し方は合成タスクの ContextVar で渡し、読み上げ本文は書き換えない。
  タグは `raw_text` だけに入るため、Irodori 以外のエンジンや既定話者の読み方は変わらない。
"""

from __future__ import annotations

import contextvars
import re
from typing import Any, Dict, Optional, Tuple

TENSION_AUTO = "auto"
TENSION_NORMAL = "normal"
TENSION_LABELS: Dict[str, str] = {
    TENSION_AUTO: "自動（内容に合わせる）",
    "hype": "ハイテンション",
    "cheerful": "明るめ",
    TENSION_NORMAL: "ふつう（指示なし）",
    "calm": "落ち着き",
}

# 話し方 -> タグの付け方。`<forceful>` は声の高さと張りがはっきり上がるため、強い興奮だけに使う
_MOOD_FORMATS: Dict[str, str] = {
    "hype": "<forceful>[excited, energetic]{}</forceful>",
    "excited": "[excited, energetic]{}",
    "cheerful": "[cheerful and energetic]{}",
    "amused": "[amused, playful]{}",
    "surprised": "[surprised]{}",
    "angry": "[angry, frustrated]{}",
    "sad": "[dejected, sad]{}",
    "calm": "[calm, gentle]{}",
    "casual": "[casual, lively]{}",
}

_RE_NOISE = re.compile(r"https?://\S+|<a?:\w+:\d+>|<[@#][!&]?\d+>|`[^`]*`")
_NOT_NEGATED = r"(?!\s*(?:じゃ|では|くな|でもな))"
# 上から順に判定する。読み違えると不自然になるため、意味の分かれる語 (「辛い」「😭」など) は入れない
_CUES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("angry", re.compile(r"[😡🤬💢]|ふざけ(?:んな|るな)|(?:むか|ムカ)つく|イライラする|腹立つ|許せん|許せない")),
    ("sad", re.compile(r"[😢😞😔]|悲しい|かなしい|つらい|つれぇ|しんどい|泣きそう|落ち込[むん]|へこむ|寂しい|さみしい|ぴえん")),
    ("surprised", re.compile(r"[!！][?？]|[?？][!！]|^え[っぇえ]|(?:まじ|マジ)(?:か(?!ら)|で?\s*(?:[?？]|$))|(?:うそ|嘘)でしょ|びっくり")),
    ("hype", re.compile(r"[!！]{2}|よっしゃ|う[おぉ]{2,}|(?:きた|キタ)[ーぁ]|[🔥🥳]")),
    ("excited", re.compile(rf"(?:やば|ヤバ)(?:い|す|っ|[ーぁあ]){_NOT_NEGATED}|(?:すげ|スゲ)[ぇえーっ]|最高(?![気値記裁温齢峰速級学位額]){_NOT_NEGATED}|めっちゃ|やった[ーぁ〜]")),
    ("cheerful", re.compile(
        rf"[!！♪🎉😊😆🥰]|(?:嬉|うれ)し(?:い|かった){_NOT_NEGATED}|楽し(?:い|かった|み){_NOT_NEGATED}|ありがと|おめでと"
    )),
    ("calm", re.compile(r"おやすみ|お疲れ|おつかれ|お大事に|ゆっくり休|無理しないで")),
)

CURRENT_MOOD: contextvars.ContextVar[str] = contextvars.ContextVar("ttsbot_current_clone_mood", default="")


def normalize_tension(value: Any) -> str:
    """保存値を既知の設定へ丸める。不明な値は自動にする。"""
    return value if isinstance(value, str) and value in TENSION_LABELS else TENSION_AUTO


def detect_mood(raw_message: str, laughing: bool = False) -> str:
    """投稿の原文から話し方を選ぶ。笑いを含むときは、怒りや悲しみの語があっても冗談とみなす。"""
    text = _RE_NOISE.sub(" ", str(raw_message or "")).strip()
    for mood, pattern in _CUES:
        if laughing and mood in ("angry", "sad", "calm"):
            continue
        if pattern.search(text):
            return mood
    return "amused" if laughing else "casual"


def resolve_mood(profile: Optional[Dict[str, Any]], raw_message: str, laughing: bool = False) -> str:
    """プロファイルのテンション設定から、この発言の話し方を決める。空文字は指示なし。"""
    tension = normalize_tension((profile or {}).get("tension"))
    if tension == TENSION_AUTO:
        return detect_mood(raw_message, laughing)
    return "" if tension == TENSION_NORMAL else tension


def apply_mood(text: str, mood: str, max_len: int) -> str:
    """整形済みの本文に話し方のタグを付ける。文字数上限を超える場合は付けない。"""
    fmt = _MOOD_FORMATS.get(mood)
    if not text or fmt is None:
        return text
    # 「！」があると強調が安定して効く。笑い声のタグや句読点で終わる文には足さない
    body = f"{text}！" if mood == "hype" and re.search(r"\w$", text) else text
    tagged = fmt.format(body)
    return tagged if len(tagged) <= max_len else text
