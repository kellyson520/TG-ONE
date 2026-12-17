"""
Telegram 转发机器人主程序
TG ONE Refactored Entry Point
"""
import asyncio
import os
import threading
import time
import platform
import signal
import sys

# [FIX] SQLite 的临时文件（PRAGMA temp_store=FILE）默认落在 TMPDIR/系统 /tmp。
# 这台机器 /tmp 是 100MB 的 tmpfs，而热词表去重重建要对 60 万行做 GROUP BY+排序，
# 一溢写就 SQLITE_FULL —— 日志里的 "database or disk is full"，也是
# uq_hot_period_word 从来没建成、每次开机都白跑一遍全表重建的原因。
# 必须在任何 sqlite 连接建立之前设置。
_APP_ROOT = os.path.dirname(os.path.abspath(__file__))
_DATA_TEMP = os.path.join(_APP_ROOT, "data", "temp")
_SQLITE_TMP = os.path.join(_DATA_TEMP, "sqlite")
try:
    os.makedirs(_SQLITE_TMP, exist_ok=True)
    os.environ["SQLITE_TMPDIR"] = _SQLITE_TMP
    os.environ.setdefault("TMPDIR", _DATA_TEMP)
except Exception:  # 目录不可写时不要拦住启动，交给 SQLite 自己报错
    pass

# 事件循环异常处理器重入标志（模块级，handler 内用 global 访问）
_HANDLER_BUSY = False

# 事件循环未处理异常的计数与「首次带堆栈」记录。
# 线上实测：同一个 RecursionError 会在几分钟内成对重复出现十几次，每次都打整段 context
# 只能看到 `<Timeout [active] when=...>` 这种句柄 repr，看不到真正抛出点。
# 所以：每种异常签名只在第一次打完整堆栈（exc_info），之后降级成计数，避免刷屏又保住证据。
_LOOP_EXC_COUNTS: dict = {}
_LOOP_EXC_FULL_LOGGED: set = set()
_LOOP_EXC_WARN_LIMIT = 5


def _loop_exc_signature(exception, message) -> str:
    """异常签名：类型 + 摘要。用于把「同一个坑」归并成一条，而不是每次新开一条。"""
    if exception is not None:
        return "%s|%s" % (type(exception).__name__, str(exception)[:120])
    return "NoException|%s" % (str(message or "")[:120])


def _next_hop(node):
    """沿「它在等谁」往下走一层。

    只跟 `_fut_waiter` 是不够的 —— 线上实测任务链最深只有 3 层，但 cancel 递归了 990 层。
    真相是 CPython 的 `_GatheringFuture.cancel()`：

        for child in self._children:
            if child.cancel(msg=msg):   # ← 递归入口

    也就是 **asyncio.gather() 嵌套**：一个 gather 的某个 child 又是 gather，再是 gather……
    这种父子关系在 `_children` 里，不在 `_fut_waiter` 上，所以必须两条边都走。
    """
    if node is None:
        return None
    waiter = getattr(node, "_fut_waiter", None)
    if waiter is not None:
        return waiter
    children = getattr(node, "_children", None)
    if children:
        try:
            return next(iter(children))
        except StopIteration:
            return None
    return None


def _chain_depth(node, max_depth: int = 2000, max_nodes: int = 20000) -> int:
    """整棵「等待树」的最大深度（不是只看第一个孩子）。

    线上教训：gather 的 _children 有多个，deep 分支往往不在第一个，只看第一支会
    低估 —— 曾经报「最深 4 层」，但取消链实际递归了 990 层。
    """
    if node is None:
        return 0
    seen = set()
    best = 0
    stack = [(node, 1)]
    visited = 0
    while stack and visited < max_nodes:
        cur, depth = stack.pop()
        visited += 1
        if depth > best:
            best = depth
        if best >= max_depth:
            return best
        key = id(cur)
        if key in seen:
            continue
        seen.add(key)
        nxt = getattr(cur, "_fut_waiter", None)
        if nxt is not None:
            stack.append((nxt, depth + 1))
        children = getattr(cur, "_children", None)
        if children:
            try:
                for child in children:
                    stack.append((child, depth + 1))
            except TypeError:
                pass
    return best


