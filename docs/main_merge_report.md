# sync/prod-20261126 → main 合并报告

- 合并提交（含全部代码与冲突解决）：**`6c928f0cabfc977f2d893b2ad4257a26279fa666`**
- 父提交：`79df0f0`（origin/main）+ `ffcfcf4`（sync/prod-20261126，本次合并的 HEAD）
- 规模：`209 files changed, 18210 insertions(+), 9746 deletions(-)`
- 方式：`git merge --no-ff`，**未使用任何 force push**，`sync/prod-20261126` 分支未被修改
- 本报告文件本身由合并之后的 docs 提交引入；最终推送的 HEAD sha 见交付说明中的 `git rev-parse HEAD` 输出。

> 报告里的 "最终 HEAD" 与合并提交 `6c928f0` 是两个东西：`6c928f0` 是真正把 sync 带进 main 的那一个提交，docs 提交只追加本文件。

---

## 1. 冲突文件逐个说明

### 1.1 `core/helpers/batch_sink.py`（2 处冲突）— 纯注释差异

两边**代码逐字相同**（都是 `TaskQueue.__table__` + `executemany` + `or_(running, pending)` + 全 `bindparam`），
差异只在解释「为什么这么写」的注释措辞。

**解法**：合成一份注释。
- 第 1 处：保留 main 的「两个坑」编号结构（① ORM 实体 vs Core 表对象、② expanding/literal 参数），
  并补上 sync 记录的具体异常名 `No primary key value supplied`。
- 第 2 处：保留 main 的 `.where(or_(...))` 代码行，前面接上 sync 关于
  `InvalidRequestError: 'expanding' not supported` 与「`executemany` 下不允许混入字面量」的说明。

**保留逻辑**：两边逻辑等价，合并不丢任何信息。

### 1.2 `core/helpers/sqlite_config.py`（1 处冲突）— **真正的语义冲突**

同一段 PRAGMA 设置，两边是两种实现：

| 侧 | 实现 |
| --- | --- |
| main（`b6f123c`，全引擎 WAL 自动 checkpoint） | 固定 `temp_store=FILE` + `mmap_size=33554432`(32MB) + `wal_autocheckpoint=1000` |
| sync（`13fa981`，即 #28） | `wal_autocheckpoint=1000` + `for stmt in plan.to_sql()`（按库大小动态算 cache_size / mmap_size / temp_store） |

**解法**：按约定「语义冲突保留 main 的版本」→ 取 main 的固定 PRAGMA 实现，并：
1. 在代码处留 `[MERGE-SYNC 2026-11-26]` 注释，写明 #28 的做法、为何本次没取、待办；
2. 保留 sync 引入的 `build_pragma_plan()` 调用与日志行（只用于观测，不改变 PRAGMA 行为）；
3. 保留 sync 新增的 `core/helpers/sqlite_plan.py` 模块与 `tests/unit/core/test_sqlite_plan.py`（不删）。

**没解干净的地方（必须知道）**：**#28 的「按库大小分档」在 main 上并未生效**，
`temp_store` / `mmap_size` 仍是固定值。这是本报告的已知取舍，不是遗漏。
建议后续单独开 PR 重新引入 `plan.to_sql()`，先在 1G / 12G 两档库上验证再上。

### 1.3 `main.py`（2 处冲突）

- **第 1 处（注释）**：合并两边措辞，保留 sync 的「考古」信息——
  旧补丁在模块作用域写 `nonlocal _handler_busy` 会直接 SyntaxError，所以那条补丁从未生效。
- **第 2 处（语义）**：
  - main：`logger.error(f"事件循环未处理异常: {str(context)[:800]}")`，只有句柄 repr，**没有堆栈**；
  - sync：`_record_loop_exception(logger, context, loop=loop)`。

  **解法**：取 sync 的调用。理由：`_record_loop_exception()` 是被 merge 自动并入本文件 module scope
  的新函数（`main.py:161`），且是 main 那行的**严格超集**——首见异常时 `logger.error(..., exc_info=...)`
  带完整堆栈，`RecursionError` 时额外打任务链快照，同类异常其后只 warning/计数（正好配合 main 的防递归
  重入标志 `_HANDLER_BUSY`，不会因刷屏再次压死事件循环）。main 的「error 级别记录」语义由该函数承担，
  未丢失。

  **校验**：`_record_loop_exception` 依赖的 `_LOOP_EXC_COUNTS` / `_LOOP_EXC_FULL_LOGGED` /
  `_LOOP_EXC_WARN_LIMIT` / `_loop_exc_signature` / `_dump_deepest_task_chains` 均在 module scope 存在
  （`main.py:35-40,137`，AST 校验通过）。

### 1.4 `repositories/stats_repo.py`（1 处冲突）— 纯标点差异

- main：`# 外层只留一行 error（审查 #13）。放回缓冲交给下一轮重试，`
- sync：`# ...放回缓冲，交给下一轮重试，`

**解法**：取 main 的写法（多一个逗号，无任何语义差别）。

### 1.5 `services/network/api_optimization.py`（2 处冲突）

- **第 1 处**：冲突块 **main 侧为空**，sync 整段新增了超时告警合并机制
  （`_RETRY_TIMEOUT` / `_TIMEOUT_BURST_WINDOW` / `_timeout_burst` / `_note_entity_timeout` /
  `_delayed_timeout_flush` / `_flush_entity_timeouts`）。
  **解法**：取 sync。这**不是**取舍，是必须——同一文件 `api_optimization.py:137` 已经引用
  `self._RETRY_TIMEOUT`（该行由 merge 自动并入，无冲突），若在此处取 main 的空侧，
  运行时会 `AttributeError`。
