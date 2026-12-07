import os
import logging
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from web_admin.core.templates import BASE_DIR

logger = logging.getLogger(__name__)

router = APIRouter(tags=["SPA"], include_in_schema=False)

# Path to built React files
FRONTEND_DIST = os.path.join(BASE_DIR, "frontend", "dist")
INDEX_HTML = os.path.join(FRONTEND_DIST, "index.html")

# 入口 HTML 绝不缓存：它引用的是哈希命名的 /assets/*，重建后哈希就变了。
# 浏览器一旦缓存了旧 index.html，就会去请求已经不存在的旧 chunk —— 页面白屏，
# 用户看到的就是「面板打不开」，硬刷新才恢复。
INDEX_HEADERS = {
    "Cache-Control": "no-store, must-revalidate",
    "Pragma": "no-cache",
}
# 哈希命名的静态资源可以长缓存（内容变了文件名就变）
ASSET_HEADERS = {"Cache-Control": "public, max-age=31536000, immutable"}

# 白屏兜底：前端挂了的时候 #root 是空的，用户只看到一片白，连报错都看不到。
# 这里在入口 HTML 里挂一小段守卫脚本（**不碰 #root**，React 挂载后自动移除），
# 一旦脚本报错/10 秒没渲染出内容，就用纯 HTML 把原因铺在页面上。
BOOT_GUARD = """
<script>
(function () {
  var shown = false, box = null;
  function esc(s) {
    return String(s).replace(/[<>&]/g, function (c) {
      return c === '<' ? '&lt;' : (c === '>' ? '&gt;' : '&amp;');
    }).slice(0, 1200);
  }
  function panel() {
    if (box) return box;
    box = document.createElement('div');
    box.id = 'boot-fallback';
    box.style.cssText = 'position:fixed;inset:0;z-index:2147483647;background:#fff;color:#111;' +
      'padding:36px;font:14px/1.7 system-ui,-apple-system,"Segoe UI",sans-serif;overflow:auto';
    document.body.appendChild(box);
    return box;
  }
  function show(title, detail) {
    var root = document.getElementById('root');
    if (root && root.childElementCount > 0) return;   // 已经正常渲染，不打扰
    if (shown) {
      var pre = panel().querySelector('pre');
      if (pre) pre.textContent = (pre.textContent + '\\n' + detail).slice(-2000);
      return;
    }
    shown = true;
    panel().innerHTML =
      '<h2 style="margin:0 0 12px;font-size:18px">面板没能加载完成</h2>' +
      '<pre style="white-space:pre-wrap;color:#b00020;font:12px/1.6 ui-monospace,Consolas,monospace">' +
      esc(title + '\\n' + detail) + '</pre>' +
      '<p style="margin-top:18px">① 先按 <b>Ctrl/⌘ + Shift + R</b> 强制刷新，清掉旧的前端缓存</p>' +
      '<p>② 仍然这样，把上面这段报错原样发给管理员，并说一句你打开的是哪个页面</p>';
  }
  window.addEventListener('error', function (e) {
    show('前端脚本执行出错', (e.message || 'unknown') + ' @ ' + (e.filename || '') + ':' + (e.lineno || 0));
  });
  window.addEventListener('unhandledrejection', function (e) {
    var r = e.reason || {};
    show('前端启动时出现未处理的异常', r.stack || r.message || String(r));
  });
  var ticks = 0;
  var timer = setInterval(function () {
    var root = document.getElementById('root');
    if (root && root.childElementCount > 0) {
      if (box && box.parentNode) box.parentNode.removeChild(box);
      box = null; shown = false; clearInterval(timer); return;
    }
    if (++ticks >= 20) {
      clearInterval(timer);
      show('页面 10 秒内没有渲染出任何内容',
           '常见原因：前端资源加载失败（旧缓存指向已重建的 chunk），或浏览器阻断了脚本。');
    }
  }, 500);
})();
</script>
"""

# 前端 bundle 里真实存在的路由（web_admin/frontend/dist 是构建产物，没有源码可改）。
# 为什么需要这张表：客户端 <Routes> 没有兜底路由，**未知路径会渲染成空白页**
# —— 实测 /monitor（主人以为「监控」是这个地址）进去 #root 为空、无请求、无报错，
# 就是一片白。服务端把未知路径 307 回首页，比让用户对着白屏强。
# 前端新增路由时记得同步这里，否则会被重定向（会打 WARNING 日志，便于发现）。
KNOWN_SPA_ROUTES = frozenset({
    "/", "/login", "/history", "/tasks", "/downloads", "/visualization",
    "/rules", "/users", "/security", "/settings", "/logs", "/archive",
    "/audit-logs",
})

_unknown_path_warned: dict = {}


def is_known_spa_path(path: str) -> bool:
    """已知路由本身、或其子路径（/rules/42 这类详情页交给前端）都算已知"""
    candidate = "/" + path.strip("/")
    if candidate == "/":
        return True
    for route in KNOWN_SPA_ROUTES:
        if route == "/":
            continue
        if candidate == route or candidate.startswith(route + "/"):
            return True
    return False


def _warn_unknown_path_once(path: str) -> None:
    """同一路径只告警一次，避免扫描器把日志刷满"""
    if path in _unknown_path_warned:
        return
    _unknown_path_warned[path] = True
    logger.warning("SPA 未知路径，已重定向到首页（前端无该路由，会白屏）: /%s", path)


_index_cache: dict = {"signature": None, "html": None}


def _read_index_html() -> str:
    """读取入口 HTML 并注入白屏守卫（按 mtime/size 缓存，不每次读盘）"""
    try:
        st = os.stat(INDEX_HTML)
    except OSError:
        return ""
    signature = (st.st_mtime_ns, st.st_size)
    if _index_cache["signature"] == signature:
        return _index_cache["html"]

    with open(INDEX_HTML, encoding="utf-8", errors="replace") as f:
        html = f.read()
    if "boot-fallback" not in html:
        if "</body>" in html:
            html = html.replace("</body>", BOOT_GUARD + "</body>", 1)
        else:
            html = html + BOOT_GUARD
    _index_cache["signature"] = signature
    _index_cache["html"] = html
    return html


def _index_response():
    html = _read_index_html()
    if not html:
        return HTMLResponse(content="Frontend not built", status_code=404)
    return HTMLResponse(content=html, headers=INDEX_HEADERS)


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

    # 前端没有兜底路由：未知路径会渲染成空白页（实测 /monitor → #root 空、无请求、
    # 无报错）。这里把未知路径送回首页，用户至少能看到一个能用的页面。
    if not is_known_spa_path(path):
        _warn_unknown_path_once(path)
        return RedirectResponse(url="/", status_code=307)

    if os.path.isfile(INDEX_HTML):
        return _index_response()

    return HTMLResponse("Frontend not built. Please run 'npm run build' in web_admin/frontend", status_code=404)