def _task_chain_labels(task, max_depth: int = 60):
    """沿 `_fut_waiter` 把一条「等谁」的链展开成可读标签。

    RecursionError 的堆栈只告诉我们 `Timeout._on_timeout → task.cancel()` 递归 990 层，
    看不到是谁把任务套了 990 层。这个函数就是用来点亮那条链的。
    """
    labels = []
    cur = task
    depth = 0
    while cur is not None and depth < max_depth:
        try:
            coro = cur.get_coro() if hasattr(cur, "get_coro") else None
        except Exception:
            coro = None
        if coro is not None:
            name = getattr(coro, "__qualname__", None) or type(coro).__name__
            code = getattr(coro, "cr_code", None)
            loc = "-"
            if code is not None:
                loc = "%s:%s" % (str(code.co_filename).rsplit("/", 1)[-1], code.co_firstlineno)
            labels.append("%s@%s" % (name, loc))
        else:
            labels.append("<无协程 %s>" % type(cur).__name__)
        cur = _next_hop(cur)
        depth += 1
    return labels


def _dump_deepest_task_chains(loop, logger, top_n: int = 3, max_tasks: int = 300) -> None:
    """打印最深的几条 await 链。只在 RecursionError 首次记录时调用。"""
    if loop is None:  # 拿不到 loop 就安静退出，不要给异常处理器加噪音
        return
    try:
        tasks = list(asyncio.all_tasks(loop))[:max_tasks]
    except Exception as e:
        logger.warning("任务链诊断失败（拿不到任务列表）: %r", e)
        return
    if not tasks:
        logger.warning("任务链诊断: 没有可枚举的活跃任务")
        return

    scored = []
    for task in tasks:
        scored.append((_chain_depth(task), task))
    scored.sort(key=lambda item: -item[0])

    logger.error("任务链诊断: 活跃任务 %d 个，最深 %d 层", len(tasks), scored[0][0])
    for depth, task in scored[:top_n]:
        chain = _task_chain_labels(task)
        logger.error("  深度=%d: %s", depth, " -> ".join(chain))


def _record_loop_exception(logger, context, loop=None) -> None:
    """记录一次事件循环未处理异常（首个带堆栈，后续只计数）。

    单独成函数是为了能单测 —— 这段代码在 `if __name__ == '__main__'` 块里时完全无法验证。
    """
    message = context.get("message")
    exception = context.get("exception")
    signature = _loop_exc_signature(exception, message)

    seen = _LOOP_EXC_COUNTS.get(signature, 0) + 1
    _LOOP_EXC_COUNTS[signature] = seen
    brief = str(message or "")[:300]

    if signature not in _LOOP_EXC_FULL_LOGGED:
        _LOOP_EXC_FULL_LOGGED.add(signature)
        exc_info = None
        if exception is not None:
            exc_info = (type(exception), exception, exception.__traceback__)
        logger.error(
            "事件循环未处理异常(首次记录，含堆栈): %s | 句柄=%s", signature, brief, exc_info=exc_info,
        )
        # 递归类异常只靠堆栈看不出「谁套了谁」（堆栈里全是同一行重复 990 次），
        # 这里补一次任务链快照。
        if isinstance(exception, RecursionError):
            _dump_deepest_task_chains(loop, logger)
    elif seen <= _LOOP_EXC_WARN_LIMIT:
        logger.warning("事件循环未处理异常(重复 #%d): %s | 句柄=%s", seen, signature, brief)
    else:
        logger.debug("事件循环未处理异常(累计 %d 次): %s", seen, signature)






if platform.system() == 'Windows':
    # Windows 下使用 SelectorEventLoopPolicy 以避免 ProactorEventLoop 的某些问题
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
else:
    try:
        import uvloop
        asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    except ImportError as e:
        import logging
        logging.getLogger(__name__).debug(f'已忽略预期内的异常: {e}' if 'e' in locals() else '已忽略静默异常')

