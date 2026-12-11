"""
i18n.py — Local Harness 界面双语字典（中文 / English）。

设计：
* 所有用户可见文案放这里，GUI 用 t(key) 查当前语言，避免散落的硬编码。
* 语言选择存到 .env 的 HARNESS_LANG（zh / en），与模型配置同一处管理；
  也认系统环境变量，便于不落盘地临时切换。
* 切换语言即时生效，无需重启（GUI 重建界面）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

SUPPORTED = ("zh", "en")
DEFAULT = "zh"

# 字典：key -> {zh, en}。保持两组键完全一致（启动时可校验）。
TEXT: dict[str, dict[str, str]] = {
    # ---- 窗口 / 侧栏 ----
    "splash.starting": {"zh": "正在启动本地工作区…", "en": "Starting local workspace…"},
    "app.title": {"zh": "Local Harness — 本地运行 · 私密工作区",
                  "en": "Local Harness — Local only · Private workspace"},
    "brand.sub": {"zh": "本地运行 · 私密工作区",
                  "en": "Local only · Private workspace"},
    "sessions": {"zh": "会 话", "en": "SESSIONS"},
    "search.placeholder": {"zh": "搜索会话…", "en": "Search sessions…"},
    "new": {"zh": "新建", "en": "New"},
    "delete": {"zh": "删除", "en": "Delete"},
    "clear": {"zh": "清空", "en": "Clear"},
    "rename": {"zh": "改名", "en": "Rename"},
    "models": {"zh": "模 型", "en": "MODELS"},
    "sidebar.footer": {"zh": "纯本地化运行·安全日志审计",
                       "en": "Fully local · Secure log auditing"},
    "session.default": {"zh": "会话", "en": "Session"},
    "session.count": {"zh": "{n} 个", "en": "{n} total"},
    "session.msg_count": {"zh": "{n} 条", "en": "{n} msgs"},
    "local": {"zh": "本地", "en": "Local"},
    "cloud": {"zh": "云端", "en": "Cloud"},
    "configured": {"zh": "已配置", "en": "Configured"},
    "not_configured": {"zh": "未配置", "en": "Not configured"},
    "local.only": {"zh": "●  仅本地运行", "en": "●  Local only"},
    "workspace": {"zh": "工作区", "en": "Workspace"},

    # ---- tabs ----
    "tab.chat": {"zh": "对 话", "en": "CHAT"},
    "tab.skills": {"zh": "技 能", "en": "SKILLS"},
    "tab.settings": {"zh": "设 置", "en": "SETTINGS"},
    "tab.logs": {"zh": "日 志", "en": "LOGS"},
    "tab.tasks": {"zh": "任 务", "en": "TASKS"},

    # ---- 后台任务 ----
    "task.refresh": {"zh": "刷新", "en": "Refresh"},
    "task.summary": {"zh": "共 {total} 个任务，{active} 个进行中",
                     "en": "{total} tasks, {active} active"},
    "task.st.pending": {"zh": "等待中", "en": "Pending"},
    "task.st.running": {"zh": "运行中", "en": "Running"},
    "task.st.ok": {"zh": "完成", "en": "Done"},
    "task.st.fail": {"zh": "失败", "en": "Failed"},
    "task.st.cancel": {"zh": "已取消", "en": "Cancelled"},
    "task.st.interrupt": {"zh": "已中断", "en": "Interrupted"},
    "task.cancel_btn": {"zh": "取消", "en": "Cancel"},
    "task.delete": {"zh": "删除", "en": "Delete"},
    "task.queued": {"zh": "已收到，将在下一个节点生效",
                    "en": "Received, will apply at the next step"},

    # ---- MCP（BETA，默认关）----
    "perm.allow_mcp": {"zh": "允许 agent 调用 MCP 工具（只注册你勾选的工具，每次调用都需你确认）",
                       "en": "Allow the agent to call MCP tools (only tools you tick are registered; every call needs your confirmation)"},
    "mcp.manage": {"zh": "管理 MCP 工具…", "en": "Manage MCP tools…"},
    "mcp.title": {"zh": "MCP 工具管理（BETA）", "en": "MCP tools (BETA)"},
    "mcp.warn": {"zh": "⚠ MCP server 是以你的账户权限运行的外部进程：工作区限制、禁区目录、"
                       "skills 只读对它都不适用。只有你勾选的工具才会注册给 agent，"
                       "每次调用仍需你确认；返回结果一律当作不可信数据。",
                 "en": "⚠ An MCP server is an external process running with your account privileges: "
                       "workspace limits, forbidden paths and read-only skills do NOT apply to it. "
                       "Only tools you tick are registered, every call still needs your confirmation, "
                       "and results are always treated as untrusted data."},
    "mcp.path_hint": {"zh": "server 定义在 {p}（agent 写不到这里）。",
                      "en": "Servers are defined in {p} (the agent cannot write there)."},
    "mcp.none": {"zh": "mcp.json 里还没有 server。先按 README 的格式加一个，再点「刷新」。",
                 "en": "No servers in mcp.json yet. Add one (see README format), then press Refresh."},
    "mcp.off": {"zh": "MCP 总开关当前关闭：这里可以先勾工具，保存总开关后才会真正启动 server。",
                "en": "The MCP master switch is off: you can pre-tick tools here; servers only start once the switch is saved."},
    "mcp.section": {"zh": "MCP server 进程", "en": "MCP server processes"},
    "mcp.summary": {"zh": "MCP server：{total} 个，{active} 个运行中",
                    "en": "MCP servers: {total}, {active} running"},
    "mcp.enabled": {"zh": "启用", "en": "Enabled"},
    "mcp.start": {"zh": "启动", "en": "Start"},
    "mcp.stop": {"zh": "终止", "en": "Kill"},
    "mcp.restart": {"zh": "重启", "en": "Restart"},
    "mcp.refresh": {"zh": "刷新工具", "en": "Refresh tools"},
    "mcp.log": {"zh": "日志", "en": "Log"},
    "mcp.tools": {"zh": "工具（勾选才会注册给 agent；新发现的工具默认不勾）",
                  "en": "Tools (only ticked ones are registered; newly discovered tools default to unticked)"},
    "mcp.notools": {"zh": "（还没拿到工具清单：先启动 server 再点「刷新工具」）",
                    "en": "(no tool list yet: start the server, then press Refresh tools)"},
    "mcp.st.ready": {"zh": "运行中", "en": "Running"},
    "mcp.st.starting": {"zh": "启动中", "en": "Starting"},
    "mcp.st.stopped": {"zh": "已停止", "en": "Stopped"},
    "mcp.st.killed": {"zh": "已终止", "en": "Killed"},
    "mcp.st.error": {"zh": "出错", "en": "Error"},
    "mcp.st.exited": {"zh": "已退出", "en": "Exited"},
    "mcp.info": {"zh": "pid={pid}  已运行 {uptime}s  调用 {calls} 次  工具 {tools} 个",
                 "en": "pid={pid}  up {uptime}s  calls {calls}  tools {tools}"},
    "mcp.count": {"zh": "已选 {n} 个工具", "en": "{n} tools ticked"},

    # ---- 长期记忆 ----
    "memory.open": {"zh": "长期记忆", "en": "Memory"},
    "memory.title": {"zh": "长期记忆（跨会话）", "en": "Long-term memory"},
    "memory.hint": {"zh": "这里的内容会在每次对话时提供给 agent。你可直接编辑或删除。",
                    "en": "This is given to the agent every conversation. Edit or delete freely."},
    "memory.saved": {"zh": "长期记忆已保存", "en": "Memory saved"},
    "memory.fail": {"zh": "保存失败", "en": "Save failed"},

    # ---- 缓存清理 ----
    "cache.clear": {"zh": "清理缓存", "en": "Clear cache"},
    "cache.title": {"zh": "清理缓存", "en": "Clear cache"},
    "cache.ask": {"zh": "清理文档缓存、旧缩略图临时文件和内存图片缓存？\n会话、审计、长期记忆、任务记录不会受影响，缓存会在需要时自动重建。",
                  "en": "Clear document cache, old thumbnail temp files and in-memory images?\nSessions, audit, memory and task records are untouched; caches rebuild on demand."},
    "cache.done": {"zh": "已清理：{disk}；内存图片 {mem} 项",
                   "en": "Cleared: {disk}; {mem} in-memory images"},
    "cache.fail": {"zh": "清理失败：{err}", "en": "Cleanup failed: {err}"},

    # ---- 通用按钮 / 确认 ----
    "cancel": {"zh": "取消", "en": "Cancel"},
    "confirm": {"zh": "确认", "en": "Confirm"},
    "confirm.exec": {"zh": "⚠ 允许 agent 执行 {label}？  {preview}",
                     "en": "⚠ Allow the agent to run {label}?  {preview}"},
    "confirm.kind.bash": {"zh": "Bash", "en": "Bash"},
    "confirm.kind.python": {"zh": "Python", "en": "Python"},
    "confirm.kind.memory": {"zh": "长期记忆", "en": "memory save"},
    "confirm.kind.mcp": {"zh": "MCP 工具", "en": "an MCP tool"},
    "you": {"zh": "你", "en": "You"},
    "agent": {"zh": "agent", "en": "agent"},
    "theme.dark": {"zh": "深色", "en": "Dark"},
    "theme.light": {"zh": "浅色", "en": "Light"},
    "busy": {"zh": "agent 正在回复，请等结束后再操作。",
             "en": "The agent is replying; please wait until it finishes."},

    # ---- 欢迎页 ----
    "welcome.sub": {"zh": "本地运行 · 私密工作区",
                    "en": "Local only · Private workspace"},
    "welcome.lines": {"zh": [
                          "在下面输入任务，agent 会在工作区内读写文件",
                          "需要外部知识时走受限 ask_cloud（query < 20 字符）",
                          "所有工具调用与云请求都会落盘审计，数据只在本机"],
                      "en": [
                          "Type a task below; the agent reads/writes files in the workspace",
                          "External knowledge goes through restricted ask_cloud (query < 20 chars)",
                          "All tool calls and cloud requests are audited on disk; data stays local"]},

    # ---- 对话 tab ----
    "upload": {"zh": "＋ 上传文件", "en": "+ Upload files"},
    "save.as": {"zh": "产物另存为", "en": "Save artifact as"},
    "media.hint": {"zh": "（图片直接看；大视频自动抽帧；纯文本模型按路径处理）",
                   "en": "(Images shown directly; large videos auto-sampled; text-only models use paths)"},
    "send": {"zh": "发 送", "en": "SEND"},
    "entry.placeholder": {"zh": "输入任务到 Local Harness…",
                          "en": "Type a task for Local Harness…"},
    "video.chip": {"zh": "▶ 视频 {name}（点击播放）",
                   "en": "▶ Video {name} (click to play)"},
    "tool.calls": {"zh": "调用工具: {summary}", "en": "Tool calls: {summary}"},
    "nav.title": {"zh": "历史导航", "en": "History"},

    # ---- 技能 tab ----
    "skills.title": {"zh": "技能管理", "en": "Skills"},
    "skill.import": {"zh": "导入技能…", "en": "Import skill…"},
    "skill.trust": {"zh": "切换可信", "en": "Toggle trust"},
    "skill.open_dir": {"zh": "打开目录", "en": "Open folder"},
    "col.name": {"zh": "名称", "en": "Name"},
    "col.author": {"zh": "作者", "en": "Author"},
    "col.desc": {"zh": "描述", "en": "Description"},
    "col.trust": {"zh": "信任", "en": "Trust"},
    "col.dir": {"zh": "目录", "en": "Directory"},
    "trusted": {"zh": "可信", "en": "Trusted"},
    "untrusted": {"zh": "不可信", "en": "Untrusted"},
    "skill.preview": {"zh": "SKILL.md 预览", "en": "SKILL.md preview"},
    "skill.read_fail": {"zh": "（读取失败）", "en": "(read failed)"},

    # ---- 设置 tab ----
    "settings.title": {"zh": "模型设置", "en": "Model settings"},
    "section.local": {"zh": "本地模型", "en": "Local model"},
    "section.cloud": {"zh": "云模型（仅用于搜索功能）",
                      "en": "Cloud model (search only)"},
    "show.key": {"zh": "显示 API key", "en": "Show API keys"},
    "save.apply": {"zh": "保存并应用", "en": "Save & Apply"},
    "section.advanced": {"zh": "高级权限（谨慎开启）", "en": "Advanced permissions (use with care)"},
    "perm.full_access": {"zh": "允许 agent 读写用户账户范围内的任意文件",
                         "en": "Allow agent to read/write any file in the user account scope"},
    "perm.allow_exec": {"zh": "允许 agent 执行代码和 Bash（每条命令都需你确认）",
                        "en": "Allow agent to run code and Bash (every command needs your confirmation)"},
    "perm.allow_skill_write": {"zh": "允许 agent 新建技能（只能新建、不可覆盖、不可改可信标记）",
                               "en": "Allow agent to create new skills (new only, no overwrite, cannot change trust)"},
    "perm.allow_web_fetch": {"zh": "允许 agent 抓取网页（仅公网 http(s)，禁内网，每条需你确认）",
                             "en": "Allow agent to fetch web pages (public http(s) only, no intranet, each call needs confirmation)"},
    "perm.keywords": {"zh": "拦截关键词", "en": "Blocked keywords"},
    "perm.keywords_hint": {"zh": "逗号分隔，大小写不敏感。命令含任一关键词时在执行前直接拒绝、不弹确认。留空则恢复默认 .env,sk-。",
                           "en": "Comma-separated, case-insensitive. Commands containing any keyword are rejected before execution, without a confirmation prompt. Leave empty to restore the default .env,sk-."},
    "perm.warning": {"zh": "⚠ 禁区始终对 agent 关闭：审计日志 / 会话历史 / .env 配置文件。关闭开关后恢复默认限制。",
                     "en": "⚠ Always off-limits to the agent: audit logs / session history / .env config. Turning switches off restores default limits."},
    "field.timeout": {"zh": "Timeout（秒）", "en": "Timeout (s)"},
    "field.max_tokens": {"zh": "Max tokens", "en": "Max tokens"},
    "field.temperature": {"zh": "Temperature", "en": "Temperature"},
    "field.base_url": {"zh": "Base URL", "en": "Base URL"},
    "field.model": {"zh": "Model", "en": "Model"},
    "field.api_key": {"zh": "API key", "en": "API key"},

    # ---- 日志 tab ----
    "logs.title": {"zh": "日 志", "en": "LOGS"},
    "refresh": {"zh": "刷新", "en": "Refresh"},
    "export": {"zh": "导出", "en": "Export"},
    "filter": {"zh": "筛选", "en": "Filter"},
    "all": {"zh": "全部", "en": "All"},
    "cat.session": {"zh": "会话", "en": "Session"},
    "cat.message": {"zh": "消息", "en": "Message"},
    "cat.tool": {"zh": "工具", "en": "Tool"},
    "cat.cloud": {"zh": "云请求", "en": "Cloud"},
    "cat.config": {"zh": "配置", "en": "Config"},
    "cat.skill": {"zh": "技能", "en": "Skill"},
    "cat.file": {"zh": "文件", "en": "File"},
    "cat.warn": {"zh": "警告", "en": "Warning"},
    "chain.ok": {"zh": "● 链校验通过 · {n} 条",
                 "en": "● Chain verified · {n} events"},
    "chain.fail": {"zh": "● 链校验异常 · 请检查日志",
                   "en": "● Chain check failed · inspect logs"},
    "event": {"zh": "事件", "en": "Event"},
    "no.detail": {"zh": "（无详情）", "en": "(no details)"},
    "no.events": {"zh": "（该分类暂无事件，试试「全部」或产生一些操作）",
                  "en": "(No events in this category. Try 'All' or perform an action.)"},
    "log.export": {"zh": "导出日志", "en": "Export logs"},
    "filetype.text": {"zh": "文本", "en": "Text"},

    # ---- 日志渲染 ----
    "ev.session.create": {"zh": "新建会话", "en": "Session created"},
    "ev.session.switch": {"zh": "切换会话", "en": "Session switched"},
    "ev.session.delete": {"zh": "删除会话", "en": "Session deleted"},
    "ev.session.clear": {"zh": "清空会话", "en": "Session cleared"},
    "ev.session.rename": {"zh": "重命名会话", "en": "Session renamed"},
    "ev.session.title_error": {"zh": "标题生成失败", "en": "Title generation failed"},
    "ev.message.user": {"zh": "用户消息", "en": "User message"},
    "ev.message.assistant": {"zh": "助手回复", "en": "Assistant reply"},
    "ev.tool.call": {"zh": "调用工具", "en": "Tool call"},
    "ev.tool.result": {"zh": "工具结果", "en": "Tool result"},
    "ev.tool.error": {"zh": "工具错误", "en": "Tool error"},
    "ev.chat.error": {"zh": "对话错误", "en": "Chat error"},
    "ev.warning": {"zh": "警告", "en": "Warning"},
    "ev.file.upload": {"zh": "上传文件", "en": "File uploaded"},
    "ev.file.save_as": {"zh": "另存产物", "en": "Artifact saved"},
    "ev.cloud": {"zh": "云请求 {name}", "en": "Cloud {name}"},
    "ev.config": {"zh": "配置更新 {name}", "en": "Config update {name}"},
    "ev.skill": {"zh": "技能 {name}", "en": "Skill {name}"},
    "digest": {"zh": "摘要 {n} 字符", "en": "digest {n} chars"},
    "k.tool": {"zh": "工具", "en": "tool"},
    "k.args": {"zh": "参数", "en": "args"},
    "k.ms": {"zh": "耗时", "en": "ms"},
    "k.ok": {"zh": "结果", "en": "ok"},
    "k.error": {"zh": "错误", "en": "error"},
    "k.query": {"zh": "查询", "en": "query"},
    "k.title": {"zh": "标题", "en": "title"},
    "k.name": {"zh": "名称", "en": "name"},
    "k.base_url": {"zh": "地址", "en": "url"},
    "k.model": {"zh": "模型", "en": "model"},
    "k.count": {"zh": "数量", "en": "count"},
    "k.trusted": {"zh": "可信", "en": "trusted"},
    "k.changed": {"zh": "变更", "en": "changed"},
    "k.len": {"zh": "长度", "en": "len"},
    "k.level": {"zh": "级别", "en": "level"},
    "k.message": {"zh": "消息", "en": "message"},
    "k.path": {"zh": "路径", "en": "path"},
    "k.bytes": {"zh": "大小", "en": "bytes"},
    "k.dest": {"zh": "目标", "en": "dest"},
    "k.restored": {"zh": "恢复", "en": "restored"},
    "k.source": {"zh": "来源", "en": "source"},

    # ---- toast / 提示 ----
    "toast.uploaded": {"zh": "已上传 {n} 个文件到当前会话的 uploads/",
                       "en": "Uploaded {n} file(s) to this session's uploads/"},
    "toast.no_files": {"zh": "没有可上传的文件", "en": "No files to upload"},
    "toast.upload_fail": {"zh": "上传失败：{e}", "en": "Upload failed: {e}"},
    "toast.saved": {"zh": "已另存", "en": "Saved"},
    "toast.save_fail": {"zh": "另存失败：{e}", "en": "Save failed: {e}"},
    "toast.no_artifacts": {"zh": "workspace/ 里还没有产物文件",
                           "en": "No artifact files in workspace/ yet"},
    "toast.only_workspace": {"zh": "只能另存工作区内的文件",
                             "en": "Only files inside the workspace can be saved"},
    "toast.only_artifacts": {"zh": "只能另存 workspace/ 里的产物",
                             "en": "Only artifacts in workspace/ can be saved"},
    "toast.saved_to": {"zh": "已另存到 {p}", "en": "Saved to {p}"},
    "toast.exported": {"zh": "已导出 {n} 条日志", "en": "Exported {n} log entries"},
    "toast.export_fail": {"zh": "导出失败：{e}", "en": "Export failed: {e}"},
    "toast.switched": {"zh": "已切换会话", "en": "Session switched"},
    "toast.renamed": {"zh": "会话已改名为「{t}」", "en": "Session renamed to '{t}'"},
    "toast.created": {"zh": "已新建会话", "en": "Session created"},
    "toast.deleted": {"zh": "会话已删除并归档", "en": "Session deleted and archived"},
    "toast.cleared": {"zh": "当前会话已清空", "en": "Current session cleared"},
    "toast.skill_select": {"zh": "先在列表里选一个技能。", "en": "Select a skill from the list first."},
    "toast.skill_imported": {"zh": "已导入 {n}（默认不可信）",
                             "en": "Imported {n} (untrusted by default)"},
    "toast.skill_import_fail": {"zh": "导入失败：{e}", "en": "Import failed: {e}"},
    "toast.skill_trust": {"zh": "{n} 已设为{t}", "en": "{n} set to {t}"},
    "toast.skill_deleted": {"zh": "技能 {n} 已删除并归档", "en": "Skill {n} deleted and archived"},
    "toast.skill_delete_fail": {"zh": "删除失败：{e}", "en": "Delete failed: {e}"},
    "toast.config_ok": {"zh": "配置已写入 {p}（key 未记录），立即生效",
                        "en": "Config saved to {p} (key not logged); effective immediately"},
    "toast.config_fail": {"zh": "保存失败：{e}", "en": "Save failed: {e}"},
    "toast.config_empty": {"zh": "本地模型的 Base URL 和 Model 不能为空。",
                           "en": "Local model Base URL and Model cannot be empty."},
    "toast.lang": {"zh": "界面语言已切换为 English", "en": "Interface language set to 中文"},
    "toast.files_insert": {"zh": "请处理这些文件：", "en": "Please handle these files:"},
    "toast.uploaded_inline": {"zh": "已上传 {n} 个文件：\n", "en": "Uploaded {n} file(s):\n"},

    # ---- 对话框标题 / 确认 ----
    "dlg.upload": {"zh": "选择要上传的文件（可多选）", "en": "Choose files to upload (multiple allowed)"},
    "dlg.save_media": {"zh": "另存为", "en": "Save as"},
    "dlg.save_artifact_src": {"zh": "选择要另存的产物", "en": "Choose an artifact to save"},
    "dlg.save_artifact_dst": {"zh": "另存到本机", "en": "Save to this computer"},
    "dlg.skill_dir": {"zh": "选择 skill 目录（需含 SKILL.md）",
                      "en": "Choose a skill folder (must contain SKILL.md)"},
    "dlg.skill_file": {"zh": "或选择 SKILL.md 文件", "en": "Or choose a SKILL.md file"},
    "confirm.delete_session": {"zh": "删除会话「{t}」？历史会归档。",
                               "en": "Delete session '{t}'? History will be archived."},
    "confirm.clear": {"zh": "清空当前会话消息？旧消息会归档。",
                      "en": "Clear messages in this session? Old messages will be archived."},
    "confirm.trust": {"zh": "把 {n} 设为{t}？", "en": "Set {n} to {t}?"},
    "confirm.skill_delete": {"zh": "删除技能 {n}？会归档。",
                             "en": "Delete skill {n}? It will be archived."},

    # ---- 语言切换 ----
    "language": {"zh": "语言", "en": "Language"},
    "lang.zh": {"zh": "中文", "en": "Chinese"},
    "lang.en": {"zh": "English", "en": "English"},
}

# 保证两语言键齐全
for _k, _v in TEXT.items():
    assert set(_v) == {"zh", "en"}, f"i18n entry {_k} missing a language"


_current = os.environ.get("HARNESS_LANG", DEFAULT).strip().lower()
if _current not in SUPPORTED:
    _current = DEFAULT


def current() -> str:
    return _current


def set_lang(lang: str, env_path: str | Path | None = None, persist: bool = True) -> str:
    """切换当前语言，并可选写回 .env 的 HARNESS_LANG。"""
    global _current
    lang = (lang or "").strip().lower()
    if lang not in SUPPORTED:
        lang = DEFAULT
    _current = lang
    if persist and env_path:
        try:
            _write_env(Path(env_path), lang)
        except Exception:
            pass
    return _current


def load_from_env(env_path: str | Path | None = None) -> str:
    """从 .env 读取 HARNESS_LANG（优先于上次的运行态）。"""
    global _current
    val = os.environ.get("HARNESS_LANG", "")
    if not val and env_path:
        try:
            for line in Path(env_path).read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("HARNESS_LANG="):
                    val = line.split("=", 1)[1].strip().strip('"\'')
                    break
        except Exception:
            pass
    if val.strip().lower() in SUPPORTED:
        _current = val.strip().lower()
    return _current


def _write_env(path: Path, lang: str) -> None:
    path = Path(path)
    lines: list[str] = []
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
    found = False
    out = []
    for line in lines:
        if line.strip().startswith("HARNESS_LANG="):
            out.append(f"HARNESS_LANG={lang}")
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f"HARNESS_LANG={lang}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except Exception:
        pass


def t(key: str, **kwargs: Any) -> str:
    """查当前语言的文案；kwargs 用于 {name} 占位符替换。"""
    entry = TEXT.get(key)
    if entry is None:
        return key
    text = entry.get(_current) or entry["zh"]
    if isinstance(text, list):
        return text
    if kwargs:
        try:
            return text.format(**kwargs)
        except Exception:
            return text
    return text
