# Telegram keepalive 修复 —— 运维说明（2026-12-17）

对应提交：`17d338f`（`kellyson520/TG-ONE`，main）**＋ 一个尚未提交、尚未部署的加固包**
线上对象：nodaroo `us5` 上的 `tg` 容器（server id `fda13185`，分配 `170.205.28.216:25975`）
日志：容器内 `/data/logs/app.log`

> **读这份文档前先看这条**：现在有**两个版本并存**。
> - **已部署 = `17d338f`**：`disconnect_delay=75`，装不上只在 `except` 里报错，`install_keepalive_ping()` 的返回值被丢弃。
> - **工作区加固包（未提交、未部署）**：`disconnect_delay=120`、返回值接上并 `logger.error`、`main.py` 注释措辞与 CHANGELOG 对齐。
>
> 所以容器里的 hash 现在**和仓库不一致是预期的**，别当成 live 漂移，也别拿工作区版的 hash 去对容器。
> 加固包部署完，本页所有 hash / 字节数 / 断连观测时间需要重填一次。

## 一句话

userbot 的连接每 90 s 被 Telegram 掐一次、静默重连又断，是因为保活包发错了类型：
Telethon 1.42.0 的 `_keepalive_ping()` 发 `PingRequest`，而服务端只认 `PingDelayDisconnectRequest`。
补丁把发送的请求类型换掉，状态记录仍用 Telethon 原实现；`16:11:42` 重启后到今天最后一次读数，
断开告警 0 条。

## 改动清单

**已部署（`17d338f`）**

| 文件 | 内容 |
| --- | --- |
| `core/helpers/telegram_keepalive.py`（新增，2622 B，sha256 `c1ddcab2…`） | `install_keepalive_ping(client)`：只替换实例上的 `sender._keepalive_ping`，发 `PingDelayDisconnectRequest(rnd_id, 75)`。幂等；拿不到 `_sender` 返回 `False` 不抛。 |
| `main.py:264-273`（调用在 `main.py:270-271`） | 两个 client 建好后各装一次。返回值当时被丢弃。 |
| `CHANGELOG.md` | 根因、验证读数、遗留项。 |

**工作区加固包（未提交、未部署）**

| 文件 | 内容 |
| --- | --- |
| `core/helpers/telegram_keepalive.py`（2782 B，sha256 `761805b3…`） | `disconnect_delay` 默认 75 → 120，docstring 写明理由（60 s 一轮里还串着落盘，75 只剩 15 s 余量）。 |
| `main.py`（20057 B，sha256 `98c1028a…`） | `main.py:270-273` 接上返回值，装不上 `logger.error`；`main.py:265-267` 注释措辞改成「连接建立后 90s 内没收到 ping_delay_disconnect 就被关断」。 |
| `tests/unit/test_telegram_keepalive.py`（新增，未提交） | 断言跟着改成 120；7 passed，`pytest --noconftest`。 |
| `CHANGELOG.md` | `:17` 的 75 → 120；`:30` 起「已知遗留」前两条改写成「复核后追加的加固」，并标注那两条 sha256 属于 `17d338f`。 |


## 怎么判断它还在生效（值班时按这个查）

按顺序看，别只看容器状态 `running`：

1. **断连计数**：在 `/data/logs/app.log` 里数 `Server closed the connection` 的条数，
   以及相邻两条的时间差。老毛病是恒定 `90.002 s` 一条。重启后应该为 0 条。
2. **错误级别**：`[ERROR]` / `[CRITICAL]` 同步数一遍，应为 0；telethon WARNING 也应为 0。
3. **进程真在跑**：看 `cache.db-wal` / `hotwords.db-wal` 的 mtime 是否在推进。
   只看到 `running` 不算证据 —— 改前那个「running 却在每 90 s 断」的状态就是这么漏过去的。
4. **补丁挂上了没有**：加固包部署后，装不上会打一条 `logger.error("keepalive 补丁没装上: <client>")`
   （`main.py:272-273`），所以「日志里没有这条 error」就能当装上看了。
   **成功那条仍然看不见**：线上 `.env` 是 `LOG_KEY_ONLY=true`，info 级被 `LOG_ALLOW_PATTERNS` 过滤；
   工作区这包没动 `.env`、也没改日志前缀。仓库里 `LOG_ALLOW_PATTERNS` 默认值是空串
   （`core/config/__init__.py:111`），容器 `.env` 的实际取值我读不到 —— 这条**未验证**。
   想直接 grep 到成功日志，得把 `Keepalive` 加进那条 allow 列表。
   部署加固包之前（也就是现在），只能靠「无 warning + 断连消失」反推。
5. **文件一致性**（对容器的数，不是对仓库工作区）：
   - 已部署 `17d338f`：`/main.py` sha256 `dffa01bc…`、`/core/helpers/telegram_keepalive.py` sha256 `c1ddcab2…`
   - 加固包部署后应变成：`/main.py` sha256 `98c1028a…`、helper `761805b3…`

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

## 回滚

改动只有「一个新文件 + `main.py:264-273` 那一段安装块」，去掉调用即回到 `eeb6bb4` 的行为。
（加固包只是把 delay 从 75 提到 120、接上返回值、改注释，不影响回滚方式。）
回滚后断连循环会立刻恢复（90 s 一条），所以回滚要当成「明知会掉线」来决定，别当成安全选项。

## 遗留（复核提出 → 已进加固包 / 仍未做）

**复核提的两条已进工作区加固包（未提交、未部署）：**

1. `disconnect_delay` 75 余量偏紧 → 改成 **120**。原因：`_keepalive_loop` 名义 60 s 一轮，
   但循环体里还串着 `_save_states_and_entities()` + `session.save()`
   （`telethon/client/updates.py:485-530`），进程本身还在刷「性能警告 5.0s」和 sqlite 提交，
   75 只剩 15 s 余量，卡一次就还会断。该字段只决定服务端多久关连接，不影响 60 s 的 pong 检测。
2. 装没装上不可观测 → `main.py:270-273` 已接上返回值，装不上 `logger.error`。
   **附带没做的一半**：成功日志仍被 `LOG_KEY_ONLY` 过滤，`Keepalive` 还没进 `LOG_ALLOW_PATTERNS`。

**仍未做：**

3. `tests/unit/test_telegram_keepalive.py` 尚未提交。它以后是**升级 Telethon 时的哨兵**，建议入库。
4. 整棵 live 树 vs `main` 的逐文件 hash 对比未做。本次只核了动过的两个文件。
   （注意：加固包部署前 live 与仓库不一致是预期的，见页首。）

## 待补

24 h 复测：**加固包那次重启之后**才开始数 24 h —— 重启会把观测钟归零，
`16:11:42` 那一段不能接上去凑时长。数完把 `Server closed the connection` 与 `[ERROR]/[CRITICAL]` 的数字
写回 `CHANGELOG.md`，替换现在那两条里的「>4 分钟 / 10.1 分钟」，并把本页的 hash / 字节数重填一次。

## 与本次无关、但日志里刷屏的两条（别混进来修）

- `源消息确实不存在 chat=-1002146561116` 2078 条，且该 chat 反复触发「连续 5 次取不到 → 冷却 15 分钟」。
  这是**业务数据**问题：规则指向的会话读不到了（账号被移出或被限制），代码判定没错。
  停不停那条规则要主人定。
- `web_admin 模板目录不存在` 63 次 = 63 次启动各一次。仓库里本来就没有 `web_admin/templates`，
  既有告警，不影响转发。
