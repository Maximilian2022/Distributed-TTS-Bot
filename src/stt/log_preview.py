"""会話の内容をログに残さないための表示。"""

from typing import Any

_HEAD = 4


def log_preview(text: Any) -> str:
    """動作確認に足りる先頭の数文字と、全体の文字数だけを返す。"""
    s = str(text or "").replace("\n", " ")
    return f"{s[:_HEAD]}{'…' if len(s) > _HEAD else ''} ({len(s)}文字)"
