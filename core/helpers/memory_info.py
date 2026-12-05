"""读容器真实内存上限（cgroup v2 / v1），并把 SQLite 实际生效的 PRAGMA 取回来。

为什么要这个：面板的 `limits.memory` 只是**申请值**，容器真正能吃到多少由 cgroup 决定。
容量规划（缓存预算、mmap、peer 缓存）必须按 cgroup 的上限来，否则一开大就被 OOM kill。
线上曾经只能靠猜（/healthz 里 psutil 报的是宿主 64GB，会把人骗得很惨）。
"""
import logging
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_CGROUP_V2_MAX = "/sys/fs/cgroup/memory.max"
_CGROUP_V2_CURRENT = "/sys/fs/cgroup/memory.current"
_CGROUP_V1_MAX = "/sys/fs/cgroup/memory/memory.limit_in_bytes"
_CGROUP_V1_USAGE = "/sys/fs/cgroup/memory/memory.usage_in_bytes"
_PROC_MEMINFO = "/proc/meminfo"
_UNLIMITED_SENTINEL = 1 << 60


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def _read_int(path: str) -> Optional[int]:
    raw = _read_text(path)
    if raw is None or raw == "max":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _meminfo_kb(key: str) -> Optional[int]:
    raw = _read_text(_PROC_MEMINFO)
    if not raw:
        return None
    for line in raw.splitlines():
        if line.startswith(key + ":"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return int(parts[1])
                except ValueError:
                    return None
    return None


def read_memory_info() -> Dict[str, Any]:
    """返回 {limit_mb, used_mb, source, host_total_mb, host_available_mb}。

    * `source=cgroup_v2/v1` → limit_mb 是容器真上限，**规划就该按它来**
    * `source=meminfo` → 没读到 cgroup（裸机/无权限），limit 退化成主机总量
    """
    info: Dict[str, Any] = {"source": "unknown", "limit_mb": None, "used_mb": None}

    limit = _read_int(_CGROUP_V2_MAX)
    if limit and limit < _UNLIMITED_SENTINEL:
        info["source"] = "cgroup_v2"
        info["limit_mb"] = round(limit / 2**20, 1)
        current = _read_int(_CGROUP_V2_CURRENT)
        if current:
            info["used_mb"] = round(current / 2**20, 1)
    else:
        limit = _read_int(_CGROUP_V1_MAX)
        if limit and limit < _UNLIMITED_SENTINEL:
            info["source"] = "cgroup_v1"
            info["limit_mb"] = round(limit / 2**20, 1)
            usage = _read_int(_CGROUP_V1_USAGE)
            if usage:
                info["used_mb"] = round(usage / 2**20, 1)

    total_kb = _meminfo_kb("MemTotal")
    avail_kb = _meminfo_kb("MemAvailable")
    if total_kb:
        info["host_total_mb"] = round(total_kb / 1024, 1)
    if avail_kb:
        info["host_available_mb"] = round(avail_kb / 1024, 1)

    if info["limit_mb"] is None and total_kb:
        info["source"] = "meminfo"
        info["limit_mb"] = round(total_kb / 1024, 1)

    # 换算一个「可用于缓存」的建议值：真上限的 40%，封顶 4GB
    limit_mb = info.get("limit_mb") or 0
    info["suggested_cache_budget_mb"] = int(min(limit_mb * 0.4, 4096)) if limit_mb else 0
    return info


# --------------------------------------------------------------------------
# SQLite 实际生效档位（证明 .env 里的档位真的生效了，而不是「部署了但没生效」）
# --------------------------------------------------------------------------
_pragma_cache: Dict[str, Any] = {"at": 0.0, "value": {}}
_PRAGMA_CACHE_TTL = 30.0


# 这些 PRAGMA 是**每连接**的，所以必须从池里借一条真连接来读，
# 不能用 `SELECT * FROM pragma_xxx`（不是所有 SQLite 构建都提供这些表值函数，
# 线上实测 `no such table: pragma_mmap_size`）。
_PRAGMA_QUERIES = {
    "cache_size": "PRAGMA cache_size",
    "mmap_size": "PRAGMA mmap_size",
    "temp_store": "PRAGMA temp_store",
    "journal_mode": "PRAGMA journal_mode",
}


def _format_pragmas(raw: Dict[str, Any]) -> Dict[str, Any]:
    """把 PRAGMA 原始值翻成人看的档位。cache_size 负数 = KB。"""
    out: Dict[str, Any] = {}
    cache_raw = raw.get("cache_size")
    if cache_raw is not None:
        out["cache_mb"] = round(abs(int(cache_raw)) / 1024, 1)
    mmap_raw = raw.get("mmap_size")
    if mmap_raw is not None:
        out["mmap_mb"] = round(int(mmap_raw) / 2**20, 1)
    temp_raw = raw.get("temp_store")
    if temp_raw is not None:
        out["temp_store"] = {"2": "MEMORY", "1": "FILE", "0": "DEFAULT"}.get(str(temp_raw), str(temp_raw))
    journal_raw = raw.get("journal_mode")
    if journal_raw is not None:
        out["journal_mode"] = str(journal_raw).upper()
    return out


def _read_pragmas_sync(engine) -> Dict[str, Any]:
    from sqlalchemy import text
    with engine.connect() as conn:
        raw = {}
        for name, sql in _PRAGMA_QUERIES.items():
            row = conn.execute(text(sql)).fetchone()
            if row is not None:
                raw[name] = row[0]
    return _format_pragmas(raw)


async def _read_pragmas_async(engine) -> Dict[str, Any]:
    from sqlalchemy import text
    async with engine.connect() as conn:
        raw = {}
        for name, sql in _PRAGMA_QUERIES.items():
            row = (await conn.execute(text(sql))).fetchone()
            if row is not None:
                raw[name] = row[0]
    return _format_pragmas(raw)


def read_sqlite_pragmas(force: bool = False) -> Dict[str, Any]:
    """同步取主库档位（热词库是 async 引擎，见 read_sqlite_pragmas_async）。"""
    now = time.monotonic()
    if not force and _pragma_cache["value"] and now - _pragma_cache["at"] < _PRAGMA_CACHE_TTL:
        return dict(_pragma_cache["value"])

    snapshot: Dict[str, Any] = {}
    try:
        from core.db_factory import DbFactory
        snapshot["forward"] = _read_pragmas_sync(DbFactory.get_engine())
    except Exception as exc:
        snapshot["forward"] = {"error": "%s: %s" % (type(exc).__name__, exc)}

    _pragma_cache["at"] = now
    _pragma_cache["value"] = dict(snapshot)
    return snapshot


async def read_sqlite_pragmas_async(force: bool = False) -> Dict[str, Any]:
    """主库 + 热词库的档位。热词库是 AsyncEngine，必须在协程里 await 借连接，
    直接拿 `.sync_engine` 会 `MissingGreenlet`（线上实测）。"""
    now = time.monotonic()
    if not force and _pragma_cache["value"] and now - _pragma_cache["at"] < _PRAGMA_CACHE_TTL:
        return dict(_pragma_cache["value"])

    snapshot: Dict[str, Any] = {}
    try:
        from core.db_factory import DbFactory
        snapshot["forward"] = _read_pragmas_sync(DbFactory.get_engine())
    except Exception as exc:
        snapshot["forward"] = {"error": "%s: %s" % (type(exc).__name__, exc)}

    try:
        from core.db_factory import DbFactory
        snapshot["hotwords"] = await _read_pragmas_async(DbFactory.get_hotword_async_engine())
    except Exception as exc:
        snapshot["hotwords"] = {"error": "%s: %s" % (type(exc).__name__, exc)}

    _pragma_cache["at"] = now
    _pragma_cache["value"] = dict(snapshot)
    return snapshot