from telethon import TelegramClient
from core.config import settings
from core.logging import setup_logging

# 2. 初始日志系统
root_logger = setup_logging()

# 3. 安装日志推送 (可选)
try:
    from services.network.log_push import install_log_push_handlers
    install_log_push_handlers(root_logger)
except ImportError as e:
    import logging
    logging.getLogger(__name__).debug(f'已忽略预期内的异常: {e}' if 'e' in locals() else '已忽略静默异常')

from core.logging import get_logger
logger = get_logger(__name__)

# 2. 初始化助手 (不再在此处初始化以避免 Loop 冲突)

async def main():
    """主入口函数"""
    # --- 事件循环加固：把 asyncio 的递归取消改成迭代取消 ---
    # 线上反复 RecursionError@asyncio/tasks.py:721（_GatheringFuture.cancel → child.cancel），
    # 根因是嵌套 gather 的取消链深度≈树的深度，一撞上 1000 层递归上限就炸，
    # 而且炸在 timeout 回调里（任务半死不活）。见 core/helpers/asyncio_cancel_guard.py。
    try:
        from core.helpers.asyncio_cancel_guard import install as _install_cancel_guard

        _install_cancel_guard()
    except Exception as _e:
        logger.error("安装取消守卫失败（不影响启动）: %s", _e, exc_info=True)

    # --- 1. 升级后置处理 (关键插入点) ---
    # 在加载任何 ORM 模型或启动 Web 服务前执行
    # 确保数据库 Schema 与新代码匹配，并启动健康观察期
    from services.update_service import update_service
    await update_service.verify_update_health()    # 检查历史故障并尝试自愈
    await update_service.post_update_bootstrap()   # 执行迁移等任务
    
    # 3. 初始化全局客户端 (在异步环境内初始化，确保绑定正确的 Event Loop)
    try:
        user_client = TelegramClient(
            str(settings.SESSION_DIR / "user"), 
            settings.API_ID, 
            settings.API_HASH
        )
        
        bot_client = TelegramClient(
            str(settings.SESSION_DIR / "bot"), 
            settings.API_ID, 
            settings.API_HASH
        )
    except Exception as e:
        logger.critical(f"客户端初始化失败: {e}。请检查 API_ID/API_HASH/SESSION_DIR 配置。")
        sys.exit(1)

    # --- keepalive 走 ping_delay_disconnect ---
    # Telethon 默认发普通 PingRequest，服务端不认它当心跳：连接建立后 90s 内没收到
    # ping_delay_disconnect 就被关断，Telethon 静默重连、再 90s 再断（实机 13 天 1269 次，
    # 重连窗口里任务全被重排）。
    try:
        from core.helpers.telegram_keepalive import install_keepalive_ping

        for _client in (user_client, bot_client):
            if not install_keepalive_ping(_client):
                logger.error("keepalive 补丁没装上: %s", type(_client).__name__)
    except Exception as _e:
        logger.error("安装 keepalive 补丁失败（不影响启动）: %s", _e, exc_info=True)

    # 4. 运行会话向导检测 (新增)
    from core.session_wizard import session_wizard
    if not await session_wizard.ensure_session():
        logger.critical("❌ 会话文件检查不通过或向导中止。系统将尝试继续启动，但可能会因为未认证而失败。")

    # 5. 运行引导程序 (使用统一生命周期管理器)
    from core.lifecycle import get_lifecycle
    lifecycle = get_lifecycle(user_client, bot_client)
    
    try:
        await lifecycle.start()
    except Exception as e:
        logger.critical(f"系统启动失败: {e}", exc_info=True)
        # 注意：lifecycle.start() 内部在捕获严重异常时已调用过 stop()，此处不再重复调用
        sys.exit(1)
        
    # --- 数据库性能监控（性能监控面板的唯一真实数据源）---
    # bootstrap 里的启动点在生产上没生效（日志无任何 aux 服务记录），这里兜底再启一次：
    # 幂等实现（_monitoring_task 已存在直接 return），重复调用无害。
    try:
        from repositories.db_monitor import start_database_monitoring

        await start_database_monitoring()
        logger.info("[DBMON] 数据库监控已启动(interval=60s) pid=%s", os.getpid())
    except Exception as e:
        logger.error("[DBMON] 启动数据库监控失败: %s", e, exc_info=True)

    # 4. 保持运行
    logger.info(f"系统主循环已启动 (PID: {os.getpid()}) - 按 Ctrl+C 停止")
    
    # 注册信号处理
    def handle_signal():
        if not lifecycle.stop_event.is_set():
            logger.info("Received stop signal, initiating shutdown...")
            lifecycle.shutdown(0)
    
    try:
        loop = asyncio.get_running_loop()
        if platform.system() != 'Windows':
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, handle_signal)
    except NotImplementedError as e:
        logger.debug(f'已忽略预期内的异常: {e}' if 'e' in locals() else '已忽略静默异常')

    # 主循环
    try:
        await lifecycle.stop_event.wait()
    except asyncio.CancelledError as e:
        logger.debug(f'已忽略预期内的异常: {e}' if 'e' in locals() else '已忽略静默异常')
    except KeyboardInterrupt:
        logger.info("KeyboardInterrupt in loop")
        handle_signal()
            
    # 给优雅关闭一个总的硬超时 (12秒)，防止底层库死锁
    # 独立线程兜底：uvicorn 的 lifespan 在多层 include_router 嵌套下关闭时会卡在
    # "generator didn't stop after athrow()"，asyncio.wait_for 的取消也停不下来，
    # 进程就永久留在 stopping（线上 2026-12-07 连续两次，只能人工 kill）。
    # 线程不依赖事件循环，18 秒后无条件退出（比 wait_for 多 6 秒余量），保证任何 restart 都能回到 offline。
    _shutdown_watchdog = threading.Timer(18.0, lambda: os._exit(lifecycle.exit_code or 0))
    _shutdown_watchdog.daemon = True
    _shutdown_watchdog.start()
    try:
        # [FIX] 40s → 12s。实测停一次要 60~70 秒，几乎全耗在这里等一个永远不会
        # 干净结束的 teardown；12 秒足够关会话/落盘，超了就直接硬退。
        await asyncio.wait_for(lifecycle.stop(), timeout=12.0)
    except asyncio.TimeoutError:
        logger.critical("🚨 [FATAL] 优雅关闭严重超时 (12s)，强行终止进程！")
        os._exit(lifecycle.exit_code or 10)
    # 6. 返回退出码
    exit_code = lifecycle.exit_code
    logger.info(f"主程序退出, 退出码: {exit_code}")

    # [FIX] 一律 os._exit，不走 asyncio.run 的收尾。
    # 收尾阶段 asyncio 会把 CancelledError athrow 进 FastAPI 的 merged_lifespan 生成器，
    # 生成器再抛一次，contextlib 就报 "generator didn't stop after athrow()" ——
    # 这条错误每次重启都刷一遍，而且它本身就是「关不干净」的证据。
    # 我们的生命周期（lifecycle.stop()）已经跑完，剩下的收尾没必要交给 asyncio 赌。
    if exit_code == 10:
        logger.warning("🚀 正在通过 os._exit(10) 强制退出以触发系统更新...")
    else:
        logger.info("🚀 生命周期已收尾，os._exit 直接退出（跳过 asyncio 收尾以避免 athrow 噪音）")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(exit_code or 0)

