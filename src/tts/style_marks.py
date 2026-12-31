"""投稿の中の「（小声）」「（叫び）」などを、ボイスクローンの話し方の指示に変える。

- 印の後ろに文が続くときは、次の印までをその話し方で読む。文の終わりにある印は、直前の 1 文にかかる。
- 「（泣）」「（棒）」は文の後ろに付ける書き方が普通なので、前に文があればその文にかける。
- タグは Irodori-TTS 用の `raw_text` だけに入る。ほかのエンジンと既定の話者では、印を取り除いて普通に読む。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

# 話し方 -> (書き方, タグの付け方)
_STYLES: Dict[str, Tuple[Tuple[str, ...], str]] = {
    "whisper": (("小声", "こごえ", "ささやき", "囁き", "ひそひそ"), "<whisper>{}</whisper>"),
    "shout": (("叫び", "叫ぶ", "大声", "絶叫", "シャウト"), "<forceful>[shouting loudly]{}</forceful>"),
    "fast": (("早口",), "<fast>{}</fast>"),
    "slow": (("ゆっくり",), "<slow>{}</slow>"),
    "sleepy": (("眠い", "ねむい", "眠そう", "寝ぼけ"), "[sleepy, yawning]{}"),
    "crying": (("泣", "泣き", "号泣", "涙声"), "[crying, sobbing voice]{}"),
    "robot": (("棒", "棒読み"), "[robotic, monotone, flat]{}"),
    "": (("普通", "ふつう", "通常"), "{}"),  # ここから元の話し方に戻す
}
_NAME_TO_STYLE = {name: style for style, (names, _fmt) in _STYLES.items() for name in names}
_ATTACH_TO_PREVIOUS = frozenset({"crying", "robot"})
WHISPER_VOLUME = 0.65  # エンジンが音量をそろえて返すため、小声は再生時に下げる

_RE_MARK = re.compile(
    r"\s*[（(]\s*(" + "|".join(sorted(map(re.escape, _NAME_TO_STYLE), key=len, reverse=True)) + r")\s*[）)]\s*"
)
_END = "。！？!?…\n"
_RE_LAST_SENTENCE = re.compile(rf"[^{_END}]*[{_END}\s]*$")
_RE_TRAILING_END = re.compile(rf"[{_END}\s]*")

Segment = Tuple[str, str]  # (本文, 話し方)


def split_styles(text: str) -> List[Segment]:
    """印の位置で区切り、(本文, 話し方) の並びにする。印は本文に残らない。"""
    segments: List[Segment] = []
    style, pos = "", 0
    for m in _RE_MARK.finditer(text):
        before, new = text[pos:m.start()], _NAME_TO_STYLE[m.group(1)]
        pos = m.end()
        tail = _RE_TRAILING_END.match(text, pos).group(0)
        at_end = bool(tail) or pos == len(text)
        mid_sentence = re.search(r"\w", before[-1:]) is not None
        if re.search(r"\w", before) and (at_end or (new in _ATTACH_TO_PREVIOUS and before[-1] not in _END)):
            last = _RE_LAST_SENTENCE.search(before)
            if last.start() > 0:
                segments.append((before[:last.start()], style))
            segments.append((last.group(0) + (tail or ("。" if pos < len(text) else "")), new))
            pos += len(tail)
            continue
        if before:
            # 印がなくなると前後の言葉がつながって聞こえるため、短い間を入れる
            segments.append((before + ("、" if mid_sentence else ""), style))
        style = new
    if text[pos:]:
        segments.append((text[pos:], style))
    return segments


def has_style_mark(text: str) -> bool:
    return _RE_MARK.search(text or "") is not None


def strip_style_marks(text: str) -> str:
    """印を取り除く。印だけの投稿は、読む言葉がなくなるためそのまま返す。"""
    if not has_style_mark(text):
        return text
    plain = "".join(body for body, _style in split_styles(text)).strip()
    return plain if re.search(r"\w", plain) else text


def apply_styles(text: str, max_len: int) -> str:
    """印を Irodori-TTS のタグに置き換える。文字数上限を超える場合は印だけを取り除く。"""
    plain = strip_style_marks(text)
    if plain == text:
        return text
    out: List[str] = []
    for body, style in split_styles(text):
        if not re.search(r"\w", body):
            out.append(body)
            continue
        if style == "shout":  # 「！」があると、声の張りが安定して出る
            body = body.rstrip("。 ")
            body = body if body[-1] in "！!？?" else f"{body}！"
        out.append(_STYLES[style][1].format(body))
    tagged = "".join(out).strip()
    return tagged if len(tagged) <= max_len else plain


def is_whisper_only(text: str) -> bool:
    """読み上げる部分がすべて小声か。"""
    spoken = [style for body, style in split_styles(text) if re.search(r"\w", body)]
    return bool(spoken) and all(s == "whisper" for s in spoken)


def carry_styles(chunks: List[Any]) -> List[Any]:
    """ピー音や効果音で分けた後ろの部分にも、同じ話し方を引き継ぐ。印だけになった部分は除く。"""
    style, out = "", []
    for ch in chunks:
        if ch.is_beep or not (style or has_style_mark(ch.text)):
            out.append(ch)
            continue
        text = f"（{_STYLES[style][0][0]}）{ch.text}" if style else ch.text
        marked = split_styles(text + "\ue101")  # 末尾の目印にかかる話し方が、次の部分へ続く話し方になる
        style = marked[-1][1]
        if re.search(r"\w", "".join(b for b, _s in marked)):
            ch.text = text
            out.append(ch)
    return out or chunks
