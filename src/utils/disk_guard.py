"""ディスクの空き容量に合わせてキャッシュの上限を決める。Bot 本体と待機中の Watchdog が共用する (軽量に保つこと)"""
import shutil
from pathlib import Path
from typing import Tuple, Union


def min_free_reserve_bytes(disk_total: int) -> int:
    """最低限残すべき空き容量 (通常: max(3GB, 総容量の10%)、20GB 以下の小容量ディスクでは max(512MB, 15%))"""
    if disk_total <= 20 * (1024 ** 3):
        return max(512 * (1024 ** 2), int(disk_total * 0.15))
    return max(3 * (1024 ** 3), int(disk_total * 0.10))


def is_disk_tight(directory: Union[str, Path]) -> bool:
    """ディスクの空きが、残すべき容量を下回っているか"""
    path = Path(directory)
    try:
        usage = shutil.disk_usage(path if path.exists() else path.parent)
        return usage.total > 0 and usage.free < min_free_reserve_bytes(usage.total)
    except Exception:
        return False


def calculate_effective_cache_limits(
    directory: Union[str, Path],
    configured_max_bytes: int,
    configured_target_bytes: int,
    current_cache_size_bytes: int = 0
) -> Tuple[int, int]:
    """
    対象ディレクトリのディスク空き容量 (shutil.disk_usage) に基づき、
    OSやDBを圧迫しない実効キャッシュ上限 (effective_max_bytes, effective_target_bytes) を動的算出。
    """
    target_path = Path(directory)
    check_path = target_path if target_path.exists() else target_path.parent
    try:
        usage = shutil.disk_usage(check_path)
        disk_total = usage.total
        disk_free = usage.free
        if disk_total <= 0:
            return configured_max_bytes, configured_target_bytes

        min_free_reserve = min_free_reserve_bytes(disk_total)

        # キャッシュが使用可能な実質上限 = 現在のキャッシュ使用量 + (現在の空き容量 - 安全マージン)
        max_usable_for_dir = max(64 * (1024 ** 2), current_cache_size_bytes + disk_free - min_free_reserve)
        effective_max = min(configured_max_bytes, max_usable_for_dir)
        ratio = (configured_target_bytes / float(configured_max_bytes)) if configured_max_bytes > 0 else 0.85
        ratio = max(0.5, min(0.95, ratio))
        effective_target = min(configured_target_bytes, int(effective_max * ratio))
        return effective_max, effective_target
    except Exception:
        return configured_max_bytes, configured_target_bytes
