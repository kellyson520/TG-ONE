# Telegram keepalive 修复 —— 运维说明（2026-12-17）

已部署提交：`ccd3ef3`（`kellyson520/TG-ONE`，main；含前一版 `17d338f`）
线上对象：nodaroo `us5` 上的 `tg` 容器（server id `fda13185`，分配 `170.205.28.216:25975`）
日志：容器内 `/data/logs/app.log`
观测起算：容器 `16:32:33` 重启完成（`✅ 引导序列完成`），**24 h 观测钟从这一秒起算**

> 前一版 `17d338f`（`disconnect_delay=75`、返回值被丢弃）已被 `ccd3ef3` 取代。
> 写 hash 时别拿旧值（`dffa01bc…` / `c1ddcab2…`）对容器；当前值见下表。

## 一句话

userbot 的连接每 90 s 被 Telegram 掐一次、静默重连又断，是因为保活包发错了类型：
Telethon 1.42.0 的 `_keepalive_ping()` 发 `PingRequest`，而服务端只认 `PingDelayDisconnectRequest`。
补丁把发送的请求类型换掉，状态记录仍用 Telethon 原实现；`16:32:33` 重启后到 `16:37:28` 的读数，
断开告警 0 条。

## 改动清单（`ccd3ef3`，已落容器）

| 文件 | 内容 | 容器内 |
| --- | --- | --- |
| `core/helpers/telegram_keepalive.py` | `install_keepalive_ping(client, disconnect_delay=120)`：只替换实例上的 `sender._keepalive_ping`，发 `PingDelayDisconnectRequest(rnd_id, 120)`。幂等；拿不到 `_sender` 返回 `False` 不抛。 | 2782 B，sha256 `761805b3…` |
| `main.py`（`:264-273`，调用在 `:270-271`） | 两个 client 建好后各装一次；接住返回值，装不上打 `logger.error`。注释措辞已与 CHANGELOG 对齐。 | 20057 B，sha256 `98c1028a…` |
| `tests/unit/test_telegram_keepalive.py`（新增，87 行） | 断言 `disconnect_delay=120`；7 passed（`pytest --noconftest`，干净 venv 装 `telethon==1.42.0` 实跑 0.28s）。**升级 Telethon 时的哨兵。** | 随仓库，不进容器 |
| `CHANGELOG.md` | 根因、两组验证读数、复核后追加的加固、已知遗留。 | — |
| `docs/Workstream_Ops/20261217_Telegram_Keepalive/report.md` | 本文。 | — |

## 部署与验证读数

- 推送：`17d338f..ccd3ef3  main -> main`；容器 `/main.py`、`/core/helpers/telegram_keepalive.py`
  回读逐字节 MATCH 后才重启。
- 重启：`kill` → offline +18 s → `start` → running，`16:32:33` 打出 `✅ 引导序列完成。系统现已运行。`
- 重启后 `16:32:33 → 16:37:28`（5 分钟）：`Server closed the connection` **0 条**、
  `[ERROR]/[CRITICAL]` **0 条**、telethon WARNING 0 条。按 `90.002 s` 一条的老节奏，这 5 分钟本该断 3 次左右。
- 这 5 分钟里 `app.log` 只多 2 行（boot marker + `DedupRepo 以 db=None 构造`，后者是既有的良性 warn）。
  **一行新日志不等于卡死**：缓冲写入要等够 50 行或 3 秒，且上一版重启后也是过了 4 分钟才出第一条。
  进程真在跑的证据是 `cache.db-wal` 推到 `16:35:50`、`hotwords.db-wal` 推到 `16:35:33`。
- `获取聊天实体超时` 重启后 **0 次**（这条属独立问题，见下文）。
- `MessageIdInvalid rule=5 target=3198337360` 那 18 条是 `12-12` 的旧账，重启后没有新增。

## 怎么判断它还在生效（值班时按这个查）

按顺序看，别只看容器状态 `running`：

1. **断连计数**：在 `/data/logs/app.log` 里数 `Server closed the connection` 的条数，
   以及相邻两条的时间差。老毛病是恒定 `90.002 s` 一条。重启后应该为 0 条。
2. **错误级别**：`[ERROR]` / `[CRITICAL]` 同步数一遍，应为 0；telethon WARNING 也应为 0。
3. **进程真在跑**：看 `cache.db-wal` / `hotwords.db-wal` 的 mtime 是否在推进。
   只看到 `running` 不算证据 —— 改前那个「running 却在每 90 s 断」的状态就是这么漏过去的。
4. **补丁挂上了没有**：现在装不上会打一条 `logger.error("keepalive 补丁没装上: <client>")`
   （`main.py:270-273`），所以「日志里没有这条 error」就能当装上看了。
   **成功那条仍然看不见**：线上 `.env` 是 `LOG_KEY_ONLY=true`，info 级被 `LOG_ALLOW_PATTERNS` 过滤；
   仓库里 `LOG_ALLOW_PATTERNS` 默认值是空串（`core/config/__init__.py:111`），容器 `.env` 的实际取值我读不到 ——
   这条**未验证**。想直接 grep 到成功日志，得把 `Keepalive` 加进那条 allow 列表（改的是容器 `.env`，不在仓库里）。
5. **文件一致性**（对容器的数）：`/main.py` sha256 `98c1028a…`、`/core/helpers/telegram_keepalive.py`
   sha256 `761805b3…` —— 应与 `ccd3ef3` 一致。

## 为什么挂在私有方法上（别随手改掉）

- Telethon 1.x 没有公开接口能设 `disconnect_delay`：`TelegramBaseClient.__init__`
  无条件 `self._sender = MTProtoSender(...)`，没有注入点。
