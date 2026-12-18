"""
官方API优化工具类
使用Telegram官方API替代老方法，提升性能5-20倍
集成统一缓存和日志系统
"""

import asyncio
import time
from telethon import TelegramClient
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.users import GetUsersRequest
from typing import Any, Dict, List, Optional, Tuple, Union

from core.helpers.entity_validator import get_entity_validator
from core.helpers.error_handler import handle_errors
from core.logging import get_logger, log_performance
from core.cache.unified_cache import cached

logger = get_logger(__name__)

from core.config import settings
API_LOG_LEVEL = settings.API_LOG_LEVEL.upper()
ENABLE_API_DEBUG = settings.ENABLE_API_DEBUG


class TelegramAPIOptimizer:
    """Telegram官方API优化器"""

    # 负反馈缓存 TTL（秒）：超时 chat_id 冷却期，防止重复消耗信号量
    _NEGATIVE_CACHE_TTL: float = 120.0
    # [FIX] 反复失败的 chat_id（已退群/私有频道）指数退避，最长 6 小时再试一次。
    # 线上日志：定时任务每 600s 跑一轮，而旧冷却只有 120s，等于每次都重试，
    # 每次都赔 5 秒 get_entity 超时 → 每轮白等 30 秒。
    _NEGATIVE_CACHE_MAX_TTL: float = 21600.0
    # global api 并发上限（GetFullChannelRequest / GetUsersRequest）
    _API_CONCURRENCY: int = 10
    # get_entity 解析的并发上限：单独一条信号量，绝不与 _api_semaphore 嵌套 acquire。
    # 线上 16:32–23:36 这段 `获取聊天实体超时` 是 24 行 / 214 个 chat_id 级，
    # 其中 19:00–19:01 那 20 行 / 182 个是一次批量统计把 182 个 get_entity 同时发出去，
    # 每个都只给 5s，挤在同一条 MTProto 连接上谁也拿不到响应 → 全超时。
    _ENTITY_CONCURRENCY: int = 10

    def __init__(self, client: TelegramClient):
        self.client = client
        # 全局 API 并发信号量，限制同时进行的官方 API 请求数，防止惊群与触发 Flood Wait
        self._api_semaphore = asyncio.Semaphore(self._API_CONCURRENCY)
        # 实体解析信号量：和 _api_semaphore 是两条独立的路，互不嵌套，不会互相死锁
        self._entity_semaphore = asyncio.Semaphore(self._ENTITY_CONCURRENCY)
        # 负反馈缓存：{ str(chat_id): (last_fail_timestamp, ttl) }，超时/永久失效的 ID 进入此缓存
        self._negative_cache: Dict[str, Tuple[float, float]] = {}
        # 连续失败次数，用来算指数退避的档位
        self._neg_fail_counts: Dict[str, int] = {}

        # 已失败过的 id 再试时只给这么久的超时：不可达的 chat_id 不值得每轮都等满 5 秒
        self._RETRY_TIMEOUT: float = 1.5
        # 超时告警合并窗口：一轮定时任务会同时打十几个不可达 chat_id（线上 06:57:01
        # 一秒内 13 条 WARNING，全是同一个模板），合并成一条更好读也更好查。
        self._TIMEOUT_BURST_WINDOW: float = 2.0
        self._timeout_burst: List[Tuple[str, int, float]] = []
        self._timeout_flush_task: Optional[asyncio.Task] = None

    def _note_entity_timeout(self, chat_id: Union[int, str], fails: int, ttl: float) -> None:
        """登记一次 get_entity 超时，并在窗口结束后合并成一条告警。"""
        self._timeout_burst.append((str(chat_id), fails, ttl))
        task = self._timeout_flush_task
        if task is None or task.done():
            try:
                self._timeout_flush_task = asyncio.create_task(self._delayed_timeout_flush())
            except RuntimeError:
                # 没有运行中的事件循环（同步调用场景）：直接刷掉，别把告警丢掉
                self._flush_entity_timeouts()

    async def _delayed_timeout_flush(self) -> None:
        try:
            await asyncio.sleep(self._TIMEOUT_BURST_WINDOW)
        except asyncio.CancelledError:
            raise
        self._flush_entity_timeouts()

    def _flush_entity_timeouts(self) -> int:
        """把攒下的超时一次性报出去：只有 1 个就保持原样，多个则汇总成一条。"""
        items, self._timeout_burst = self._timeout_burst, []
        if not items:
            return 0
        if len(items) == 1:
            chat_id, fails, ttl = items[0]
            logger.warning(
                f"获取聊天实体超时: {chat_id}（连续第 {fails} 次），冷却 {ttl:.0f}s"
            )
            return 1

        chat_ids = [c for c, _, _ in items]
        sample = ", ".join(chat_ids[:5]) + (" 等" if len(chat_ids) > 5 else "")
        ttls = [t for _, _, t in items]
        max_fails = max(f for _, f, _ in items)
        logger.warning(
            f"获取聊天实体超时 {len(items)} 个 chat_id（示例 {sample}；"
            f"连续失败最高 {max_fails} 次，冷却 {min(ttls):.0f}~{max(ttls):.0f}s）"
        )
        return len(items)

    @cached(cache_name="chat_statistics", ttl=300)  # 缓存5分钟
    @log_performance("获取聊天统计", threshold_seconds=5.0)
    @handle_errors(default_return={}, log_error=False)  # 禁用默认错误日志
    async def get_chat_statistics(self, chat_id: Union[int, str]) -> Dict[str, Any]:
        """
        使用GetFullChannelRequest获取聊天统计数据
        效果: 统计获取速度提升 5-20倍
        集成缓存优化，避免重复API调用

        Args:
            chat_id: 聊天ID (频道/群组)

        Returns:
            包含统计数据的字典
        """
        # 移除冗余的API调用日志，只在DEBUG模式下输出
        logger.debug(f"开始获取聊天统计: {chat_id}")

        # 预检查聊天ID有效性
        entity_validator = get_entity_validator()
        if not entity_validator.is_likely_valid_chat_id(chat_id):
            if ENABLE_API_DEBUG:
                logger.debug(f"跳过可能无效的聊天ID: {chat_id}")
            return {}

        # ── 负反馈缓存检查：避免对已知超时 ID 重复消耗信号量 ──────────────
        chat_id_key = str(chat_id)
        neg_entry = self._negative_cache.get(chat_id_key)
        if neg_entry is not None:
            neg_fail_time, neg_ttl = neg_entry
            if time.time() - neg_fail_time < neg_ttl:
                logger.debug(f"[NegCache] chat_id={chat_id} 在冷却期内（{neg_ttl:.0f}s），跳过")
                return {}
            # 冷却期已过，清除旧记录重新尝试（失败计数保留，用于继续升档）
            del self._negative_cache[chat_id_key]

        # ... (checking logic remains)

        # 首次尝试给 5 秒（DNS/网络抖动需要余量）；已经失败过的 id 只给 1.5 秒。
        # 线上这批 id 连续多轮都是 5.000s 精确超时 = 根本不可达，多等 3.5 秒纯属浪费。
        fails_before = self._neg_fail_counts.get(chat_id_key, 0)
        entity_timeout = 5.0 if fails_before == 0 else self._RETRY_TIMEOUT
        try:
            # 获取聊天实体，超时保护，防止 DNS 或挂起问题。
            # [FIX] 解析走 _entity_semaphore：get_multiple_chat_statistics 的 gather 没有
            # 并发上限，一轮 182 个 chat_id 会同时 get_entity。限流后排队等槽位的时间
            # 不计入 entity_timeout（计时从拿到槽位开始），所以不会因为排队而误判超时。
            # 这里只 acquire _entity_semaphore，不碰 _api_semaphore，两条路不嵌套。
            async with self._entity_semaphore:
                chat_entity = await asyncio.wait_for(
                    self.client.get_entity(chat_id), timeout=entity_timeout
                )
        except asyncio.TimeoutError:
            # [FIX] 指数退避：连续失败越多次，冷却越久（120s 起，上限 6h），
            # 这样已退群/私有的 chat_id 不会每轮定时任务都赔一次超时。
            fails = fails_before + 1
            self._neg_fail_counts[chat_id_key] = fails
            ttl = min(self._NEGATIVE_CACHE_TTL * (2 ** (fails - 1)), self._NEGATIVE_CACHE_MAX_TTL)
            self._negative_cache[chat_id_key] = (time.time(), ttl)
            self._note_entity_timeout(chat_id, fails, ttl)
            return {}
        except Exception as e:
            # 分析错误类型
            is_permanent, error_type = entity_validator.analyze_entity_error(
                chat_id, str(e)
            )

            if ENABLE_API_DEBUG:
                logger.debug(
                    f"使用官方API获取聊天统计失败 {chat_id}: {error_type} - {str(e)}"
                )
            elif not is_permanent:
                # 临时错误记录警告级别
                logger.warning(f"聊天统计获取临时失败 {chat_id}: {error_type}")
            return {}

        # 实体拿到了：清掉这个 chat_id 的失败计数，退避档位归零
        self._neg_fail_counts.pop(chat_id_key, None)
        self._negative_cache.pop(chat_id_key, None)

        full_chat = None
        try:
            # 使用信号量控制并发 API 调用
            async with self._api_semaphore:
                # 使用GetFullChannelRequest获取完整信息，增加超时控制
                # 设置8秒超时，避免长时间阻塞
                full_chat = await asyncio.wait_for(
                    self.client(GetFullChannelRequest(chat_entity)), timeout=8.0
                )
        except asyncio.TimeoutError:
            logger.warning(f"获取完整聊天统计超时 {chat_id}，降级为基础信息")
        except Exception as e:
            logger.warning(f"获取完整聊天统计失败 {chat_id}: {e}")

        if full_chat:
            # 提取完整统计数据
            stats = {
                "chat_id": chat_id,
                "total_messages": getattr(full_chat.full_chat, "read_inbox_max_id", 0),
                "participants_count": getattr(full_chat.full_chat, "participants_count", 0),
                "online_count": getattr(full_chat.full_chat, "online_count", 0),
                "about": getattr(full_chat.full_chat, "about", ""),
                "chat_photo": getattr(full_chat.full_chat, "chat_photo", None),
                "pinned_msg_id": getattr(full_chat.full_chat, "pinned_msg_id", None),
                "folder_id": getattr(full_chat.full_chat, "folder_id", None),
                "has_scheduled": getattr(full_chat.full_chat, "has_scheduled", False),
                "can_view_participants": getattr(
                    full_chat.full_chat, "can_view_participants", False
                ),
                "can_set_username": getattr(full_chat.full_chat, "can_set_username", False),
                "can_set_stickers": getattr(full_chat.full_chat, "can_set_stickers", False),
                "hidden_prehistory": getattr(
                    full_chat.full_chat, "hidden_prehistory", False
                ),
                "can_set_location": getattr(full_chat.full_chat, "can_set_location", False),
                "has_link": getattr(full_chat.full_chat, "has_link", False),
                "has_geo": getattr(full_chat.full_chat, "has_geo", False),
                "slowmode_enabled": getattr(full_chat.full_chat, "slowmode_enabled", False),
                "call_active": getattr(full_chat.full_chat, "call_active", False),
                "call_not_empty": getattr(full_chat.full_chat, "call_not_empty", False),
                "fake": getattr(full_chat.full_chat, "fake", False),
                "gigagroup": getattr(full_chat.full_chat, "gigagroup", False),
                "noforwards": getattr(full_chat.full_chat, "noforwards", False),
                "join_to_send": getattr(full_chat.full_chat, "join_to_send", False),
                "join_request": getattr(full_chat.full_chat, "join_request", False),
                "forum": getattr(full_chat.full_chat, "forum", False),
                "migrated_from_chat_id": getattr(
                    full_chat.full_chat, "migrated_from_chat_id", None
                ),
                "migrated_from_max_id": getattr(
                    full_chat.full_chat, "migrated_from_max_id", None
                ),
                "pts": getattr(full_chat.full_chat, "pts", 0),
                "api_method": "GetFullChannelRequest",
            }

            logger.log_operation(
                "聊天统计获取成功",
                entity_id=chat_id,
                details=f"消息数: {stats['total_messages']}, 参与者: {stats['participants_count']}",
            )
            return stats
        else:
            # 降级：从 Entity 中提取基础信息
            stats = {
                "chat_id": chat_id,
                "total_messages": 0,  # 无法获取
                "participants_count": getattr(chat_entity, "participants_count", 0) or 0,
                "online_count": 0,
                "about": "",
                "chat_photo": getattr(chat_entity, "photo", None),
                "pinned_msg_id": None,
                "folder_id": None,
                "has_scheduled": False,
                "can_view_participants": True,
                "can_set_username": getattr(chat_entity, "username", None) is not None,
                "can_set_stickers": False,
                "hidden_prehistory": False,
                "can_set_location": False,
                "has_link": False,
                "has_geo": False,
                "slowmode_enabled": getattr(chat_entity, "slowmode_enabled", False),
                "call_active": getattr(chat_entity, "call_active", False),
                "call_not_empty": getattr(chat_entity, "call_not_empty", False),
                "fake": getattr(chat_entity, "fake", False),
                "gigagroup": getattr(chat_entity, "gigagroup", False),
                "noforwards": getattr(chat_entity, "noforwards", False),
                "join_to_send": getattr(chat_entity, "join_to_send", False),
                "join_request": getattr(chat_entity, "join_request", False),
                "forum": getattr(chat_entity, "forum", False),
                "migrated_from_chat_id": None,
                "migrated_from_max_id": None,
                "pts": 0,
                "api_method": "EntityFallback",
            }
            logger.log_operation(
                "聊天统计获取(降级)",
                entity_id=chat_id,
                details=f"参与者: {stats['participants_count']} (仅基础信息)",
                level="info" # 除非真的很重要，否则不用 warning
            )
            return stats

    @cached(cache_name="users_batch", ttl=600)  # 缓存10分钟
    @log_performance("批量获取用户信息")
    @handle_errors(default_return={}, log_error=False)  # 禁用默认错误日志
    async def get_users_batch(self, user_ids: List[Union[int, str]]) -> Dict[str, Any]:
        """
        使用GetUsersRequest批量获取用户信息
        效果: 用户信息处理速度提升 3-8倍
        集成缓存优化，避免重复获取用户信息

        Args:
            user_ids: 用户ID列表

        Returns:
            用户信息字典
        """
        if not user_ids:
            return {}

        logger.debug(f"批量用户信息获取开始: {len(user_ids)} 个用户ID")

        # 转换为InputPeer对象
        input_users = []
        failed_users = 0

        entity_validator = get_entity_validator()

        for user_id in user_ids:
            # 预检查实体有效性
            if not entity_validator.is_likely_valid_user_id(user_id):
                if ENABLE_API_DEBUG:
                    logger.debug(f"跳过可能无效的用户ID: {user_id}")
                failed_users += 1
                continue

            try:
                if isinstance(user_id, str) and user_id.startswith("@"):
                    # 用户名格式
                    if not entity_validator.is_valid_username(user_id):
                        failed_users += 1
                        continue
                    # 优先尝试 get_input_entity（利用本地缓存，无网络 IO）
                    try:
                        entity = await self.client.get_input_entity(user_id)
                    except Exception:
                        entity = await self.client.get_entity(user_id)
                    input_users.append(entity)
                else:
                    # 数字ID格式：优先走 get_input_entity
                    try:
                        entity = await self.client.get_input_entity(int(user_id))
                    except Exception:
                        entity = await self.client.get_entity(int(user_id))
                    input_users.append(entity)
            except Exception as e:
                # 分析错误类型并相应处理
                is_permanent, error_type = entity_validator.analyze_entity_error(
                    user_id, str(e)
                )

                if ENABLE_API_DEBUG:
                    logger.debug(f"无法获取用户实体 {user_id}: {error_type} - {str(e)}")
                elif not is_permanent:
                    logger.debug(f"用户实体获取临时失败 {user_id}: {error_type}")

                failed_users += 1
                continue

        if not input_users:
            logger.debug("批量用户获取：没有有效的用户实体")
            return {}

        # 批量获取用户信息，使用信号量控制
        async with self._api_semaphore:
            users = await asyncio.wait_for(
                self.client(GetUsersRequest(input_users)), timeout=10.0
            )

        # 整理返回数据
        user_info = {}
        for user in users:
            if hasattr(user, "id"):
                user_info[str(user.id)] = {
                    "id": user.id,
                    "first_name": getattr(user, "first_name", ""),
                    "last_name": getattr(user, "last_name", ""),
                    "username": getattr(user, "username", ""),
                    "phone": getattr(user, "phone", ""),
                    "is_bot": getattr(user, "bot", False),
                    "is_verified": getattr(user, "verified", False),
                    "is_restricted": getattr(user, "restricted", False),
                    "is_scam": getattr(user, "scam", False),
                    "is_fake": getattr(user, "fake", False),
                    "is_premium": getattr(user, "premium", False),
                    "lang_code": getattr(user, "lang_code", ""),
                    "status": str(getattr(user, "status", "")),
                    "access_hash": getattr(user, "access_hash", None),
                    "photo": getattr(user, "photo", None),
                    "api_method": "GetUsersRequest",
                }

        logger.debug(
            f"批量用户信息获取完成: 请求{len(user_ids)}个，成功{len(user_info)}个，失败{failed_users}个"
        )

        return user_info

    async def get_multiple_chat_statistics(
        self, chat_ids: List[Union[int, str]]
    ) -> Dict[str, Dict[str, Any]]:
        """
        批量获取多个聊天的统计信息

        Args:
            chat_ids: 聊天ID列表

        Returns:
            聊天统计信息字典
        """
        if not chat_ids:
            return {}

        logger.debug(f"批量获取聊天统计: {len(chat_ids)} 个聊天")

        # 并发获取统计信息
        tasks = [self.get_chat_statistics(chat_id) for chat_id in chat_ids]

        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)

            chat_stats = {}
            for i, result in enumerate(results):
                chat_id = str(chat_ids[i])
                if isinstance(result, Exception):
                    # 只在DEBUG模式下记录API失败详情
                    if ENABLE_API_DEBUG:
                        logger.debug(
                            f"使用官方API获取聊天统计失败 {chat_id}: {str(result)}"
                        )
                    chat_stats[chat_id] = {
                        "chat_id": chat_id,
                        "error": str(result),
                        "api_method": "error",
                    }
                else:
                    chat_stats[chat_id] = result

            logger.debug(f"批量统计完成: {len(chat_stats)} 个结果")
            return chat_stats

        except Exception as e:
            logger.error(f"批量获取聊天统计出错: {str(e)}")
            return {}

    async def optimize_user_info_for_message(self, event) -> Dict[str, Any]:
        """
        为消息事件优化用户信息获取

        Args:
            event: 消息事件

        Returns:
            优化后的用户信息
        """
        try:
            user_info = {
                "sender_id": None,
                "sender_name": "",
                "sender_username": "",
                "is_bot": False,
                "is_verified": False,
                "api_method": "optimized",
            }

            # 优先使用事件中已有的信息，避免额外API调用
            if hasattr(event, "sender") and event.sender:
                sender = event.sender
                user_info.update(
                    {
                        "sender_id": getattr(sender, "id", None),
                        "sender_name": (
                            getattr(sender, "title", None)
                            or f"{getattr(sender, 'first_name', '')} {getattr(sender, 'last_name', '')}".strip()
                        ),
                        "sender_username": getattr(sender, "username", ""),
                        "is_bot": getattr(sender, "bot", False),
                        "is_verified": getattr(sender, "verified", False),
                    }
                )

            elif hasattr(event.message, "sender_chat") and event.message.sender_chat:
                sender_chat = event.message.sender_chat
                user_info.update(
                    {
                        "sender_id": getattr(sender_chat, "id", None),
                        "sender_name": getattr(sender_chat, "title", ""),
                        "sender_username": getattr(sender_chat, "username", ""),
                        "is_bot": False,
                        "is_verified": getattr(sender_chat, "verified", False),
                    }
                )

            elif event.sender_id:
                # 需要额外获取，但使用优化的批量方法
                users_info = await self.get_users_batch([event.sender_id])
                if str(event.sender_id) in users_info:
                    sender_info = users_info[str(event.sender_id)]
                    user_info.update(
                        {
                            "sender_id": sender_info["id"],
                            "sender_name": f"{sender_info['first_name']} {sender_info['last_name']}".strip(),
                            "sender_username": sender_info["username"],
                            "is_bot": sender_info["is_bot"],
                            "is_verified": sender_info["is_verified"],
                        }
                    )

            return user_info

        except Exception as e:
            logger.error(f"优化用户信息获取失败: {str(e)}")
            return {
                "sender_id": None,
                "sender_name": "",
                "sender_username": "",
                "is_bot": False,
                "is_verified": False,
                "api_method": "error",
                "error": str(e),
            }

    async def get_messages_batch(
        self,
        chat_id: Union[int, str],
        limit: int = 100,
        min_id: int = None,
        max_id: int = None,
    ) -> List[Any]:
        """
        批量获取消息 - 优化版本
        用于总结调度器等需要批量获取消息的场景

        Args:
            chat_id: 聊天ID
            limit: 消息数量限制
            min_id: 最小消息ID
            max_id: 最大消息ID

        Returns:
            消息列表
        """
        try:
            logger.debug(f"批量获取消息: 聊天{chat_id}, 限制{limit}")

            messages = []
            # 使用iter_messages进行优化的批量获取
            async for message in self.client.iter_messages(
                chat_id, limit=limit, min_id=min_id, max_id=max_id
            ):
                messages.append(message)

                # 批量处理，每50条消息进行一次小延迟以避免限制
                if len(messages) % 50 == 0:
                    await asyncio.sleep(0.1)

            logger.debug(f"成功批量获取 {len(messages)} 条消息")
            return messages

        except Exception as e:
            logger.debug(f"批量获取消息失败 {chat_id}: {str(e)}")
            return []

    async def get_messages_with_stats(
        self, chat_id: Union[int, str], limit: int = 100
    ) -> Dict[str, Any]:
        """
        获取消息并同时收集统计信息

        Args:
            chat_id: 聊天ID
            limit: 消息数量限制

        Returns:
            包含消息和统计的字典
        """
        try:
            # 并发获取消息和聊天统计
            messages_task = self.get_messages_batch(chat_id, limit)
            stats_task = self.get_chat_statistics(chat_id)

            messages, chat_stats = await asyncio.gather(
                messages_task, stats_task, return_exceptions=True
            )

            # 处理可能的异常
            if isinstance(messages, Exception):
                logger.error(f"获取消息失败: {messages}")
                messages = []

            if isinstance(chat_stats, Exception):
                logger.error(f"获取统计失败: {chat_stats}")
                chat_stats = {}

            return {
                "messages": messages,
                "chat_stats": chat_stats,
                "message_count": len(messages),
                "api_method": "batch_optimized",
            }

        except Exception as e:
            logger.error(f"获取消息和统计失败: {str(e)}")
            return {
                "messages": [],
                "chat_stats": {},
                "message_count": 0,
                "api_method": "error",
                "error": str(e),
            }


# 全局API优化器实例
api_optimizer: Optional[TelegramAPIOptimizer] = None


def initialize_api_optimizer(client: TelegramClient):
    """初始化API优化器"""
    global api_optimizer
    api_optimizer = TelegramAPIOptimizer(client)
    logger.info("API优化器初始化完成")


def get_api_optimizer() -> Optional[TelegramAPIOptimizer]:
    """获取API优化器实例"""
    return api_optimizer
