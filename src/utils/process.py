"""外部プログラムを、時間を区切って安全に実行する。"""

from __future__ import annotations

import asyncio
import os
import signal
import tempfile
from typing import Optional, Sequence, Tuple


async def run_limited(cmd: Sequence[str], timeout: float, cwd: Optional[str] = None) -> Tuple[int, bytes, bytes]:
    """シェルを介さずに実行する。時間切れと取り消しのときは子プロセスごと止める。"""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        # Bot トークンなどの環境変数を外部プログラムへ渡さない
        env={"PATH": os.environ.get("PATH", os.defpath), "HOME": cwd or tempfile.gettempdir(), "LANG": "C.UTF-8"},
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
        return int(proc.returncode or 0), out, err
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