- **第 2 处（语义，超时分支）**：
  - main：`fails = self._neg_fail_counts.get(chat_id_key, 0) + 1` + 直接的 `logger.warning(...)`；
  - sync：`fails = fails_before + 1` + `self._note_entity_timeout(chat_id, fails, ttl)`。

  **解法**：取 sync，同时保留 main 更完整的注释（「赔一次 5 秒超时」）。
  逐项核对过语义等价：`fails_before` 就是上面 3 行前 `self._neg_fail_counts.get(chat_id_key, 0)` 的取值，
  `ttl = min(_NEGATIVE_CACHE_TTL * 2**(fails-1), _NEGATIVE_CACHE_MAX_TTL)` 与 `_negative_cache` 写入
  **逐字一致**；唯一差别是告警改走合并窗口（同一轮十几个不可达 chat_id 只报一条），
  即 main 的 5 秒超时 + 指数退避逻辑全部保留，只降噪。

`api_optimization.py` 依赖检查（AST）：`self._RETRY_TIMEOUT` / `_TIMEOUT_BURST_WINDOW` / `_timeout_burst`
/ `_timeout_flush_task` 均在 `__init__` 赋值；`_NEGATIVE_CACHE_TTL` / `_NEGATIVE_CACHE_MAX_TTL` 为类级属性；
`List` / `Tuple` / `Optional` / `Union` 已在 `api_optimization.py:12` 导入。

---

## 2. py_compile 结果

### 2.1 五个冲突文件

```
OK   core/helpers/batch_sink.py
OK   core/helpers/sqlite_config.py
OK   main.py
OK   repositories/stats_repo.py
OK   services/network/api_optimization.py
```

### 2.2 合并涉及的全部改动文件

```
py files: 197
total_py_failures=0
```

197 个改动/新增的 `.py` 文件全部 `python3 -m py_compile` 通过，0 失败。
（`__pycache__` 已在 `.gitignore`，未污染提交。）

**单元测试未能执行**：本机两个可用解释器（3.13 / 3.14）都没有 `sqlalchemy`、`pydantic_settings`、
`structlog` 等依赖，`tests/conftest.py` 直接 import 失败；仓库 lock 里是 3.11 时代的依赖
（`numba==0.61.0` 等无 3.14 轮子），装全套不现实。故本次只做了编译级 + AST 级校验，
**没有**跑通 pytest。除编译与静态校验外的行为正确性（尤其 #28 相关、真实 PRAGMA 效果）需要在
有依赖的环境跑 `pytest tests/unit/core/test_sqlite_plan.py tests/unit/utils/test_api_optimization.py
tests/unit/test_loop_exception_handler.py`。

---

## 3. 三处 sync-only 补丁是否还在

| 检查项 | 命令 | 期望 | 实测 |
| --- | --- | --- | --- |
| delete_delay 别名 | `grep -c "delete_delay" core/helpers/auto_delete.py` | ≥1 | **11** |
| 预期内失败降噪 | `grep -c "_is_expected_skip_error" services/worker_service.py` | ≥1 | **2** |
| 按钮回调缺失函数 | `grep -c "create_copy_rule_buttons" handlers/button/button_helpers.py` | ≥1 | **2** |

三项与合并前 sync 分支的基线（11 / 2 / 2）完全一致，未在合并中丢失。
全仓扫描无残留冲突标记（`<<<<<<<` / `=======` / `>>>>>>>`）。

---

## 4. 过程中的事故与处置（需知悉）

1. 第一次在 `/opt/data/workspace/tg_one_git` 里完成合并与解冲突后（尚未提交），
   一个**外部并发动作**在 0.3 秒内执行了 `git merge --abort`（reflog: `reset: moving to HEAD`）
   并随后把工作树 `checkout` 到了 `sync/prod-20261126`，**解冲突成果被整体覆盖**。
   reflog 里此前也出现过同样的 main ↔ sync 切换模式，判断为有周期性脚本/进程在动这个 checkout。
   本次事故**没有**产生任何提交，也没有改动 `sync/prod-20261126` 分支或 `origin`。
2. 处置：改用 `git clone` 到 `/opt/data/cache/scratch/tg_merge` 的**隔离克隆**里重做合并，
   解冲突逻辑固化成可重跑脚本 `/opt/data/cache/scratch/resolve_merge.py`，完成后从隔离克隆 push。
   仓库 `.git` 里没有任何 hook（`ls .git/hooks` 仅 sample），也就不是钩子导致的。

---

## 5. 遗留 / 需要人跟进

1. **#28 的按库大小 PRAGMA 规划在 main 上未生效**（见 1.2）。已知取舍，注释里留了待办。
2. **合并带入了 `rss/secret.key`**（sync 分支新增文件，本次合并按原样进入 main）。
   若这是真实密钥，推到远端等于泄露，建议确认后改为 `.gitignore` + 环境变量注入，
   并视仓库可见性决定是否轮换。**本次未擅自删除**（超出冲突解决范围）。
3. **pytest 未执行**（依赖缺失，见 2.2）。合并结果的运行时行为只做到编译级 + AST 级校验。
4. 合并规模偏大（209 文件 / +18210 −9746），建议在有完整依赖的 CI 上跑一遍全量单测再依赖 main。

---

## 6. 复现命令

```bash
git clone https://github.com/kellyson520/TG-ONE.git && cd TG-ONE
git checkout main && git pull --ff-only origin main
git merge --no-ff sync/prod-20261126      # 5 处冲突
python3 /opt/data/cache/scratch/resolve_merge.py .
git add -A && git commit
python3 -m py_compile core/helpers/batch_sink.py core/helpers/sqlite_config.py main.py \
  repositories/stats_repo.py services/network/api_optimization.py
git push origin main
```