if __name__ == '__main__':
    # 1. 创建并设置事件循环
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    
    # 设置自定义异常处理器以减少退出时的噪音
    # [FIX] 处理器自己会 log，而 log 会触发 log_push 推送，推送失败又回到这个处理器
    # —— log -> push -> error -> handler -> log 无限递归，实机上是 RecursionError。
    # 用一个模块级重入标志掐断这条路。
    # （旧补丁在模块作用域写 `nonlocal _handler_busy`，Python 直接 SyntaxError，
    #   所以那条补丁从来没生效过；现在统一用模块级 global `_HANDLER_BUSY`。）
    def _loop_exception_handler(loop, context):
        global _HANDLER_BUSY
        if _HANDLER_BUSY:
            return
        _HANDLER_BUSY = True
        try:
            msg = context.get("message")
            exception = context.get("exception")

            # 常见退出噪音：任务被销毁、事件循环已关闭、取消异常、传输错误
            noise_keywords = ["Task was destroyed", "Event loop is closed", "CancelledError", "Fatal error on transport"]

            is_noise = False
            if msg and any(x in msg for x in noise_keywords):
                is_noise = True
            elif exception and any(x in str(exception) for x in noise_keywords):
                is_noise = True

            if is_noise:
                # 退出阶段只记录为 debug，不作为 error 记录
                try:
                    logger.debug(f"已忽略退出阶段的事件循环噪音: {str(context)[:300]}")
                except Exception:
                    pass
                return

            try:
                # [FIX] 原来是 f"...{str(context)[:800]}" —— 只有句柄 repr，没有堆栈。
                # 线上 12 次 RecursionError 全靠这句日志，等于什么都没记下来。
                # 交给 _record_loop_exception：首见带堆栈 + 任务链快照，之后同类只计数，
                # 日志量不会因为刷屏反过来把事件循环再压死。
                _record_loop_exception(logger, context, loop=loop)
            except Exception:
                pass
        finally:
            _HANDLER_BUSY = False
        
    loop.set_exception_handler(_loop_exception_handler)
    
    exit_code = 0
    try:
        # 2. 运行主函数
        exit_code = loop.run_until_complete(main())
    except KeyboardInterrupt:
        logger.info("主程序捕获到键盘中断")
    except SystemExit as e:
        exit_code = e.code
    except Exception as e:
        logger.critical(f"系统遭遇致命错误: {e}", exc_info=True)
        exit_code = 1
    finally:
        # 3. 完美退出序列 (Perfect Teardown)
        start_time = asyncio.get_event_loop().time()
        logger.info("开始执行完美退出序列 (Perfect Teardown Sequence)...")
        
        try:
            # Step A: 取消所有未完成的任务 (Task Registry)
            logger.info("[Shutdown 1/4] 正在清理后台任务注册表...")
            from services.exception_handler import exception_handler
            loop.run_until_complete(exception_handler.cancel_all_managed_tasks(timeout=5.0))
            
            # Step B: 销毁异步生成器
            logger.info("[Shutdown 2/4] 正在清理异步生成器...")
            loop.run_until_complete(loop.shutdown_asyncgens())
            
            # Step C: 关闭默认执行器 (线程池)
            logger.info("[Shutdown 3/4] 正在关闭系统执行器线程池...")
            loop.run_until_complete(loop.shutdown_default_executor())
            
            # Step D: 最后的沉淀期 (Settling Period)
            # 给一些仍在后台或传输层排队的回调一个执行机会
            logger.info("[Shutdown 4/5] 正在等待残留回调沉淀...")
            loop.run_until_complete(asyncio.sleep(0.2))
            
            # Step E: 关闭循环
            logger.info("[Shutdown 5/5] 正在释放事件循环资源...")
            loop.close()
            
        except Exception as e:
            print(f"退出序列中发生异常 (已忽略): {e}")
            
        end_time = time.time()
        duration = end_time - start_time
        logger.info(f"✨ 完美退出序列执行完毕, 耗时: {duration:.2f}s")
            
        if os.getenv("DEBUG_SHUTDOWN_HANG") == "1":
            logger.warning("🛠️ [DEBUG] 检测到 DEBUG_SHUTDOWN_HANG=1，系统将进入挂起等待以便人工调试...")
            import time
            while True:
                time.sleep(1)
                
        logger.info(f"进程即将退出, 退出码: {exit_code}")
        sys.exit(exit_code or 0)
