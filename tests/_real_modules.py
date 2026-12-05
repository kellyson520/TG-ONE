"""从 sys.modules 的 MagicMock 污染里取回真实模块。

背景（CI 事故 2026-12-05）
-------------------------
`tests/unit/handlers/conftest.py` 在 import 期把几个真实模块替换成 MagicMock 且
**永不恢复**：

    for m in ["core.helpers.realtime_stats", "services.network.bot_heartbeat",
              "core.helpers.forward_recorder", "core.helpers.env_config"]:
        sys.modules[m] = MagicMock()

同一个 pytest 进程里，这些目录**之后**才 import 的用例拿到的就是 Mock：调用不报错、
什么都不做。表现极具迷惑性 —— 文件单独跑全绿，和 handlers 用例同 worker 跑就全红。

用法（放在测试文件顶部，import 目标模块之前）
--------------------------------------------
    from tests._real_modules import ensure_real

    forward_recorder = ensure_real("core.helpers.forward_recorder")

不要试图在 root conftest 里全局清 Mock：那会让**依赖 Mock** 的用例失去 Mock，
反而制造更多红灯（试过，35 个失败）。按文件按需取回才安全 —— 因为 handlers 的
模块对象已经被引用在它们自己的 import 里，删 sys.modules 不影响那些引用。
"""
import importlib
import sys
from unittest.mock import MagicMock


def ensure_real(name: str):
    """确保 `name` 指向真实模块（如果被人换成了 MagicMock 就重新导入）。"""
    current = sys.modules.get(name)
    if isinstance(current, MagicMock):
        del sys.modules[name]
    return importlib.import_module(name)


def is_mocked(name: str) -> bool:
    """诊断用：这个模块当前是不是 Mock。"""
    return isinstance(sys.modules.get(name), MagicMock)
