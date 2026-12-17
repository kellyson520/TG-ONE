# Telegram keepalive 修复 —— 运维说明（2026-12-17）

已部署提交：`ccd3ef3`（`kellyson520/TG-ONE`，main；含前一版 `17d338f`）
后续提交：`f78bcfb`（本文与 CHANGELOG 入库）、`730ae8f`（`sqlite_config.py` 漂移结案，见文末）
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
- 拉长读数 `16:32:33 → 22:08:25`（**5 小时 36 分**）：断连 **0 条**（老节奏该断 ~220 次）、
  `[ERROR]/[CRITICAL]` **0 / 0**；同时段 `获取聊天实体超时` 累计 24 行 —— 断连没了它还在，独立问题（见下文）。
- 再拉长 `16:32:33 → 23:36`（**7 小时 04 分**）：断连 **0 条**（按旧间隔约该断 280 次）、
  `[ERROR]/[CRITICAL]` 0 / 0、`源消息确实不存在` 3；`获取聊天实体超时` 仍是那 **24 行 / 214 chat_id 级**
  （与 22:08 那次同一批日志行，**没有新增**，全部截至 `19:01:52`）。
- 进程确实还在跑（7 小时后的证据）：`resources.uptime = 25459318 ms = 7.07 h`，与 `16:32:33` 对得上；
  `cache.db-wal` 到 `23:36:34`、`forward.db-wal` 到 `23:33:02`、`hotwords.db-wal` 到 `23:35:01`。
  `app.log` 最后一行停在 `22:08:25`、静默 1.5 小时 —— **不是卡死**：WAL 时间戳还在走，
  只是这段时间没有任何 WARNING 级输出（该级别已静音）。内存从 468 MB 降到 315 MB，uptime 连续 = 同一进程。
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
`services/dedup` 首次 list 超时后重试拿到）。**只有 1 处真漂移 —— 已在 `730ae8f` 结案，见下。**

| 类别 | 结果 |
| --- | --- |
| 只 live 有（25 个） | `.env` `.token`、`app.py`、`worker_service.py`、`web_admin/PATCHES.md`、几个 tar.gz 补丁包、一堆 `*_result.txt`。属凭据 / 日志 / 历史补丁包，**不该进库**（`app.py`、`worker_service.py` 是旧入口遗留，真模块在 `services/worker_service.py`） |
| 只 repo 有（1120 个） | 基本是 `.agent/skills/`、`docs/`、`tests/`、`.github/` —— 本来就不随 tarball 部署 |
| 大小不一致（6 个） | `.gitignore`、`CHANGELOG.md`（本次改的）、`batch_sink.py` / `stats_repo.py` / `api_optimization.py`（只差注释）、`core/helpers/sqlite_config.py`（唯一语义漂移，**已结案**） |

### `core/helpers/sqlite_config.py` 漂移 —— 已结案（`730ae8f`）

**主人指令「同步到 main」→ 把线上正在跑的那版收回 main**，方向是「以 live 为准」：

- 容器 `/core/helpers/sqlite_config.py` 5315 B、sha256 `316ddf39bfac18fd…`，与 `730ae8f` 的 blob 逐字节一致；
  **用的是线上那版，不是把仓库旧版部署下去**（那种做法会把线上正在生效的 PRAGMA 规划改回固定值）。
- 结案内容：`for stmt in plan.to_sql(): cursor.execute(stmt)`（`:107`）回到 main，之前那段
  `PRAGMA temp_store=FILE` / `mmap_size=33554432` 与「#28 待办」注释（旧版 `:102-112`）一起去掉。
- 验证：`tests/unit/core/test_sqlite_plan.py` **9 passed**、`ast.parse` 过；复核另外用真 SQLAlchemy engine
  空库走完整条链路 —— `create_engine` → `setup_sqlite_performance(e)` → `with e.connect()` 读回
  `cache_size=-8192`、`mmap_size=16777216`、`temp_store=2`、`journal_mode=wal`，证明 `plan.to_sql()`
  确实挂在 connect 事件上生效。
- 这一笔**不改容器任何东西**，不用重启（live 本来就是这版）。

**写文档/判断性能时别写歪的两条（复核提的 caveat，不是 bug）：**

1. `plan` 是在 `core/helpers/sqlite_config.py:83` 每次 `setup_sqlite_performance` 时按**当时**的库文件大小
   算一次，listener 闭包一直用这一份 → 「按库大小规划」实际是「**每次进程启动算一次**」，
   库后来涨 10 倍也不会重算，得重启。**不要写成「动态调整」。**
2. `setup_sqlite_performance` 只对**之后新建**的连接生效。先连后 setup 会读回默认值
   （`-2000 / 0 / 0`，正好反证）；所以 `db_factory.py:131-138` 那段「先注册监听器、再借连接」的顺序是对的。

**测试缺口已补**：`tests/unit/core/test_sqlite_config_wiring.py`（41 行、2 条用例，复核后补的，尚未提交）：

- `:26` `test_new_connection_gets_planned_pragmas` —— `create_engine` → `setup_sqlite_performance(e)` →
  `with e.connect()` 读回 `cache_size` / `mmap_size` / `temp_store` / `journal_mode`，断言等于
  `build_pragma_plan(e)` 算出的 plan（**不写死数字**，`.env` 改档位不误伤）；
