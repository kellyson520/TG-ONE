import os
import logging
from pathlib import Path
from fastapi.templating import Jinja2Templates
# Import explicitly to avoid circular dependencies if possible, 
# but csrf usually depends on basic types.
# Note: Ensure web_admin.security.csrf does not import templates!
try:
    from web_admin.security.csrf import csrf_token_input
except ImportError:
    # Fallback if circular import prevention is needed
    def csrf_token_input(request): return ""

logger = logging.getLogger(__name__)

# Determine Base Directory (web_admin/)
# This file is in web_admin/core/templates.py -> parent -> parent
BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
STATIC_DIR = os.path.join(BASE_DIR, "static")

def static_with_hash(file_path: str) -> str:
    """返回带有哈希值的静态文件URL，用于缓存控制"""
    try:
        full_path = os.path.join(STATIC_DIR, file_path)
        if os.path.exists(full_path):
            mtime = int(os.path.getmtime(full_path))
            return f"/static/{file_path}?v={mtime}"
        else:
            return f"/static/{file_path}"
    except Exception as e:
        logger.error(f"静态文件哈希计算失败: {str(e)}")
        return f"/static/{file_path}"

# Initialize Templates
# web_admin 的前端是构建好的 SPA（frontend/dist/index.html），仓库里本来就没有 Jinja 模板目录，
# 之前每次启动都刷一条 WARNING 属于噪音。这里按候选目录探测，找不到就安静降级为 None。
_TEMPLATE_CANDIDATES = [TEMPLATES_DIR, os.path.join(BASE_DIR, "frontend", "dist")]
templates = None
for _cand in _TEMPLATE_CANDIDATES:
    if os.path.isdir(_cand) and any(f.endswith(".html") for f in os.listdir(_cand)):
        templates = Jinja2Templates(directory=_cand)
        templates.env.globals['static_with_hash'] = static_with_hash
        templates.env.globals['csrf_token_input'] = csrf_token_input
        logger.info(f"模板目录: {_cand}")
        break
if templates is None:
    # 纯 API + 静态 SPA 模式下这是正常状态，不是错误
    logger.info(f"未启用 Jinja 模板（纯 SPA 模式），候选目录均不含 .html: {_TEMPLATE_CANDIDATES}")
