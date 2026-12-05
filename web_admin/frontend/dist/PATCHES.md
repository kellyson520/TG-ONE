# 前端 dist 运行时补丁记录（无源码，必须随包保留）

这个目录只有构建产物（`assets/index-*.js`），**仓库里没有 React 源码**，所以下面几处
是直接在压缩后的 bundle 上做的外科手术。将来若有人重新构建前端，请把同样的语义在
源码里实现，否则这些问题会原样回来。

当前生效的 bundle：`assets/index-dsbYPbW2.js`（由 `index.html` 引用）。

## P1 系统日志页整页崩白（最高危）

- 现象：点「系统日志」→ React 抛
  `A <Select.Item /> must have a value prop that is not an empty string...`，
  而应用没有 error boundary，**整个 SPA 变白屏**，之后所有导航都失效。
- 原因：Radix 的 `SelectItem` 硬性禁止 `value=""`，页面里有一项用空串表示「全部」。
- 补丁：把 `if(n==="")throw new Error("A <Select.Item ...")` 改成
  `if(!1&&n==="")throw new Error(...)` —— 放行空值（空值本就被当作「全部」）。
- 语义等价实现（源码侧）：那个选项改用 `value="all"`，查询时把 `"all"` 映射回空过滤。

## P2 仪表盘「启用率」显示 NaN%

- 现象：`${t?.rules.enabled_rate.toFixed(1)||"0"}%` → 字段缺失时 `undefined.toFixed()` 得到 `"NaN"`。
- 补丁：`${(t?.rules.enabled_rate||0).toFixed(1)}%`。

## P3 刷新 / 深链就掉登录态

- 现象：登录后按 F5 或直接访问 `/rules` → 弹回 `/login`。
- 原因：`ProtectedRoute`（`function Ohe`）只看内存里的 `isAuthenticated`（默认 false），
  而 `checkAuth()` 是异步的，在它 resolve 之前就已经重定向了。
- 补丁：`ProtectedRoute` 改为先跑一次 `Qt.getState().checkAuth()`：
  成功 → 渲染子路由；失败 → 跳 `/login`；等待中 → 显示「正在恢复会话…」。
- 语义等价实现（源码侧）：登录态改由 `/api/auth/me`（cookie 会话）驱动，
  `ProtectedRoute` 用 `isLoading` 三态，不要用「初始 false 即未登录」。

## 后端配套（不在本目录，但同批修的）

- `/api/system/resources` 实际生效的实现只返回 `cpu`/`memory`，前端读的是
  `cpu_percent`/`memory_percent` → 顶栏 `Math.round(undefined)` = **NaN%**。
  已在 `maintain_router.get_system_resources` 里补齐两套键。
- 仪表盘「数据库大小」读 `system.db_size_mb`，后端从不提供 → 永远 0.0 MB。
  已在 `stats_router.get_system_stats` 里用 `services/storage_stats.py` 的真实快照补上。
- `users.last_login` 全仓没有写入点 → 用户管理永远显示「从未登录」。
  已在 `auth_router._create_login_response` 落库。