- `:36` `test_empty_db_falls_to_floor_values` —— 守住空库落到 8MB / 16MB 下限。
- 跑数：与 `test_sqlite_plan.py` 一起 = **11 passed**（9 老 + 2 新）。
- **反向验证**（证明它真能抓住这次漂移）：把 `sqlite_config.py` 临时换回 `730ae8f^` 旧版跑同一条 →
  失败 `AssertionError: assert -2000 == -8192`；换回后 sha 仍是 `316ddf39bfac18fd`，`sqlite_config.py` 一字未动。

（原先为什么缺：`test_sqlite_plan.py` 只测纯函数 `plan_pragmas` 的算术，`test_db_factory_pragma_order.py`
是拿源码字符串比 `index()` —— 没有一条测「监听器真把三条 PRAGMA 设进了连接」。这次漂移能躺这么久，缺的正是它。）

## 独立问题：`获取聊天实体超时`（不是这次修的东西，别混账）

**口径先纠正**：`24` 是**日志行数**，不是 24 个 chat_id。把每行里「N 个 chat_id」的 N 加起来，
`16:32:33 → 23:36` 期间是 **24 行 / 214 个 chat_id 级超时**。以后两个数一起报。

- 13 天全量日志里这条共 **753 次**，只有 **19 次（2.5%）**落在某条断连前 60 s 内 → 与 90 s 断连不同因。
- `16:21:47` 那批「超时 14 个 chat_id / 冷却 1 次档」发生时，**没有任何断开告警**。
- 断连修好之后它照旧出现：`16:32:33 → 23:36`（7 h 04 min）内断连 **0 条**、ERROR/CRITICAL 0/0，
  超时 **24 行 / 214 chat_id 级**。**确认是独立问题**，追不追由主人定，不追也不影响这次修复的账。
- 两段、彼此无关（不是一批坏 chat_id 在一直报）：
  - `16:42 → 16:52 → 17:02 → 17:12`：同一批 **14 个** chat_id 在退避，`fails` 1→2→3→4，
    冷却 120→240→480→960 s（那 4 行里的 N 是 14→10→6→2）。
  - `19:00:07 → 19:01:52`：**20 行 / 182 个 chat_id**，全部「连续失败最高 1 次、冷却 120~120 s」，
    与上面那 14 个**不是同一批**（示例 id 完全不同）。
- 反复被点名的 chat_id（第一段那 14 个里的）：`1285760920`（3 次）、`1944314890`、`1741721818`、
  `1249729895`、`1423426722`、`7576901026`、`1550015070`、`1410619829`。
- **「安静 4.5 小时」不等于已经好了**：16:42 那批 17:12 后 TTL 到 960 s，17:22 那轮还在冷却被跳过、
  17:32 重试后**没有任何新记录** → 更可能是那轮成功了。19:00 那 182 个同理（TTL 120 s，19:03 就没再报）
  → 第二轮成功。形态是「一批一批出现、之后自行消失」，**不是「一批永久坏掉的 chat_id」**；
  真正的验证点是下一波还来不来，不是现在静不静。
- 代码路径：`services/network/api_optimization.py:130-151` —— `asyncio.wait_for(client.get_entity(chat_id), 5.0)`，
  超时后进负缓存 + 指数退避（TTL 120 s 起、上限 6 h，`fails` 每失败一次 +1 → 冷却 120→240→480→960）。
- **19:00 那批的触发器还没定到**：那个小时 `app.log` 191 行只有两类 warn（超时 + `获取聊天统计 性能警告`），
  INFO 全被 `LOG_KEY_ONLY` 滤掉。代码侧最可能的两条路（复核读源码指出的）：
  - `core/helpers/event_optimization.py:106-108`：每个 ChatAction 事件 `asyncio.create_task(get_chat_statistics(...))`；
  - `services/network/api_optimization.py:397-400`：`asyncio.gather(*tasks, return_exceptions=True)`，**无并发上限**；
  - 而且 `get_entity` 之前**没进 `_api_semaphore`**（信号量只包 `GetFullChannelRequest`，
    见 `api_optimization.py:173-176`）→ 182 个请求发出去 = 182 个 `get_entity` 同时排队，每个只有 5 s，全超时。
- **若下一轮要追**：最小改动是给 `get_entity`（或 `get_multiple_chat_statistics` 的 gather）加并发上限；
  这是行为改动，**等主人点头**。不改也不影响这次修复。

## 待补

24 h 读数：**从 `16:32:33` 起算**（重启会把观测钟归零，`16:11:42` 那段不接）。
目前最新已记到 `23:36`（7 h 04 min：断连 0、ERROR/CRITICAL 0、超时 24 行 / 214 chat_id 级）。
报超时的时候**按「行数 / chat_id 级次数」两个数一起报**，别只说一个数（口径错一次就够了）。
到 `16:32:33` 满 24 h 时，把 `Server closed the connection`、`[ERROR]/[CRITICAL]`、`获取聊天实体超时`
三个数字写回 `CHANGELOG.md`，替换那里两条的「>4 分钟 / 10.1 分钟」。本页 hash / 字节数已是最新。

## 与本次无关、但日志里刷屏的两条（别混进来修）

- `源消息确实不存在 chat=-1002146561116` 2078 条，且该 chat 反复触发「连续 5 次取不到 → 冷却 15 分钟」。
  这是**业务数据**问题：规则指向的会话读不到了（账号被移出或被限制），代码判定没错。
  停不停那条规则要主人定。
- `web_admin 模板目录不存在` 63 次 = 63 次启动各一次。仓库里本来就没有 `web_admin/templates`，
  既有告警，不影响转发。
