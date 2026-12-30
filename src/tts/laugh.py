"""「笑」「w」をクローン音声の笑い声へ置き換えるための判定・タグ生成。

- 笑いの強さは投稿の原文から判定する (整形後は `www` が `わら` になり、連続数が失われるため)。
- 判定結果 `LaughPlan` は合成タスクの ContextVar で渡し、読み上げ本文は書き換えない。
  フォールバックで別話者になった場合は、従来どおりの読み方になる。
- タグは Irodori-TTS の頻出タグだけを使用する。タグ非対応エンジンには送られない (`raw_text` のみに入る)。
"""

from __future__ import annotations

import contextvars
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

LAUGH_SOURCE_TYPE = "laugh"
LEVEL_LIGHT = 1
LEVEL_BIG = 2
MAX_LAUGHS_PER_TEXT = 2
MAX_REFERENCE_CLIPS = 2
MAX_REFERENCE_SEC = 6.0

# 笑い方の種類 -> (軽い笑い, 大きい笑い)
_STYLE_TAGS: Dict[str, Tuple[str, str]] = {
    "": ("[soft breathy chuckle]", "[laughing]"),
    "breathy": ("[soft breathy chuckle]", "[breathy laugh]"),
    "giggle": ("[soft giggle]", "[giggling]"),
    "hearty": ("[chuckle]", "[laughing]"),
    "chuckle": ("[soft chuckle]", "[laughing]"),
}
_BIG_SPELLED = "あははっ"

_RE_NOISE = re.compile(r"https?://\S+|<a?:\w+:\d+>|<[@#][!&]?\d+>|`[^`]*`")
_RE_RAW_W = re.compile(r"(?<![A-Za-z0-9.:/_\-])(?:[wｗWＷ]{2,}(?![A-Za-z0-9.:/_\-])|[wｗ](?=$|[\s。、！？!?…]))")
_PAREN_LAUGH = r"[（(]\s*(?:爆笑|笑い?|わら)\s*[）)]"
# 「爆笑」「苦笑」などの熟語は単語として読み、文末の「笑」だけを笑い声にする
_BARE_LAUGH = r"(?<![爆苦微談失冷嘲大一])笑+(?=$|[\s。、！？!?…])"
_RE_WARAI = re.compile(rf"{_PAREN_LAUGH}|{_BARE_LAUGH}")
_RE_BIG_WARAI = re.compile(r"[（(]\s*爆笑\s*[）)]|笑{2,}")
# 整形後の w / わら。「笑う」「藁人形」などの「わら」を避けるため、原文に w があるときだけ使う
_RE_CLEANED_W = re.compile(r"(?<![A-Za-z0-9])[wｗ]+(?![A-Za-z0-9])|(?:わら)+(?![いうえおっびべじわ])")


@dataclass(frozen=True)
class LaughPlan:
    """1 発言分の笑い声の指定。"""

    level: int
    has_w: bool = False
    style: str = ""
    owner_id: int = 0
    sample_ids: Tuple[int, ...] = ()

    @property
    def tag(self) -> str:
        light, big = _STYLE_TAGS.get(self.style, _STYLE_TAGS[""])
        return f"{big}{_BIG_SPELLED}" if self.level >= LEVEL_BIG else light

    @property
    def signature(self) -> str:
        """キャッシュキー用。サンプルが入れ替われば別の音声として扱う。"""
        return f"{self.level}:{self.style}:{','.join(str(i) for i in self.sample_ids)}"


CURRENT_LAUGH_PLAN: contextvars.ContextVar[Optional[LaughPlan]] = contextvars.ContextVar(
    "ttsbot_current_laugh_plan", default=None
)


def detect_laugh(raw_message: str) -> Tuple[int, bool]:
    """投稿の原文から (笑いの強さ, w 系の笑いを含むか) を返す。0 は笑いなし。"""
    text = _RE_NOISE.sub(" ", str(raw_message or ""))
    w_runs = [len(m.group(0)) for m in _RE_RAW_W.finditer(text)]
    has_warai = bool(_RE_WARAI.search(text))
    if not w_runs and not has_warai:
        return 0, False
    big = max(w_runs, default=0) >= 3 or bool(_RE_BIG_WARAI.search(text))
    return (LEVEL_BIG if big else LEVEL_LIGHT), bool(w_runs)


def render_laugh_marks(text: str, plan: Optional[LaughPlan], mark: str) -> str:
    """本文中の笑い表現を `mark` へ置き換える。上限を超えた分と、連続した分は取り除く。"""
    if plan is None or plan.level <= 0:
        return text
    out = _RE_WARAI.sub(mark, text)
    if plan.has_w:
        out = _RE_CLEANED_W.sub(mark, out)
    out = re.sub(rf"{re.escape(mark)}(?:\s*{re.escape(mark)})+", mark, out)
    head, *rest = out.split(mark)
    if len(rest) > MAX_LAUGHS_PER_TEXT:
        rest = rest[: MAX_LAUGHS_PER_TEXT - 1] + ["".join(rest[MAX_LAUGHS_PER_TEXT - 1:])]
    return mark.join([head, *rest])


def dominant_style(samples: Sequence[Dict[str, Any]]) -> str:
    """収集済みの笑い声で最も多い種類 (品質で重み付け) を返す。"""
    score: Dict[str, float] = defaultdict(float)
    for s in samples:
        style = str(s.get("style") or "")
        if style in _STYLE_TAGS and style:
            score[style] += max(0.1, float(s.get("quality_score") or 0.0))
    return max(score, key=lambda k: score[k]) if score else ""


def pick_reference_ids(samples: Sequence[Dict[str, Any]], level: int, style: str) -> Tuple[int, ...]:
    """参照に加える笑い声を選ぶ。大きい笑いは長いもの、軽い笑いは短いものを優先する。"""
    def _dur(s: Dict[str, Any]) -> float:
        return float(s.get("duration_sec") or 0.0)

    ranked: List[Dict[str, Any]] = sorted(
        samples,
        key=lambda s: (
            str(s.get("style") or "") == style,
            _dur(s) if level >= LEVEL_BIG else -_dur(s),
            int(s.get("id") or 0),
        ),
        reverse=True,
    )
    picked: List[int] = []
    total = 0.0
    for s in ranked:
        if len(picked) >= MAX_REFERENCE_CLIPS:
            break
        if picked and total + _dur(s) > MAX_REFERENCE_SEC:
            continue
        picked.append(int(s["id"]))
        total += _dur(s)
    return tuple(picked)


async def build_laugh_plan(db: Any, owner_id: int, level: int, has_w: bool, is_owner: bool) -> Optional[LaughPlan]:
    """笑いを含む発言の `LaughPlan` を作る。本人が機能を OFF にしていれば None。

    共有相手が使う場合は汎用の笑いだけにし、本人の笑い声サンプルは使わない。
    """
    if level <= 0:
        return None
    profile = await db.get_voice_clone_profile(int(owner_id))
    if not profile or not int(profile.get("laugh_enabled", 1) or 0):
        return None
    if not is_owner:
        return LaughPlan(level=level, has_w=has_w, owner_id=int(owner_id))
    rows = await db.list_voice_clone_samples(int(owner_id))
    laughs = [r for r in rows if str(r.get("source_type") or "") == LAUGH_SOURCE_TYPE]
    style = dominant_style(laughs)
    return LaughPlan(
        level=level,
        has_w=has_w,
        style=style,
        owner_id=int(owner_id),
        sample_ids=pick_reference_ids(laughs, level, style),
    )
