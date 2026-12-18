from core.pipeline import Middleware
from core.exceptions import PermanentError, TransientError
from services.queue_service import FloodWaitException, forward_messages_queued
from services.smart_buffer import smart_buffer
from services.send_channel import (
    CHANNEL_USER,
    client_for,
    pick_channel,
    send_channels,
)
import json
import logging
import asyncio
import time
from core.helpers.forward_recorder import forward_recorder


logger = logging.getLogger(__name__)


class _PermanentFailureLimiter:
    """永久失败的日志聚合：同一个错误 5 分钟内只报一条，其余次数合并进下一条。

    线上 12-12 的一条 `MessageIdInvalid` 让 sender 打了两条 ERROR
    （「发送任务失败」+「规则推送失败」），pipeline 每层再各打一条，单次失败
    18 行 ERROR、直接触发 PROD_LOG_ERR_BURST。永久失败是业务结果（源消息被删 /
    目标拒收 / 无权限），不是 bug，所以：降到 WARNING + 按 (错误类型, 错误文本) 聚合，
    被压掉的次数不丢，只是换个说法。
    """

    def __init__(self, interval: float = 300.0):
        self.interval = interval
        self._last: dict = {}
        self._suppressed: dict = {}
        self._total: dict = {}

    def should_log(self, key) -> tuple:
        now = time.time()
        self._total[key] = self._total.get(key, 0) + 1
        last = self._last.get(key, 0.0)
        if now - last >= self.interval:
            suppressed = self._suppressed.pop(key, 0)
            self._last[key] = now
            return True, suppressed
        self._suppressed[key] = self._suppressed.get(key, 0) + 1
        return False, 0

    def total(self, key) -> int:
        return self._total.get(key, 0)


_permanent_failure_limiter = _PermanentFailureLimiter(300.0)


def _log_permanent_send_failure(error) -> None:
    """永久发送失败的唯一日志出口（WARNING + 聚合）。"""
    key = (type(error).__name__, str(error)[:160])
    should_log, suppressed = _permanent_failure_limiter.should_log(key)
    if not should_log:
        return
    merged = f"；近 5 分钟另有 {suppressed} 次同类失败已合并" if suppressed else ""
    logger.warning(
        f"❌ [发送器] 规则推送失败(永久，不再重试): {error}"
        f"（同类累计 {_permanent_failure_limiter.total(key)}{merged}）"
    )


def _is_retryable_send_error(error: Exception) -> bool:
    if isinstance(error, (FloodWaitException, TransientError)):
        return True
    try:
        from core.helpers.smart_retry import retry_manager
        return retry_manager.should_retry(error)
    except ImportError:
        logger.debug("smart retry manager unavailable", exc_info=True)
        return isinstance(error, (TimeoutError, ConnectionError))


def _resolve_send_mode(ctx, rule):
    """判定单条 context 的发送模式：(mode, modified_text, ai_summary)。

    逐字照搬原 _execute_send 里的判定式，唯一区别是改成**按 ctx 求值**，而不是拿
    primary_ctx 代表整批 —— 一个缓冲区里完全可以同时有「命中关键词替换」和「原样转发」
    两条消息，用 primary 代表整批会把改写结果漏发（内容泄漏），或把原样消息也改写。
    """
    modified_text = ctx.metadata.get(f'modified_text_{rule.id}') or ctx.metadata.get('modified_text')
    summary = ctx.metadata.get('ai_summary')
    should_copy = (
        (bool(modified_text)
         or getattr(rule, 'is_replace', False)
         or getattr(rule, 'is_ai', False)
         or getattr(rule, 'is_original_sender', True) is False)
        and not getattr(rule, 'force_pure_forward', False)
    )
    return ('copy' if should_copy else 'forward', modified_text, summary)


def _outcome_key(rule):
    """发送结果按 (ctx, rule) 记账：同一个 ctx 会同时推给多条规则并行发送。"""
    return f'_send_outcome_{rule.id}'


def _unit_key(ctx):
    """同一相册的成员必须归到同一个单元，否则批次边界会把相册切碎。"""
    message_obj = getattr(ctx, 'message_obj', None)
    grouped_id = getattr(message_obj, 'grouped_id', None) if message_obj is not None else None
    if grouped_id:
        return (ctx.chat_id, grouped_id)
    return (ctx.chat_id, 'msg', ctx.message_id)


