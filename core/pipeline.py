import logging
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import List, Any, Callable, Dict, Optional
from core.context import trace_id_var
from core.logging import short_id

logger = logging.getLogger(__name__)

# 异常在中间件链上会逐层被重新抛出。每层都打一条带完整堆栈的 ERROR 时，
# 一次发送失败会按「中间件层数」放大（线上实测 7 层 → 12 个 traceback，
# 单条消息失败就够触发日志告警风暴）。用这个标记保证同一次失败只由
# 第一个观察到它的层打一次堆栈，其余层降级为 debug。
_LOGGED_ATTR = "_pipeline_error_logged"

@dataclass
class MessageContext:
    client: Any                 # Telethon Client
    task_id: int                # TaskQueue ID
    chat_id: int
    message_id: int
    message_obj: Any            # Telethon Message 对象
    
    # 流程控制
    rules: List[Any] = field(default_factory=list)
    is_terminated: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)
    error: Optional[Exception] = None # 记录处理过程中的错误
    failed_rules: List[int] = field(default_factory=list) # 记录失败的规则ID
    
    # 媒体组支持
    is_group: bool = False
    group_messages: List[Any] = field(default_factory=list)
    related_tasks: List[Any] = field(default_factory=list)
    
    # Time tracking
    start_time: float = field(default_factory=lambda: 0.0)

    # 模拟模式
    is_sim: bool = field(default_factory=bool)
    trace: List[Dict[str, Any]] = field(default_factory=list)

    def log_trace(self, step: str, status: str, details: Optional[Dict[str, Any]] = None) -> None:
        if self.is_sim:
            self.trace.append({
                "step": step,
                "status": status,
                "details": details or {},
                "timestamp": 0 # Placeholder
            })

class Middleware(ABC):
    @abstractmethod
    async def process(self, ctx: MessageContext, _next_call: Callable) -> None:
        pass

class Pipeline:
    def __init__(self) -> None:
        self.middlewares: List[Middleware] = []

    def add(self, middleware: Middleware) -> "Pipeline":
        self.middlewares.append(middleware)
        return self

    async def execute(self, ctx: MessageContext) -> None:
        # 生成唯一标识符 (Trace ID)
        trace_id = uuid.uuid4().hex[:8]
        token = trace_id_var.set(trace_id)
        
        # 记录起始时间
        import time
        ctx.start_time = time.time()
        
        # 注入到 metadata 以便后续使用
        ctx.metadata["trace_id"] = trace_id

        try:
            from core.helpers.id_utils import get_display_name_async
            chat_display = await get_display_name_async(ctx.chat_id)
            logger.debug(f"🔄 [Pipeline] 开始执行流程，TraceID={trace_id}, 任务ID={short_id(ctx.task_id)}, 来源={chat_display}({ctx.chat_id}), 消息ID={ctx.message_id}")
            
            async def _next(index: int) -> None:
                if index < len(self.middlewares) and not ctx.is_terminated:
                    middleware_name = type(self.middlewares[index]).__name__
                    logger.debug(f"🔀 [Pipeline] 执行中间件 {middleware_name}，TraceID={trace_id}")
                    
                    try:
                        await self.middlewares[index].process(ctx, lambda: _next(index + 1))
                        logger.debug(f"✅ [Pipeline] 中间件 {middleware_name} 执行成功，TraceID={trace_id}")
                    except Exception as e:
                        # 只在异常第一次被观察到时打堆栈；外层重抛不再重复打。
                        if not getattr(e, _LOGGED_ATTR, False):
                            logger.error(f"❌ [Pipeline] 中间件 {middleware_name} 执行失败，TraceID={trace_id}，错误={e}", exc_info=True)
                            try:
                                setattr(e, _LOGGED_ATTR, True)
                            except Exception:
                                pass
                        else:
                            logger.debug(f"↩️ [Pipeline] 中间件 {middleware_name} 透传上游异常，TraceID={trace_id}")
                        ctx.error = e
                        ctx.is_terminated = True
                        raise e 
            await _next(0)
            
            if ctx.is_terminated:
                logger.debug(f"⚠️ [Pipeline] 流程终止，TraceID={trace_id}")
            else:
                logger.debug(f"✅ [Pipeline] 流程执行完成，TraceID={trace_id}")
                
        except Exception as e:
            if getattr(e, _LOGGED_ATTR, False):
                # 堆栈已经在首次观察到异常的中间件层打过，这里只留一条收口摘要
                logger.error(f"❌ [Pipeline] 整体流程执行失败，TraceID={trace_id}，错误={e}")
            else:
                logger.error(f"❌ [Pipeline] 整体流程执行失败，TraceID={trace_id}，错误={e}", exc_info=True)
            raise
        finally:
            trace_id_var.reset(token)