- `_keepalive_ping` 是唯一自带全套状态记录（`_ping` 置位 / pong 清除 / 漏 pong 走 `_start_reconnect`）
  的入口。改成拦 `send()` 或自己起定时器都会跟这个状态机打架。
- `_sender` 在 `TelegramBaseClient.__init__` 就建好，reconnect / `_switch_dc` 只换 connection 不换 sender，
  所以实例级 patch 不会被重连冲掉。

**两个前提，破了一个就得改挂法：**

1. `requirements.txt:78` 钉死 `Telethon==1.42.0`。私有 API 只有在版本钉死时才可接受。
2. 仓库里目前 grep 不到 `export_sender`。哪天用上它，那类 sender 是新建的 `MTProtoSender`，
   实例级 patch 盖不到，要改成类级 patch。

## 为什么 120 而不是 75

`_keepalive_loop` 名义 60 s 一轮，但循环体里还串着 `_save_states_and_entities()` + `session.save()`
（`telethon/client/updates.py:485-530`），进程本身还在刷「性能警告 5.0s」和 sqlite 提交 ——
75 只剩 15 s 余量，卡一次就还会断。该字段只决定服务端多久关连接，不影响我们 60 s 的 pong 检测。

## 回滚

改动只有「一个新文件 + `main.py:264-273` 那一段安装块」，去掉调用即回到 `eeb6bb4` 的行为。
回滚后断连循环会立刻恢复（90 s 一条），所以回滚要当成「明知会掉线」来决定，别当成安全选项。

## 整棵 live 树 vs `main` 的逐文件对比（已做完）

扫了容器 526 个文件 / 76 个目录（跳过 `.local` `.cache` `.tmppip` `.duckdb` `data/` `__pycache__`；
`services/dedup` 首次 list 超时后重试拿到）。**只有 1 处真漂移。**

| 类别 | 结果 |
| --- | --- |
| 只 live 有（25 个） | `.env` `.token`、`app.py`、`worker_service.py`、`web_admin/PATCHES.md`、几个 tar.gz 补丁包、一堆 `*_result.txt`。属凭据 / 日志 / 历史补丁包，**不该进库**（`app.py`、`worker_service.py` 是旧入口遗留，真模块在 `services/worker_service.py`） |
| 只 repo 有（1120 个） | 基本是 `.agent/skills/`、`docs/`、`tests/`、`.github/` —— 本来就不随 tarball 部署 |
| 大小不一致（6 个） | `.gitignore`、`CHANGELOG.md`（本次改的）、`batch_sink.py` / `stats_repo.py` / `api_optimization.py`（只差注释）、`core/helpers/sqlite_config.py`（唯一语义漂移） |

### 待主人决定：`core/helpers/sqlite_config.py` 漂移（**未同步，两边都没动**）

- **live**（`core/helpers/sqlite_config.py:105-110`，135 行）：`for stmt in plan.to_sql(): cursor.execute(stmt)`
  —— 按库大小规划的三项 PRAGMA **真在线上生效**。此行号出自 @default 的容器读数，我没看容器。
- **repo main**（139 行，我核过）：`:102` 起是固定的 `PRAGMA temp_store=FILE` / `:107` `PRAGMA mmap_size=33554432`，
  `:108-110` 挂着 `[MERGE-SYNC 2026-11-26]` 注释说明 `#28` 的档位规划尚未生效，
  `:112` 留了待办「单独 PR 重新引入 `plan.to_sql()`，先在 1G / 12G 两档库上验证再上」。
- 也就是说：有人把那个待办直接上线了，但没进仓库。两个方向都要人拍 ——
  提回 main 等于替「先在两档库验证」的待办结案（缺验证）；把仓库版部署下去会把线上正在生效的规划改回固定值。
- **状态：待主人决定。本次既没提回 main，也没往容器部署仓库版。**

## 独立问题：`获取聊天实体超时`（不是这次修的东西，别混账）

- 13 天全量日志里这条共 **753 次**，只有 **19 次（2.5%）**落在某条断连前 60 s 内 → 与 90 s 断连不同因。
- `16:21:47` 那批「超时 14 个 chat_id / 冷却 1 次档」发生时，**没有任何断开告警**。
- 分布很集中：`12-04` 298 次、`12-05` 223 次（两天占 69%），`19 点` 这小时就 407 次。
  像是某批 chat_id 一次性被拉取时的集中失败（限流或会话失效），不是均匀的底层抖动。
- 重启后 `16:32:33 → 16:37:28`：**0 次**。
- **24 h 后要查**：`16:32:33` 之后的出现次数（@coder 要，用来确认它有没有随断连一起消失）。
  如果还有，往下追 `api_optimization` 那批超时对应的 chat_id 清单有没有交集。

## 待补

24 h 读数：**从 `16:32:33` 起算**（重启会把观测钟归零，`16:11:42` 那段不接）。
数完后把 `Server closed the connection` 与 `[ERROR]/[CRITICAL]` 的数字写回 `CHANGELOG.md`，
替换那里两条的「>4 分钟 / 10.1 分钟」。本页的 hash / 字节数已是最新，只需补 24 h 与超时条数。

## 与本次无关、但日志里刷屏的两条（别混进来修）

- `源消息确实不存在 chat=-1002146561116` 2078 条，且该 chat 反复触发「连续 5 次取不到 → 冷却 15 分钟」。
  这是**业务数据**问题：规则指向的会话读不到了（账号被移出或被限制），代码判定没错。
  停不停那条规则要主人定。
- `web_admin 模板目录不存在` 63 次 = 63 次启动各一次。仓库里本来就没有 `web_admin/templates`，
  既有告警，不影响转发。
