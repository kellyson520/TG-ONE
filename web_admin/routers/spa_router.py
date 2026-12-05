import os
import logging
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from web_admin.core.templates import BASE_DIR

logger = logging.getLogger(__name__)

router = APIRouter(tags=["SPA"], include_in_schema=False)

# Path to built React files
FRONTEND_DIST = os.path.join(BASE_DIR, "frontend", "dist")
INDEX_HTML = os.path.join(FRONTEND_DIST, "index.html")

# 入口 HTML 绝不缓存：它引用的是哈希命名的 /assets/*，重建后哈希就变了。
# 浏览器一旦缓存了旧 index.html，就会去请求已经不存在的旧 chunk —— 页面白屏，
# 用户看到的就是「面板打不开」，硬刷新才恢复。
INDEX_HEADERS = {"Cache-Control": "no-store, must-revalidate", "Pragma": "no-cache"}
# 哈希命名的静态资源可以长缓存（内容变了文件名就变）
ASSET_HEADERS = {"Cache-Control": "public, max-age=31536000, immutable"}


def _index_response():
    return FileResponse(INDEX_HTML, media_type="text/html", headers=INDEX_HEADERS)


@router.get("/", response_class=HTMLResponse)
async def read_root():
    if os.path.exists(INDEX_HTML):
        return _index_response()
    return HTMLResponse(content="Frontend not built", status_code=404)


@router.get("/{path:path}")
async def serve_spa(request: Request, path: str):
    """
    Serve the SPA.
    1. If path is an existing file in dist, serve it.
    2. Otherwise, serve index.html for SPA routing.
    """
    # Skip API routes - though routers should catch them first
    if path.startswith("api/") or path.startswith("ws/"):
        return JSONResponse({"error": "Not Found"}, status_code=404)

    file_path = os.path.join(FRONTEND_DIST, path)

    if os.path.isfile(file_path):
        headers = ASSET_HEADERS if path.startswith("assets/") else {}
        return FileResponse(file_path, headers=headers)

    if os.path.isfile(INDEX_HTML):
        return _index_response()

    return HTMLResponse("Frontend not built. Please run 'npm run build' in web_admin/frontend", status_code=404)
