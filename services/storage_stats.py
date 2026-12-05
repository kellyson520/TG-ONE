"""存储占用观测 —— 给「系统设置中心」提供真实数字，不再有 Unknown。

为什么单独成模块
----------------
1. 目录体积要靠遍历，几百 MB 的 data/ 在事件循环里直接算会卡住所有转发，必须
   下沉到线程池（asyncio.to_thread）。
2. 每个面板刷新都全量扫一遍是浪费，加个 TTL 缓存（默认 60s）。
3. **不许再返回 'Unknown'**：量不出来就把原因带上（哪个路径、什么异常），
   让面板显示「读取失败: PermissionError」而不是一个黑箱。

线上背景：系统中心曾长期显示「存储占用: Unknown」，原因是渲染层读的是
`data['db_size']`，而数据层从来没提供过这个键 —— 一个永远不存在的字段被当成默认值
静默吞掉，用户看到的就只有 Unknown。
"""
from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.logging import get_logger

logger = get_logger(__name__)

MB = 1024 * 1024

_DEFAULT_TTL_SECONDS = 60.0
_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _human(size_bytes: Optional[float]) -> str:
    """字节 → 人类可读。None 视为 0，绝不返回 Unknown。"""
    if size_bytes is None:
        return "0 B"
    size = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


def _dir_size(path: Path) -> Tuple[int, int, List[str]]:
    """遍历目录求体积，返回 (总字节, 文件数, 错误列表)。

    错误不抛 —— 个别文件没权限不该让整个面板挂掉，但要**如实上报**。
    """
    total = 0
    files = 0
    errors: List[str] = []
    if not path.exists():
        return 0, 0, [f"路径不存在: {path}"]
    for root, dirs, filenames in os.walk(path, onerror=lambda e: errors.append(str(e))):
        for name in filenames:
            fp = os.path.join(root, name)
            try:
                st = os.stat(fp)
            except OSError as e:
                if len(errors) < 5:
                    errors.append(f"{fp}: {e}")
                continue
            total += st.st_size
            files += 1
    return total, files, errors


def _db_files() -> List[Path]:
    """主库及常见附属文件（WAL/SHM），这些同样是磁盘占用。"""
    candidates: List[Path] = []
    try:
        from core.config import settings

        db_url = str(getattr(settings, "DATABASE_URL", "") or "")
        if db_url.startswith("sqlite"):
            raw = db_url.split("///")[-1]
            base = Path(raw)
            if not base.is_absolute():
                base = Path.cwd() / base
            candidates.append(base)
    except Exception as e:  # pragma: no cover - 配置异常时不影响其它统计
        logger.debug("解析 DATABASE_URL 失败: %r", e)

    out: List[Path] = []
    for base in candidates:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(base) + suffix)
            if p.exists():
                out.append(p)
    return out


def _collect(base_dir: Path) -> Dict[str, Any]:
    """真正干活的部分（在线程池里跑）。"""
    started = time.perf_counter()
    errors: List[str] = []

    data_bytes, data_files, data_errors = _dir_size(base_dir)
    errors.extend(data_errors)

    db_bytes = 0
    db_detail: Dict[str, int] = {}
    for p in _db_files():
        try:
            size = p.stat().st_size
        except OSError as e:
            errors.append(f"{p}: {e}")
            continue
        db_bytes += size
        db_detail[p.name] = size

    disk_total = disk_used = disk_free = None
    try:
        import psutil

        usage = psutil.disk_usage(str(base_dir if base_dir.exists() else Path.cwd()))
        disk_total, disk_used, disk_free = usage.total, usage.used, usage.free
    except Exception as e:
        errors.append(f"disk_usage: {e}")

    return {
        "data_dir": str(base_dir),
        "data_bytes": data_bytes,
        "data_mb": round(data_bytes / MB, 2),
        "data_files": data_files,
        "db_bytes": db_bytes,
        "db_mb": round(db_bytes / MB, 2),
        "db_files": db_detail,
        "disk_total_bytes": disk_total,
        "disk_used_bytes": disk_used,
        "disk_free_bytes": disk_free,
        "data_human": _human(data_bytes),
        "db_human": _human(db_bytes),
        "disk_free_human": _human(disk_free),
        "errors": errors,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        "measured_at": int(time.time()),
    }


async def get_storage_snapshot(base_dir: Optional[Path] = None, ttl_seconds: float = _DEFAULT_TTL_SECONDS) -> Dict[str, Any]:
    """带 TTL 缓存的存储快照。遍历在线程池里做，不阻塞事件循环。"""
    if base_dir is None:
        try:
            from core.config import settings

            base_dir = Path(str(getattr(settings, "DATA_DIR", "./data")))
        except Exception:
            base_dir = Path("./data")

    key = str(base_dir)
    now = time.monotonic()
    cached = _cache.get(key)
    if cached and now - cached[0] < ttl_seconds:
        return cached[1]

    snapshot = await asyncio.to_thread(_collect, base_dir)
    _cache[key] = (now, snapshot)
    if snapshot["errors"]:
        logger.warning("存储统计有 %d 项读取失败: %s", len(snapshot["errors"]), snapshot["errors"][:3])
    return snapshot


def clear_cache() -> None:
    _cache.clear()


def format_storage_summary(snapshot: Dict[str, Any]) -> str:
    """给面板用的一行摘要：`1.2 GB（DB 820.0 MB）· 剩余 8.3 GB`。

    任何一项量不出来时，附上原因，绝不显示 Unknown。
    """
    parts = [snapshot.get("data_human") or _human(snapshot.get("data_bytes"))]
    db_human = snapshot.get("db_human")
    if db_human:
        parts.append(f"DB {db_human}")
    line = parts[0] if len(parts) == 1 else f"{parts[0]}（{parts[1]}）"

    if snapshot.get("disk_free_bytes") is not None:
        line += f" · 剩余 {snapshot['disk_free_human']}"
    if snapshot.get("errors"):
        line += f" · {len(snapshot['errors'])} 项读取失败"
    return line