class SenderMiddleware(Middleware):
    def __init__(self, event_bus):
        self.bus = event_bus

    async def process(self, ctx, next_call):
        forward_rules = [
            r for r in ctx.rules
            if r.target_chat and not getattr(r, 'enable_only_push', False)
        ]

        if forward_rules:
            # 如果是媒体组，则启用智能缓冲区聚合
            # 文本消息也可以选择性启用，这里我们为所有转发规则启用聚合逻辑
            push_tasks = []
            for rule in forward_rules:
                push_tasks.append(asyncio.create_task(self._push_rule_to_buffer(ctx, rule)))

            # [RecursionError 根因之一] 这里原来用 asyncio.gather —— 它返回的是
            # _GatheringFuture，而 _GatheringFuture.cancel() 的实现是：
            #     for child in self._children:
            #         if child.cancel(msg=msg): ...
            # 一旦上层（wait_for / asyncio.timeout）取消，取消链就会沿着
            # gather→child task→它等待的 gather→… 一路递归；线上实测递归 990 层
            # 直接撞上 Python 的 1000 层上限（RecursionError in Task.cancel）。
            # asyncio.wait 只是"等一组 task"，不构造聚合 future，取消只走一层。
            try:
                await asyncio.wait(push_tasks)
            except asyncio.CancelledError:
                for _t in push_tasks:
                    _t.cancel()
                raise

            results = []
            for _t in push_tasks:
                _exc = _t.exception()
                results.append(_exc if _exc is not None else _t.result())
            errors = [r for r in results if isinstance(r, BaseException)]
            for _err in errors:
                if isinstance(_err, PermanentError):
                    # 永久失败（源消息被删 / 目标拒收 / 无权限）是业务结果，不是 bug：
                    # 降到 WARNING 并聚合，别让一次失败刷出一串 ERROR。
                    _log_permanent_send_failure(_err)
                else:
                    logger.error(f"❌ [发送器] 规则推送失败: {_err!r}")
            if errors:
                # [FIX] 可重试的优先抛出，让 worker 走 retry；其余也必须抛，不能静默
                for _err in errors:
                    if isinstance(_err, (FloodWaitException, TransientError)):
                        raise _err
                raise errors[0]

        await next_call()

    async def _push_rule_to_buffer(self, ctx, rule):
        """推入缓冲区，并且**只按自己这条消息的结果**决定重试 / 失败。

        原来 do_send 一抛异常，共享 flush_future 上等待的 N 个任务会一起重排、
        一起重发已经成功的那部分 → 批量越大重复越狠（去重锁已提交也拦不住）。
        """
        try:
            target_id = int(rule.target_chat.telegram_chat_id)

            # 定义实际发送逻辑：结果按 ctx 写回 metadata，绝不整批抛出
            async def do_send(buffered_ctxs: list, bound_rule=rule):
                await self._execute_send(bound_rule, buffered_ctxs)

            # 推入缓冲区（阻塞到本批发车）
            await smart_buffer.push(
                rule.id,
                target_id,
                ctx,
                do_send
            )

            outcome = ctx.metadata.pop(_outcome_key(rule), None)
            if outcome is None:
                # buffer 在轮到本 ctx 之前就崩了（或 _flush 提前 return）→ 当作可重试
                raise TransientError(f"send outcome missing: rule={rule.id} target={target_id}")
            if not outcome.get('ok'):
                exc = outcome.get('exc') or RuntimeError('send failed without exception detail')
                if isinstance(exc, PermanentError):
                    # 永久失败：日志由 process() 统一聚合输出（WARNING），这里不重复打
                    raise exc
                if isinstance(exc, (FloodWaitException, TransientError)):
                    logger.error(
                        f"❌ [发送器] 发送任务失败: 规则ID={rule.id}, 目标={target_id}, 错误={exc}"
                    )
                    raise exc
                if _is_retryable_send_error(exc):
                    logger.error(
                        f"❌ [发送器] 发送任务失败: 规则ID={rule.id}, 目标={target_id}, 错误={exc}"
                    )
                    raise TransientError(str(exc)) from exc
                # [FIX] 非可重试错误（400/403/ChatWriteForbidden/ChannelPrivate）必须上抛。
                # 原来这里直接落到函数末尾隐式 return None，worker 会把任务标成 completed，
                # 用户永远不知道这条消息没发出去。
                # 这类是**永久业务结果**（Telegram 明确拒绝这条消息），不是 bug：
                # 统一转成 PermanentError 交给 process() 按 WARNING 聚合输出，
                # 不再在这里打 ERROR（一次失败一条 ERROR + pipeline 每层一条 = 线上 18 行）。
                raise PermanentError(
                    f"send failed rule={rule.id} target={target_id}: {exc}"
                ) from exc

        except (FloodWaitException, TransientError, PermanentError):
            raise
        except Exception as e:
            logger.error(f"❌ [发送器] 推入缓冲区失败: {e}", exc_info=True)
            # [FIX] 任何异常都上抛，由 worker 决定 retry/fail；吞掉等于伪造成功
            raise

    # ------------------------------------------------------------------
    # 批次编排：单元(相册 / 单条) → 相邻同模式 run
    # ------------------------------------------------------------------
    def _plan_units(self, ctxs, rule):
        units = []
        for c in ctxs:
            mode, modified_text, summary = _resolve_send_mode(c, rule)
            key = _unit_key(c)
            if units and units[-1]['key'] == key and key[1] != 'msg':
                units[-1]['ctxs'].append(c)
                units[-1]['modes'].append(mode)
            else:
                units.append({
                    'key': key,
                    'ctxs': [c],
                    'modes': [mode],
                    'modified_text': modified_text,
                    'summary': summary,
                })

        for u in units:
            # 相册里只要有一条判定为 copy，整组走 copy：否则会出现
            # 「改写过的相册被原样转发」，那是内容泄漏
            u['mode'] = 'copy' if 'copy' in u['modes'] else 'forward'

        runs = []
        for u in units:
            if runs and runs[-1]['mode'] == u['mode']:
                runs[-1]['units'].append(u)
                runs[-1]['ctxs'].extend(u['ctxs'])
            else:
                runs.append({'mode': u['mode'], 'units': [u], 'ctxs': list(u['ctxs'])})
        return units, runs

    async def _execute_send(self, rule, all_ctxs):
        """真正的发送执行逻辑（批次编排 + 逐条记账，永不整批抛出）。"""
        target_id = int(rule.target_chat.telegram_chat_id)
        primary_ctx = all_ctxs[0]

        try:
            # [Simulation Check]
            if getattr(primary_ctx, 'is_sim', False):
                for c in all_ctxs:
                    mode = _resolve_send_mode(c, rule)[0]
                    c.log_trace("Sender", "SIMULATED_SEND", {
                        "rule_id": rule.id,
                        "target_id": target_id,
                        "would_send_mode": mode,
                    })
                    c.metadata[_outcome_key(rule)] = {'ok': True, 'simulated': True, 'mode': mode}
                return

            units, runs = self._plan_units(all_ctxs, rule)
            self._assign_channels(rule, units)
            logger.debug(
                f"📦 [发送器] 批次编排: rule={rule.id} target={target_id} "
                f"ctx={len(all_ctxs)} 单元={len(units)} run={len(runs)}"
            )

            for run in runs:
                if run['mode'] == 'copy':
                    for unit in run['units']:
                        await self._send_copy_unit(rule, target_id, unit)
                else:
                    # 未开多通道时 _split_run_by_channel 只返回一个 (user, run)，
                    # 与旧行为字面等价；开了才会按单元所属通道切成多段。
                    for channel, sub_run in self._split_run_by_channel(run):
                        await self._send_forward_run(rule, target_id, sub_run, channel)

        except Exception as e:
            logger.error(
                f"❌ [发送器] 批次编排失败: 规则ID={rule.id}, 目标={target_id}, 错误={e}",
                exc_info=True,
            )
            for c in all_ctxs:
                if _outcome_key(rule) not in c.metadata:
                    c.metadata[_outcome_key(rule)] = {'ok': False, 'exc': e}

        # —— 逐条记账：事件 / 去重提交 / 转发记录 / 源消息清理 ——
        sent_ctxs = []
        for c in all_ctxs:
            outcome = c.metadata.get(_outcome_key(rule)) or {'ok': False, 'exc': RuntimeError('no outcome')}
            if outcome.get('ok'):
                sent_ctxs.append(c)
                await self._emit_success(c, rule, target_id, outcome)
            else:
                await self._emit_failure(c, rule, target_id, outcome.get('exc'))

        # 去重提交必须逐条：原来只提交 primary，其余 N-1 条永远进不了去重库，
        # 下次同一内容还会被再转发一遍
        if getattr(rule, 'enable_dedup', False):
            for c in sent_ctxs:
                try:
                    from services.dedup_service import dedup_service
                    await dedup_service.commit(target_id, c.message_obj)
                except Exception as dd_e:
                    logger.warning(f"dedup commit failed (target={target_id}, msg={c.message_id}): {dd_e}")

        # 转发记录逐条落，事后才能按 message_id 追「这条到底发没发」
        await asyncio.gather(*[
            self._record_forward(c, rule, target_id, c.metadata.get(_outcome_key(rule)) or {})
            for c in sent_ctxs
        ], return_exceptions=True)

        # 清理源消息：只删真正发出去的 id，一次删完
        to_delete = [c for c in sent_ctxs if c.metadata.get('delete_source_message')]
        if to_delete:
            try:
                await self._cleanup_source(primary_ctx, [c.message_id for c in to_delete])
            except Exception as cl_e:
                logger.warning(f"cleanup source failed: {cl_e}")

    def _assign_channels(self, rule, units):
        """为每个发送单元（相册整体 / 单条）决定通道，并把决定写回 ctx。

        三个不变量（比开关更硬）：
          1. 决策单位是**单元**，相册整组同一个通道；
          2. 一旦写进 ctx.metadata['send_channel'] 就不再改 —— 重试 / 重排队 / 重启都走同一条，
             因为 Telegram 的 random_id 去重按账号隔离，换账号等于放行第二次发送；
          3. 默认模式（user_only）下 pick_channel 恒返回 user → 零行为变化。
        """
        for unit in units:
            sticky = None
            for c in unit['ctxs']:
                value = c.metadata.get('send_channel')
                if value:
                    sticky = value
                    break
            source_chat_id = unit['ctxs'][0].chat_id
            channel = pick_channel(rule.id, unit['key'], source_chat_id=source_chat_id, sticky=sticky)
            unit['channel'] = channel
            for c in unit['ctxs']:
                c.metadata['send_channel'] = channel

        if send_channels.is_multi():
            counts = {}
            for u in units:
                counts[u['channel']] = counts.get(u['channel'], 0) + 1
            logger.debug(
                f"🔀 [发送器] 通道分配: rule={rule.id} 单元={len(units)} 分布={counts}"
            )

    def _split_run_by_channel(self, run):
        """把一段相邻同模式的 forward run 按单元通道切成多段（保持原顺序）。

        只切 forward：copy 是一个单元一次发送，本来就不会跨通道合并。
        """
        buckets = {}
        order = []
        for unit in run['units']:
            channel = unit.get('channel', CHANNEL_USER)
            if channel not in buckets:
                buckets[channel] = {'mode': run['mode'], 'units': [], 'ctxs': []}
                order.append(channel)
            buckets[channel]['units'].append(unit)
            buckets[channel]['ctxs'].extend(unit['ctxs'])
        return [(channel, buckets[channel]) for channel in order]

    async def _send_forward_run(self, rule, target_id, run, channel: str = CHANNEL_USER):
        """一段连续 forward 用一次（或按块分批的）批量请求发出去。"""
        ctxs = run['ctxs']
        primary_ctx = ctxs[0]
        ids = []
        for c in ctxs:
            ids.append(int(c.message_id))
            if getattr(c, 'is_group', False) and getattr(c, 'related_tasks', None):
                for t in c.related_tasks:
                    try:
                        p = json.loads(t.task_data)
                        if p.get('message_id'):
                            ids.append(int(p['message_id']))
                    except Exception as e:
                        logger.debug(f"Skipping related task with invalid forwarding payload: {e}")
        # 去重但保持顺序：相册连续性靠顺序，绝不能 sort（会把相册拆散）或裸 set（顺序随机）
        ids = list(dict.fromkeys(ids))

        message_thread_id = getattr(rule, 'message_thread_id', None)
        try:
            from core.helpers.id_utils import get_display_name_async
            from core.helpers.smart_retry import retry_manager

            chat_display = await get_display_name_async(primary_ctx.chat_id)
            logger.debug(
                f"🚀 [发送器] 纯转发(批): 来源={chat_display}({primary_ctx.chat_id}), "
                f"目标={target_id}, 消息ID列表={ids}"
            )
            details = await retry_manager.execute(
                forward_messages_queued,
                client_for(channel, primary_ctx),
                source_chat_id=primary_ctx.chat_id,
                target_chat_id=target_id,
                messages=ids,
                message_thread_id=message_thread_id,
                channel=channel,
                return_details=True,
            )
            failed_ids = {}
            sent_ids = ids
            if isinstance(details, dict):
                failed_ids = {int(k): v for k, v in (details.get('failed_ids') or {}).items()}
                sent_ids = details.get('sent_ids') or ids

            for c in ctxs:
                if int(c.message_id) in failed_ids:
                    # 带上 rule/target/消息ID：聚合后的 WARNING 只有这一条能说明「谁没发出去」，
                    # 光有 Telethon 的报错文本看不出是哪条规则、哪条消息。
                    c.metadata[_outcome_key(rule)] = {
                        'ok': False,
                        'exc': PermanentError(
                            f"send failed rule={rule.id} target={target_id} "
                            f"msg={c.message_id}: {failed_ids[int(c.message_id)]}"
                        ),
                        'mode': 'forward',
                        'channel': channel,
                    }
                else:
                    c.metadata[_outcome_key(rule)] = {
                        'ok': True, 'mode': 'forward', 'sent_ids': sent_ids, 'channel': channel,
                    }
            logger.debug(
                f"🚀 [发送器] 纯转发执行成功: 目标={target_id}, 规则ID={rule.id}, 条数={len(sent_ids)}"
            )
        except Exception as e:
            # 整段失败：本段每条 ctx 各自标记（shared future 不会互相污染）
            for c in ctxs:
                c.metadata[_outcome_key(rule)] = {'ok': False, 'exc': e, 'mode': 'forward', 'channel': channel}

    async def _send_copy_unit(self, rule, target_id, unit):
        """copy 单元：单条一次 / 相册一次多媒体。

        原来是「整批只用 primary 发一次」，非相册的多条 copy 会被静默丢掉 N-1 条。
        """
        ctxs = unit['ctxs']
        primary_ctx = ctxs[0]
        modified_text = unit.get('modified_text')
        summary = unit.get('summary')
        message_thread_id = getattr(rule, 'message_thread_id', None)
        buttons = primary_ctx.metadata.get('buttons') or getattr(primary_ctx, 'buttons', None)
        reply_to = primary_ctx.metadata.get('reply_to_msg_id') or getattr(primary_ctx, 'reply_to_msg_id', None)

        try:
            from core.helpers.unified_sender import UnifiedSender
            from core.helpers.smart_retry import retry_manager

            channel = unit.get('channel', CHANNEL_USER)
            sender = UnifiedSender(client_for(channel, primary_ctx))
            send_kwargs = {
                'buttons': buttons,
                'reply_to': reply_to,
                'message_thread_id': message_thread_id,
            }

            if summary and getattr(rule, 'is_summary', False):
                final_text = summary
                logger.debug(f"Using AI summary for rule {rule.id} (length={len(final_text)})")
            else:
                final_text = modified_text or primary_ctx.message_obj.text or ""

            media_to_send = None
            if primary_ctx.is_group and primary_ctx.group_messages:
                media_to_send = [m.media for m in primary_ctx.group_messages if m.media]
            elif primary_ctx.message_obj.media:
                media_to_send = primary_ctx.message_obj.media

            await retry_manager.execute(
                sender.send,
                target_id,
                text=final_text,
                media=media_to_send,
                channel=channel,
                **send_kwargs
            )
            for c in ctxs:
                c.metadata[_outcome_key(rule)] = {'ok': True, 'mode': 'copy', 'channel': channel}
            logger.debug(
                f"🚀 [发送器] 消息发送成功 (Unified): 目标={target_id}, 规则ID={rule.id}, 条数={len(ctxs)}"
            )
        except Exception as e:
            for c in ctxs:
                c.metadata[_outcome_key(rule)] = {
                    'ok': False, 'exc': e, 'mode': 'copy',
                    'channel': unit.get('channel', CHANNEL_USER),
                }

    async def _emit_success(self, ctx, rule, target_id, outcome):
        """按条发 FORWARD_SUCCESS（统计 / rule_logs / chat_statistics 都靠它计数）。"""
        try:
            duration = (time.time() - ctx.start_time) * 1000 if getattr(ctx, 'start_time', 0) else 0

            # 提取消息类型
            from core.helpers.msg_utils import detect_message_type
            msg_type = detect_message_type(ctx.message_obj)
            mode = outcome.get('mode') or _resolve_send_mode(ctx, rule)[0]
            modified_text = (ctx.metadata.get(f'modified_text_{rule.id}')
                             or ctx.metadata.get('modified_text'))

            await self.bus.publish("FORWARD_SUCCESS", {
                "rule_id": rule.id,
                "msg_id": ctx.message_id,
                "target_id": target_id,
                "timestamp": ctx.message_obj.date.isoformat(),
                "mode": mode,
                "channel": outcome.get('channel') or CHANNEL_USER,
                "used_ai_summary": bool(ctx.metadata.get('ai_summary') and getattr(rule, 'is_summary', False)),
                "duration": duration,
                "msg_text": modified_text or ctx.message_obj.text,
                "msg_type": msg_type
            }, wait=True)
        except Exception as e:
            logger.warning(f"emit FORWARD_SUCCESS failed (msg={ctx.message_id}): {e}")

    async def _emit_failure(self, ctx, rule, target_id, exc):
        try:
            duration = (time.time() - ctx.start_time) * 1000 if getattr(ctx, 'start_time', 0) else 0
            await self.bus.publish("FORWARD_FAILED", {
                "rule_id": rule.id,
                "error": str(exc),
                "duration": duration,
                "ctx_task_id": getattr(ctx, 'task_id', None)
            }, wait=True)
        except Exception as e:
            logger.warning(f"emit FORWARD_FAILED failed (msg={ctx.message_id}): {e}")

        # [FIX] 登记失败规则，供 DedupMiddleware 回滚去重锁 —— 必须逐条精确标记：
        # 整批统一 append 会把已成功消息的锁也回滚（重复），完全不标又会永久跳过（漏发）
        try:
            if not hasattr(ctx, "failed_rules"):
                ctx.failed_rules = []
            if rule.id not in ctx.failed_rules:
                ctx.failed_rules.append(rule.id)
        except Exception:
            pass

    async def _record_forward(self, ctx, rule, target_id, outcome):
        try:
            record_id = await forward_recorder.record_forward(
                message_obj=ctx.message_obj,
                source_chat_id=ctx.chat_id,
                target_chat_id=target_id,
                rule_id=rule.id,
                forward_type=outcome.get('mode') or 'forward',
                additional_info={
                    "trace_id": ctx.metadata.get("trace_id"),
                    "task_id": getattr(ctx, "task_id", None)
                }
            )
            logger.debug(f"Forward recorded: {record_id}")
        except Exception as fr_e:
            logger.warning(f"Failed to record forward: {fr_e}")

    async def _cleanup_source(self, ctx, message_ids):
        """清理源消息逻辑"""
        try:
            from core.helpers.common import get_main_module
            group_id = ctx.metadata.get('delete_group_id')
            chat_id = ctx.chat_id

            main = await get_main_module()
            client = main.user_client if (main and hasattr(main, 'user_client')) else ctx.client

            logger.info(f"🗑️ [Cleanup] 开始清理源消息: {message_ids}")
            await client.delete_messages(chat_id, message_ids)
        except Exception as e:
            logger.error(f"⚠️ Failed to delete source messages: {e}")
