from typing import Dict, Any, List
from telethon.tl.custom import Button
from .base_renderer import BaseRenderer, ViewResult
from ui.constants import UIStatus

class AdminRenderer(BaseRenderer):
    """系统管理与监控渲染器"""

    @staticmethod
    def _storage_fallback(data: Dict[str, Any]) -> str:
        """老数据里只有 total_size_mb，也把它拼成可读字符串，绝不回到 Unknown。"""
        resources = data.get('system_resources') or {}
        size_mb = resources.get('total_size_mb')
        if size_mb is None:
            return "读取失败: 数据层未提供存储字段"
        try:
            return f"{float(size_mb):.1f} MB"
        except (TypeError, ValueError):
            return f"读取失败: 非法值 {size_mb!r}"

    @staticmethod
    def _m(source: Dict[str, Any], key: str, *, unit: str = "", digits: int | None = None,
           source_name: str = "数据") -> str:
        """取一个指标值；缺了就说缺哪个字段，绝不用 0 / N/A / Unknown 冒充。

        为什么不用默认值：面板上显示 0.0% 的 CPU 和「真的 0%」看起来完全一样，
        这比光秃秃的 Unknown 更危险 —— 用户会以为是真数据。
        """
        value = (source or {}).get(key)
        if value is None:
            return f"未采集（{source_name}.{key} 缺失）"
        # 文本字段（比如 top_type['type'] = 'text'）直接返回；只有要单位/小数位时才当数字
        if digits is None and not unit:
            return str(value)
        try:
            num = float(value)
        except (TypeError, ValueError):
            return f"读取失败: {value!r}"
        if digits is None:
            return f"{num:g}{unit}"
        return f"{num:.{digits}f}{unit}"

    def render_system_hub(self, data: Dict[str, Any]) -> ViewResult:
        """渲染系统设置中心主页"""
        return (self.new_builder()
            .set_title("系统设置中心", icon=UIStatus.SETTINGS)
            .add_breadcrumb(["首页", "系统中心"])
            .add_section("基础能力管理", "管理项目的数据库备份、垃圾清理及底层存储优化。", icon="🛠️")
            .add_status_grid({
                "数据库状态": ("正常", UIStatus.SUCCESS),
                # 原来是 data.get('db_size', 'Unknown') —— 数据层从来没提供 db_size，
                # 于是面板长期显示「存储占用: Unknown」。现在读 storage_summary（真实遍历
                # data/ 与 db 文件得出的数字），量不出来时显示失败原因而不是 Unknown。
                "存储占用": data.get('storage_summary') or self._storage_fallback(data),
                "核心引擎": ("运行中", UIStatus.SUCCESS)
            })
            .add_button("数据库维护", action="new_menu:db_optimization_center", icon=UIStatus.SYNC)
            .add_button("性能监控", action="new_menu:db_performance_monitor", icon=UIStatus.SEARCH)
            .add_button("备份管理", action="new_menu:db_backup", icon=UIStatus.ADD)
            .add_button("垃圾清理", action="new_menu:cache_cleanup", icon=UIStatus.TRASH)
            .add_button("会话管理", action="new_menu:session_management", icon=UIStatus.DOT)
            .add_button("归档中心", action="new_menu:db_archive_center", icon=UIStatus.FILTER)
            .add_button("系统日志", action="new_menu:system_logs", icon=UIStatus.INFO)
            .add_button("返回主菜单", action="new_menu:main_menu", icon=UIStatus.BACK)
            .build())

    def render_db_performance_monitor(self, data: Dict[str, Any]) -> ViewResult:
        """渲染数据库性能监控视图"""
        dashboard = data.get('dashboard', {}) or {}
        metrics = dashboard.get('system_metrics', {}) or {}
        query_metrics = dashboard.get('query_metrics', {}) or {}

        live = dashboard.get('live_resources') or {}
        sample_count = metrics.get('sample_count')
        monitor_error = dashboard.get('monitor_error')

        def _metric(key: str, unit: str = "%") -> str:
            """量不出来就说明为什么，绝不给一个看起来像真数据的 0 或 Unknown。

            关键：**没有样本时 avg 恒为 0**，那是「没测」不是「测到 0」。
            没样本一律报未采集，附带样本数和监控状态，方便一眼看出是不是没跑起来。
            """
            bucket = metrics.get(key) or {}
            value = bucket.get('avg')
            if sample_count == 0 or (value is None):
                if monitor_error:
                    return f"未采集（监控异常: {monitor_error}）"
                if not sample_count:
                    return "未采集（监控尚无样本，60s 一次）"
                return f"未采集（{key} 无 avg）"
            try:
                return f"{float(value):.1f}{unit}"
            except (TypeError, ValueError):
                return f"读取失败: {value!r}"

        cpu = _metric('cpu_usage')
        mem = _metric('memory_usage')
        conn = _metric('connection_count', unit="")

        # 「实时资源占用」以前传的是空列表 → 面板渲染成「（暂无数据）」，纯黑箱。
        live_lines = []
        if live.get('cpu_percent') is not None:
            live_lines.append(f"进程 CPU: {self._m(live, 'cpu_percent', unit='%', digits=1, source_name='live_resources')}")
        if live.get('memory_percent') is not None:
            live_lines.append(f"进程内存: {self._m(live, 'memory_percent', unit='%', digits=1, source_name='live_resources')}")
        if live.get('uptime_hours') is not None:
            live_lines.append(f"运行时长: {self._m(live, 'uptime_hours', unit=' h', digits=1, source_name='live_resources')}")
        if sample_count:
            live_lines.append(f"监控采样: {sample_count} 个/1h（间隔 60s）")
        else:
            live_lines.append(
                "监控采样: 尚无样本"
                + (f"（{monitor_error}）" if monitor_error else "（db_monitor 启动后 60s 内出第一个点）")
            )
        db_size = (metrics.get('database_size') or {})
        if db_size.get('current'):
            live_lines.append(f"数据库体积: {float(db_size['current']) / 1024 / 1024:.1f} MB")
        if not live_lines:
            live_lines.append("未采集（dashboard 为空）")
        # 原来读的是 data['rw_ratio']，而控制器传的是 {'dashboard': ...} —— 顶层永远没有这个键，
        # 面板就一直是「读写配比: N/A」。现在从 query_metrics 里取真实计数。
        rw_ratio = query_metrics.get('rw_ratio')
        if not rw_ratio:
            reads, writes = query_metrics.get('reads'), query_metrics.get('writes')
            if reads is None or writes is None:
                rw_ratio = "未采集（query_metrics 缺 reads/writes）"
            elif not writes:
                rw_ratio = f"{reads} : 0（只读）"
            else:
                rw_ratio = f"{reads / writes:.2f} : 1"
        
        return (self.new_builder()
            .set_title("数据库性能监控", icon=UIStatus.SEARCH)
            .add_breadcrumb(["首页", "系统", "性能监控"])
            .add_section("实时资源占用", live_lines, icon="📊")
            .add_status_grid({
                "CPU 负载": cpu,
                "内存占用": mem,
                "连接数": conn
            })
            .add_section("查询效率分析", [
                f"慢查询 (24h): {len(query_metrics.get('slow_queries') or [])} 条",
                f"读写配比: {rw_ratio}",
                f"读取次数: {query_metrics.get('reads', '未采集')} · 写入次数: {query_metrics.get('writes', '未采集')}"
            ], icon="⚡")
            .add_button("刷新面板", action="new_menu:refresh_db_performance", icon=UIStatus.SYNC)
            .add_button("查询分析", action="new_menu:db_query_analysis", icon=UIStatus.STAR)
            .add_button("性能趋势", action="new_menu:db_performance_trends", icon=UIStatus.INFO)
            .add_button("告警管理", action="new_menu:db_alert_management", icon=UIStatus.ERROR)
            .add_button("返回系统中心", action="new_menu:system_hub", icon=UIStatus.BACK)
            .build())

    def render_db_optimization_center(self, data: Dict[str, Any]) -> ViewResult:
        """渲染数据库优化中心视图"""
        status = data.get('status', {})
        suite_status = status.get('suite_status', 'inactive')
        progress = data.get('progress', 100) # 模拟进度
        
        return (self.new_builder()
            .set_title("数据库优化中心", icon="🔧")
            .add_breadcrumb(["首页", "系统", "优化"])
            .add_progress_bar("分析完整度", progress)
            .add_section("服务巡检结果", [], icon="🎯")
            .add_status_grid({
                "自动优化": ("已开启", UIStatus.SUCCESS) if suite_status == 'active' else ("未开启", UIStatus.ERROR),
                "索引完整性": ("良好", UIStatus.SUCCESS)
            })
            .add_section("专家建议", data.get('recommendations', ['暂无显著优化建议，系统运行良好。']), icon="💡")
            .add_button("启动巡检", action="new_menu:run_db_optimization_check", icon=UIStatus.ADD)
            .add_button("重建索引", action="new_menu:db_reindex", icon=UIStatus.SYNC)
            .add_button("索引分析", action="new_menu:db_index_analysis", icon=UIStatus.SEARCH)
            .add_button("缓存管理", action="new_menu:db_cache_management", icon=UIStatus.TRASH)
            .add_button("归档中心", action="new_menu:db_archive_center", icon=UIStatus.FILTER)
            .add_button("优化配置", action="new_menu:db_optimization_config", icon=UIStatus.SETTINGS)
            .add_button("返回系统中心", action="new_menu:system_hub", icon=UIStatus.BACK)
            .build())

    def render_system_logs(self, logs: List[Any]) -> ViewResult:
        """渲染系统运行日志预览 (Phase 3.6)"""
        builder = self.new_builder()
        builder.set_title("系统运行日志", icon="📋")
        builder.add_breadcrumb(["首页", "运行日志"])
        
        if not logs:
            builder.add_section("状态", "✨ 暂无错误日志记录", icon=UIStatus.INFO)
        else:
            for log in logs:
                # 按级别自动映射图标 (Level Coloring)
                level = str(log.level).upper()
                icon = "⚪"
                if "ERROR" in level: icon = "🔴"
                elif "WARN" in level: icon = "🟡"
                elif "INFO" in level: icon = "🔵"
                
                builder.add_section(
                    f"{icon} {level} | {log.created_at.strftime('%H:%M:%S') if hasattr(log.created_at, 'strftime') else log.created_at}", 
                    [
                        f"模块: `{log.module or 'Core'}`",
                        f"消息: {log.message[:150]}"
                    ]
                )
                
        builder.add_button("刷新", "new_menu:admin_logs", icon="🔄")
        builder.add_button("返回管理面板", "new_menu:admin_panel", icon="🔙")
        return builder.build()

    def render_db_backup(self, data: Dict[str, Any]) -> ViewResult:
        """渲染备份管理视图"""
        return (self.new_builder()
            .set_title("数据库备份管理", icon=UIStatus.ADD)
            .add_breadcrumb(["首页", "系统", "备份"])
            .add_section("操作说明", "您可以手动触发现有数据库的备份，或者管理历史备份包。")
            .add_status_grid({
                "最后备份": data.get('last_backup', '从未'),
                "备份总数": data.get('backup_count', 0)
            })
            .add_button("立即执行备份", action="new_menu:do_backup", icon=UIStatus.SUCCESS)
            .add_button("浏览历史备份", action="new_menu:view_backups", icon="📂")
            .add_button("返回系统中心", action="new_menu:system_hub", icon=UIStatus.BACK)
            .build())

    def render_cache_cleanup(self, data: Dict[str, Any]) -> ViewResult:
        """渲染缓存清理视图"""
        return (self.new_builder()
            .set_title("缓存与空间清理", icon=UIStatus.TRASH)
            .add_breadcrumb(["首页", "系统", "清理"])
            .add_section("扫描详情", "此操作将扫描并删除临时文件、会话快照和过期日志。", icon="🧹")
            .add_status_grid({
                "临时导出文件": data.get('tmp_size', '0B'),
                "历史流日志": data.get('log_size', '0B'),
                "去重内存索引": data.get('dedup_cache_size', '0B')
            })
            .add_button("深度清理", action="new_menu:do_cleanup", icon="🔥")
            .add_button("清除去重缓存", action="new_menu:clear_dedup_cache", icon=UIStatus.FILTER)
            .add_button("返回系统中心", action="new_menu:system_hub", icon=UIStatus.BACK)
            .build())
    def render_analytics_hub(self, data: Dict[str, Any]) -> ViewResult:
        """渲染转发分析中心"""
        overview = data.get('overview', {})
        today_total = overview.get('today_total', 0)
        yesterday_total = overview.get('yesterday_total', 0)
        
        builder = self.new_builder()
        builder.set_title("转发分析面板", icon="📊")
        builder.add_breadcrumb(["首页", "分析中心"])
        
        trend = overview.get('trend') or {}
        trend_text = trend.get('text')
        if trend_text is None:
            trend_line = "未采集（overview.trend 缺失）"
        else:
            pct = trend.get('percentage')
            trend_line = f"{trend_text} ({pct if pct is not None else '百分比缺失'}%)"

        builder.add_section("今日转发流", [
            f"总计转发: {today_total} 条",
            f"环比昨日: {trend_line}",
            f"存储占用: {self._m(overview, 'data_size_mb', unit=' MB', digits=1, source_name='overview')}"
        ], icon="📈")
        
        top_type = data.get('top_type', {})
        if top_type:
            builder.add_section("内容偏好", [
                f"最热门类型: {self._m(top_type, 'type', source_name='top_type')} ({self._m(top_type, 'count', source_name='top_type')}次)",
                f"占比: {self._m(top_type, 'percentage', unit='%', digits=1, source_name='top_type')}"
            ], icon="🎯")
            
        builder.add_button("详细分时统计", action="new_menu:detailed_analytics", icon="📊")
        builder.add_button("核心性能指标", action="new_menu:performance_analysis", icon="📈")
        builder.add_button("系统风险扫描", action="new_menu:anomaly_detection", icon="🚨")
        builder.add_button("导出 CSV 报表", action="new_menu:export_csv_report", icon="📤")
        builder.add_button("返回主菜单中心", action="new_menu:main_menu", icon=UIStatus.BACK)
        
        return builder.build()

    def render_performance_analysis(self, data: Dict[str, Any]) -> ViewResult:
        """渲染系统性能深度分析"""
        sr = data.get("system_resources", {})
        pf = data.get("performance", {})
        qs = data.get("queue_status", {})
        
        builder = self.new_builder()
        builder.set_title("系统性能分析", icon="⚙️")
        builder.add_breadcrumb(["首页", "分析", "性能"])
        
        builder.add_status_grid({
            "CPU": self._m(sr, 'cpu_percent', unit='%', digits=1, source_name='system_resources'),
            "内存": self._m(sr, 'memory_percent', unit='%', digits=1, source_name='system_resources'),
            "状态": self._m(sr, 'status', source_name='system_resources')
        })
        
        builder.add_section("转发引擎效能", [
            f"转发成功率: {self._m(pf, 'success_rate', unit='%', digits=1, source_name='performance')}",
            f"平均响应时间: {self._m(pf, 'avg_response_time', unit='s', source_name='performance')}",
            f"当前 TPS: {self._m(pf, 'current_tps', source_name='performance')}"
        ], icon="⚡")
        
        builder.add_section("调度队列负荷", [
            f"活跃队列: {self._m(qs, 'active_queues', source_name='queue_status')}",
            f"平均任务延迟: {self._m(qs, 'avg_delay', unit='s', source_name='queue_status')}",
            f"错误率: {self._m(qs, 'error_rate', unit='%', source_name='queue_status')}"
        ], icon="📥")
        
        builder.add_button("刷新面板", "new_menu:performance_analysis", icon=UIStatus.SYNC)
        builder.add_button("返回分析中心", action="new_menu:analytics_hub", icon=UIStatus.BACK)
        
        return builder.build()
    def render_anomaly_detection(self, data: Dict[str, Any]) -> ViewResult:
        """渲染异常检测报告"""
        status = data.get("status", "unknown")
        message = data.get("message", "暂无数据")
        
        builder = self.new_builder()
        builder.set_title("异常检测报告", icon="🚨")
        builder.add_breadcrumb(["首页", "分析", "异常检测"])
        
        icon = "✅" if status == "healthy" else "⚠️" if status == "warning" else "🔴"
        builder.add_section("扫描结果", [f"{icon} 状态: {status.upper()}", message], icon="🔍")
        
        builder.add_section("建议操作", [
            "• 如果失败率高，请检查网络连接",
            "• 检查机器人是否在目标频道被禁言",
            "• 确认 API 限制(FloodWait)是否触发"
        ], icon="💡")
        
        builder.add_button("刷新诊断", action="new_menu:anomaly_detection", icon="🔄")
        builder.add_button("返回分析中心", action="new_menu:analytics_hub", icon=UIStatus.BACK)
        
        return builder.build()

    def render_failure_analysis(self, data: Dict[str, Any]) -> ViewResult:
        """渲染失败分析详情"""
        logs = data.get("logs", [])
        builder = self.new_builder()
        builder.set_title("失败深度分析", icon="🔍")
        builder.add_breadcrumb(["首页", "分析", "错误排查"])
        
        if not logs:
            builder.add_section("统计", "✨ 今日暂无转发失败记录，表现完美！", icon=UIStatus.SUCCESS)
        else:
            builder.add_section("最近失败原因", [
                f"• {log.get('error', '未知错误')[:100]}" for log in logs[:5]
            ], icon="❌")
            
        builder.add_button("刷新", "new_menu:failure_analysis", icon=UIStatus.SYNC)
        builder.add_button("返回分析中心", action="new_menu:analytics_hub", icon=UIStatus.BACK)
        
        return builder.build()

    def render_archive_hub(self, data: Dict[str, Any]) -> ViewResult:
        """渲染归档管理中心中心 (Phase 2.1)"""
        status = data.get('status', 'healthy')
        stats = data.get('stats', {})
        bloom_stats = data.get('bloom_stats', {})
        
        builder = self.new_builder()
        builder.set_title("数据库归档中心", icon="📦")
        builder.add_breadcrumb(["首页", "系统", "归档"])
        
        icon = "✅" if status == "healthy" else "⚠️"
        builder.add_section("归档系统状态", [
            f"{icon} 系统状态: {status.upper()}",
            f"冷库引擎: DuckDB (Parquet)",
            f"存储根目录: `{data.get('root_dir', '/data/archive')}`"
        ], icon="🛡️")
        
        builder.add_status_grid({
            "热库保留": f"{data.get('hot_days_log', 30)}d",
            "已归档记录": f"{data.get('total_archived', 0):,}条",
            "冷库体积": data.get('archive_size', '0B')
        })
        
        builder.add_section("Bloom 索引状态", [
            f"活跃索引: {bloom_stats.get('active_indices', 0)} 个",
            f"假阳性率: {bloom_stats.get('fp_rate', '0.1%')}",
            f"缓存命中: {bloom_stats.get('cache_hit', '0%')}"
        ], icon="🌸")
        
        builder.add_button("启动自动归档", action="new_menu:run_archive_once", icon="🚀")
        builder.add_button("强制全量归档", action="new_menu:run_archive_force", icon="🚨")
        builder.add_button("重建 Bloom 索引", action="new_menu:rebuild_bloom", icon="🔄")
        builder.add_button("物理回收碎片", action="new_menu:compact_archive", icon="🧹")
        builder.add_button("返回维护中心", action="new_menu:db_optimization_center", icon=UIStatus.BACK)
        
        return builder.build()
