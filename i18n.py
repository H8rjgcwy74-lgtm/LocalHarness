"""
i18n.py — Local Harness 界面双语字典（中文 / English）。

设计：
* 所有用户可见文案放这里，GUI 用 t(key) 查当前语言，避免散落的硬编码。
* 语言选择存到 .env 的 HARNESS_LANG（zh / en），与模型配置同一处管理；
  也认系统环境变量，便于不落盘地临时切换。
* 切换语言即时生效，无需重启（GUI 重建界面）。
"""

from __future__ import annotations
import error_log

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
    "app.close_background": {"zh": "关闭窗口时留在后台继续运行（后台任务不中断）",
                             "en": "Keep running in the background when the window closes (tasks continue)"},
    "app.quit_confirm_title": {"zh": "退出 Local Harness", "en": "Quit Local Harness"},
    "app.quit_confirm_body": {"zh": "还有后台任务或回复正在进行（{n} 个任务）。退出会取消它们，确定退出吗？",
                              "en": "Background tasks or a reply are still running ({n} task(s)). Quitting will cancel them. Quit anyway?"},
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
    "session.none": {"zh": "未选择会话", "en": "No session selected"},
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
    "task.auto_wake": {"zh": "后台任务完成，正在汇总…", "en": "Background task finished — summarizing…"},
    "task.queued": {"zh": "已收到，将在下一个节点生效",
                    "en": "Received, will apply at the next step"},

    # ---- MCP（BETA，默认关）----
    "perm.auto_readonly": {"zh": "自动放行只读命令（ls / cat / grep 等，仅 workspace）",
                           "en": "Auto-approve read-only commands (ls / cat / grep, workspace only)"},
    "perm.auto_readonly_hint": {"zh": "仅 POSIX；拒绝管道、重定向、通配符、~ 和 workspace 外路径；其余命令仍需确认。",
                                "en": "POSIX only; pipes, redirects, globs, ~ and paths outside the workspace are refused; everything else still asks."},
    "perm.allow_mcp": {"zh": "允许 agent 调用 MCP 工具（BETA）（只注册你勾选的工具，每次调用都需你确认）",
                       "en": "Allow the agent to call MCP tools (BETA) (only tools you tick are registered; every call needs your confirmation)"},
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

    # ---- 长期记忆（v2：多文件 + 索引 + pending）----
    "memory.open": {"zh": "长期记忆", "en": "Memory"},
    "memory.title": {"zh": "长期记忆（跨会话）", "en": "Long-term memory"},
    "memory.hint": {"zh": "这里的内容会在每次对话时提供给 agent。你可直接编辑或删除。",
                    "en": "This is given to the agent every conversation. Edit or delete freely."},
    "memory.saved": {"zh": "长期记忆已保存", "en": "Memory saved"},
    "memory.fail": {"zh": "保存失败", "en": "Save failed"},
    "memory.status": {"zh": "main 每次对话全文注入：{n} 条 ≈ {tok} tokens；其它 {f} 个文件按需加载",
                      "en": "main is injected in full every turn: {n} entries ≈ {tok} tokens; {f} other file(s) load on demand"},
    "memory.pending_count": {"zh": "待批准 {n} 条", "en": "{n} awaiting approval"},
    "memory.badge_pending": {"zh": "{n} 待批准", "en": "{n} pending"},
    "memory.badge_full": {"zh": "main 已满", "en": "main full"},
    "memory.badge_dormant": {"zh": "{n} 个沉睡", "en": "{n} dormant"},
    "memory.badge_free": {"zh": "{n} 行未规范化", "en": "{n} unnormalized"},
    "memory.files": {"zh": "记忆文件", "en": "Memory files"},
    "memory.source": {"zh": "来源", "en": "Source"},
    "memory.search_hint": {"zh": "搜索条目…", "en": "Search entries…"},
    "memory.pending": {"zh": "待批准", "en": "Pending"},
    "memory.pending_empty": {"zh": "没有待批准的记忆变更。", "en": "No memory changes awaiting approval."},
    "memory.approve": {"zh": "批准", "en": "Approve"},
    "memory.reject": {"zh": "拒绝", "en": "Reject"},
    "memory.approve_all": {"zh": "全部批准", "en": "Approve all"},
    "memory.reject_all": {"zh": "全部拒绝", "en": "Reject all"},
    "memory.pending_done": {"zh": "已处理 {n} 条待批准记忆", "en": "Processed {n} pending memory change(s)"},
    "memory.pending_fail": {"zh": "有 {n} 条没能应用（目标文件已满或条目不存在），仍留在队列里",
                            "en": "{n} could not be applied (target full or entry missing); they stay queued"},
    "memory.edit": {"zh": "编辑", "en": "Edit"},
    "memory.delete": {"zh": "删除", "en": "Delete"},
    "memory.delete_ask": {"zh": "删除这条记忆？条目会归档到回收站，可以恢复。",
                          "en": "Delete this memory? The entry is archived to the trash and can be restored."},
    "memory.deleted": {"zh": "已删除并归档", "en": "Deleted and archived"},
    "memory.no_entry": {"zh": "找不到这条记忆", "en": "No such memory entry"},
    "memory.edit_title": {"zh": "编辑记忆 {id}", "en": "Edit memory {id}"},
    "memory.edit_hint": {"zh": "所属文件：{file}（内容会压成单行）",
                         "en": "File: {file} (content is flattened to one line)"},
    "memory.kind": {"zh": "类型", "en": "Kind"},
    "memory.free_line": {"zh": "自由行（不符合条目格式，仍会注入；可点「规范化」）",
                         "en": "Free line (not in entry format; still injected — press Normalize)"},
    "memory.normalize": {"zh": "规范化", "en": "Normalize"},
    "memory.normalized": {"zh": "已补全 {n} 个缺失 id；仍有 {f} 行自由行（未丢弃）",
                          "en": "Filled {n} missing id(s); {f} free line(s) kept as-is"},
    "memory.new_file": {"zh": "新建文件", "en": "New file"},
    "memory.new_file_hint": {"zh": "文件名：project-xxx 或 topic-xxx（可用中文，不含空格和斜杠）",
                             "en": "File name: project-xxx or topic-xxx (Chinese allowed; no spaces or slashes)"},
    "memory.new_file_desc": {"zh": "一句话描述（用于索引，可留空）",
                             "en": "One-line description (shown in the index; optional)"},
    "memory.file_created": {"zh": "已新建记忆文件 {name}", "en": "Created memory file {name}"},
    "memory.edit_md": {"zh": "直接编辑 Markdown", "en": "Edit Markdown"},
    "memory.md_title": {"zh": "编辑 {name}.md（原文）", "en": "Edit {name}.md (raw)"},
    "memory.md_warn": {"zh": "保存时原样落盘：不符合条目格式的行不会被丢弃，只会列出来提醒你。",
                       "en": "Saved verbatim: lines that are not in entry format are never dropped, only listed."},
    "memory.issues": {"zh": "有 {n} 行不符合条目格式（已原样保留）：",
                      "en": "{n} line(s) are not in entry format (kept as-is):"},
    "memory.trash": {"zh": "回收站", "en": "Trash"},
    "memory.trash_hint": {"zh": "被删除的记忆条目和归档的沉睡文件都在这里，agent 读不到；可以恢复。",
                          "en": "Deleted entries and archived dormant files live here (the agent cannot read them) and can be restored."},
    "memory.trash_empty": {"zh": "回收站是空的。", "en": "Trash is empty."},
    "memory.trash_file": {"zh": "整文件", "en": "whole file"},
    "memory.entries": {"zh": "条", "en": "entries"},
    "memory.restore": {"zh": "恢复", "en": "Restore"},
    "memory.restored": {"zh": "已恢复条目 {id}", "en": "Restored entry {id}"},
    "memory.file_restored": {"zh": "已恢复记忆文件 {name}", "en": "Restored memory file {name}"},
    "memory.archive": {"zh": "归档 {n} 个沉睡文件", "en": "Archive {n} dormant file(s)"},
    "memory.archive_none": {"zh": "没有沉睡文件。", "en": "No dormant files."},
    "memory.archive_ask": {"zh": "把下面这些沉睡文件整文件归档到回收站？（原文保留，随时可恢复）\n\n{names}",
                           "en": "Archive these dormant files to the trash? (kept verbatim, restorable any time)\n\n{names}"},
    "memory.archive_pending": {"zh": "注意：还有 {n} 条待批准变更指向这些文件，批准后会重新生成该文件。",
                               "en": "Note: {n} pending change(s) still target these files; approving them recreates the file."},
    "memory.archived": {"zh": "已归档 {n} 个记忆文件", "en": "Archived {n} memory file(s)"},
    "memory.archive_fail": {"zh": "有 {n} 个文件没能归档：", "en": "{n} file(s) could not be archived:"},
    "memory.confirm_mode": {"zh": "记忆写入需我逐条确认（关掉则一律进「待批准」队列）",
                            "en": "Ask me to confirm each memory write (off = everything goes to the Pending queue)"},
    "memory.empty": {"zh": "这个文件还没有条目。", "en": "No entries in this file yet."},
    "memory.no_match": {"zh": "没有匹配的条目。", "en": "No matching entries."},
    "memory.dormant": {"zh": "沉睡", "en": "dormant"},
    "close": {"zh": "关闭", "en": "Close"},

    # ---- 缓存清理 ----
    "cache.clear": {"zh": "清理缓存（BETA）", "en": "Clear cache (BETA)"},
    "cache.title": {"zh": "清理缓存（BETA）", "en": "Clear cache (BETA)"},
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
    "confirm.kind.cmd": {"zh": "CMD", "en": "cmd"},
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
    "chat.stop": {"zh": "停 止", "en": "STOP"},
    "chat.stopping": {"zh": "正在停止…", "en": "Stopping…"},
    "chat.stopped": {"zh": "已停止本轮生成。", "en": "Generation stopped."},
    "entry.placeholder": {"zh": "输入任务到 Local Harness…",
                          "en": "Type a task for Local Harness…"},
    "video.chip": {"zh": "▶ 视频 {name}（点击播放）",
                   "en": "▶ Video {name} (click to play)"},
    "tool.calls": {"zh": "调用工具: {summary}", "en": "Tool calls: {summary}"},
    "tool.group": {"zh": "本轮 {n} 次工具调用", "en": "{n} tool calls this turn"},
    "tool.group.last": {"zh": "最后：{name}", "en": "last: {name}"},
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
    "settings.sub.model": {"zh": "模型", "en": "Model"},
    "settings.sub.perm": {"zh": "权限与关键词", "en": "Permissions & keywords"},
    "settings.sub.context": {"zh": "上下文", "en": "Context"},
    "settings.sub.media": {"zh": "媒体", "en": "Media"},
    "settings.sub.task": {"zh": "任务与超时", "en": "Tasks & timeouts"},
    "settings.sub.tts": {"zh": "语音", "en": "Voice"},
    "settings.sub.backend": {"zh": "后端", "en": "Backends"},
    # ---- 后端控制台 ----
    "backend.title": {"zh": "后端与模型", "en": "Backends & models"},
    "backend.refresh": {"zh": "刷新", "en": "Refresh"},
    "backend.start": {"zh": "启动", "en": "Start"},
    "backend.stop": {"zh": "停止", "en": "Stop"},
    "backend.log": {"zh": "日志", "en": "Logs"},
    "backend.free": {"zh": "释放内存", "en": "Free memory"},
    "backend.status.running": {"zh": "运行中", "en": "Running"},
    "backend.status.stopped": {"zh": "未运行", "en": "Stopped"},
    "backend.status.unknown": {"zh": "状态未知", "en": "Unknown"},
    "backend.status.ondemand": {"zh": "按次合成", "en": "On demand"},
    "backend.status.off": {"zh": "未启用", "en": "Disabled"},
    "backend.status.starting": {"zh": "启动中…", "en": "Starting…"},
    "backend.status.stopping": {"zh": "停止中…", "en": "Stopping…"},
    "backend.models": {"zh": "{n} 个模型", "en": "{n} models"},
    "backend.served": {"zh": "服务 {n} 个", "en": "served {n}"},
    "backend.role.comfyui": {"zh": "图片 / 视频生成 · ComfyUI",
                             "en": "Image / video · ComfyUI"},
    "backend.role.llm": {"zh": "本地语言模型 · LM Studio / OpenAI 兼容",
                         "en": "Local model · LM Studio / OpenAI-compatible"},
    "backend.role.tts": {"zh": "语音合成", "en": "Speech synthesis"},
    "backend.queue": {"zh": "队列 {r} 运行 / {p} 等待",
                      "en": "queue {r} running / {p} waiting"},
    "backend.ram_free": {"zh": "可用内存 {g} GB", "en": "{g} GB free"},
    "backend.installed": {"zh": "已安装 {n} 个", "en": "{n} installed"},
    "backend.loaded_count": {"zh": "已加载 {n} 个", "en": "{n} loaded"},
    "backend.ondemand": {"zh": "ComfyUI 按需加载：进程在跑即可，无需常驻",
                         "en": "ComfyUI loads models on demand; the process only needs to be up"},
    "backend.no_models": {"zh": "没有发现模型文件", "en": "No model files found"},
    "backend.models_label": {"zh": "模型", "en": "Models"},
    "backend.loaded_none": {"zh": "当前没有模型驻留内存", "en": "No model is loaded right now"},
    "backend.only_supported": {"zh": "只列出需要常驻进程的本机后端（ComfyUI / 模型服务 / OpenAI 兼容语音）；say 与 speech CLI 直接合成，不需要后台进程，因此不在此列。",
                               "en": "Only local backends that need a resident process are listed (ComfyUI / model server / OpenAI-compatible speech); the say and speech CLIs synthesise directly and need no process."},
    "backend.more": {"zh": "还有 {n} 个…", "en": "+{n} more"},
    "backend.models_summary": {"zh": "模型：{x}", "en": "Models: {x}"},
    "backend.models_n": {"zh": "模型 {n} 个", "en": "{n} models"},
    "backend.loaded_none_short": {"zh": "未加载", "en": "none loaded"},
    "backend.view_models": {"zh": "查看模型…", "en": "View models…"},
    "backend.dialog.title": {"zh": "{name} · 模型", "en": "{name} · models"},
    "backend.dialog.model": {"zh": "模型", "en": "Model"},
    "backend.dialog.target": {"zh": "填到哪", "en": "Paste into"},
    "backend.dialog.copy_hint": {"zh": "双击复制模型名", "en": "Double-click to copy"},
    "backend.target.image": {"zh": "媒体·模型", "en": "Media · Model"},
    "backend.target.chroma": {"zh": "媒体·模型", "en": "Media · Model"},
    "backend.target.diffusion": {"zh": "媒体·模型", "en": "Media · Model"},
    "backend.target.video": {"zh": "媒体·视频模型", "en": "Media · Video model"},
    "backend.target.i2v": {"zh": "媒体·图生视频模型", "en": "Media · I2V model"},
    "backend.target.vae": {"zh": "媒体·视频 VAE", "en": "Media · Video VAE"},
    "backend.target.clip": {"zh": "媒体·视频 CLIP", "en": "Media · Video CLIP"},
    "backend.target.auto": {"zh": "", "en": ""},
    "backend.target.llm": {"zh": "设置·模型", "en": "Settings · Model"},
    "backend.target.llm_current": {"zh": "设置·模型 · 当前", "en": "Settings · Model · current"},
    "backend.target.tts": {"zh": "设置·语音", "en": "Settings · Voice"},
    "backend.target.tts_voice": {"zh": "语音·声音", "en": "Voice · Speaker"},
    "backend.target.tts_engine": {"zh": "语音·引擎", "en": "Voice · Engine"},
    "tts.catalog_hint": {"zh": "只列本机已安装且可用的语音模型（空目录会自动忽略）；其它引擎在「设置 → 语音」里选，首次使用时才下载。",
                         "en": "Only speech models that are installed and usable are listed (empty folders are ignored); other engines are chosen in Settings → Voice and download on first use."},
    "backend.target.tts_model": {"zh": "语音·模型", "en": "Voice · Model"},
    "backend.target.tts_bundle": {"zh": "本地模型 · 自动使用",
                                  "en": "Local model · used automatically"},
    "backend.current_short": {"zh": "当前", "en": "current"},
    "backend.tts_available": {"zh": "未启用 · 本机已安装 {n} 个语音模型",
                              "en": "Disabled · {n} speech models installed"},
    "backend.no_fillable": {"zh": "没有需要填写的模型", "en": "No models to fill in"},
    "backend.click_copy": {"zh": "点击模型名复制，直接填到「媒体」配置里",
                           "en": "Click a model name to copy it into the media settings"},
    "backend.copied": {"zh": "已复制：{name}", "en": "Copied: {name}"},
    "backend.loaded": {"zh": "已加载：{x}", "en": "Loaded: {x}"},
    "backend.sleep.label": {"zh": "媒体任务期间休眠本地模型",
                            "en": "Suspend the local model during media tasks"},
    "backend.sleep.hint": {"zh": "仅在空闲时休眠：有进行中的对话、运行中的后台子任务或待汇总结果时，本次媒体任务会跳过卸载并提示；已休眠后再提交媒体任务不会重复卸载，全部结束才唤醒一次。休眠期间后台结果汇总等到唤醒后再继续；你主动发消息会立即结束休眠并提示（模型按需重载，不打断正在生成的 ComfyUI）。",
                           "en": "Sleeps only when idle: if a chat turn is running, background subtasks are active, or results await summarizing, the unload is skipped and you are told; further media tasks while already asleep do not unload again, and waking happens once after all of them finish. Auto-summaries wait for the wake-up; sending a message yourself ends the sleep immediately with a notice (the model loads on demand without interrupting a running ComfyUI task)."},
    "backend.allow.label": {"zh": "允许 agent 启停后端（每条需你确认）",
                            "en": "Allow the agent to start/stop backends (each call needs your confirmation)"},
    "backend.allow.hint": {"zh": "agent 不能启停它自己正在用的模型；模型的启动只能由你点。",
                           "en": "The agent cannot start or stop the model it is running on; starting the model is yours to click."},
    "backend.started": {"zh": "已启动", "en": "Started"},
    "backend.stopped": {"zh": "已停止", "en": "Stopped"},
    "backend.fail": {"zh": "操作失败：{e}", "en": "Failed: {e}"},
    "backend.sleep.ok": {"zh": "已卸载本地模型，媒体结束后自动唤醒",
                         "en": "Local model unloaded; it will wake after the media task"},
    "backend.sleep.fail": {"zh": "卸载失败：{e}", "en": "Unload failed: {e}"},
    "backend.wake.ok": {"zh": "已唤醒本地模型", "en": "Local model is back"},
    "backend.wake.fail": {"zh": "唤醒失败：{e}", "en": "Wake failed: {e}"},
    "backend.wake.llm_off": {"zh": "本地模型服务未运行：请先在「后端」页启动，模型会按需加载",
                             "en": "The local model server is not running: start it in Backends; the model loads on demand"},
    "backend.wake.early": {"zh": "已结束媒体休眠，本地模型将按需重新加载",
                           "en": "Ended media sleep; the local model will load again on demand"},
    "backend.freed": {"zh": "已请求 ComfyUI 释放模型内存", "en": "Asked ComfyUI to free model memory"},
    "backend.no_cmd": {"zh": "没有可用的启动命令", "en": "No start command available"},
    "backend.err.no_stop_command": {"zh": "该进程是外部启动的，且没有配置停止命令",
                                    "en": "This process was started outside the app and has no stop command"},
    "backend.err.no_start_command": {"zh": "没有可用的启动命令",
                                     "en": "No start command available"},
    "backend.err.start_timeout": {"zh": "启动超时", "en": "Start timed out"},
    "backend.err.stop_timeout": {"zh": "停止超时", "en": "Stop timed out"},
    "backend.agent_llm_denied": {"zh": "agent 不能启停自己正在使用的模型",
                                 "en": "The agent cannot start or stop the model it is running on"},
    "section.local": {"zh": "本地模型", "en": "Local model"},
    "section.cloud": {"zh": "云模型（仅用于搜索功能）",
                      "en": "Cloud model (search only)"},
    "show.key": {"zh": "显示 API key", "en": "Show API keys"},
    "save.apply": {"zh": "保存并应用", "en": "Save & Apply"},
    "section.advanced": {"zh": "高级权限（谨慎开启）", "en": "Advanced permissions (use with care)"},
    "perm.full_access": {"zh": "允许 agent 读写用户账户范围内的任意文件",
                         "en": "Allow agent to read/write any file in the user account scope"},
    "perm.allow_exec": {"zh": "允许 agent 执行代码和命令行（Bash / cmd，每条命令都需你确认）",
                        "en": "Allow agent to run code and shell commands (Bash / cmd, every command needs your confirmation)"},
    "perm.allow_skill_write": {"zh": "允许 agent 新建技能（只能新建、不可覆盖、不可改可信标记）",
                               "en": "Allow agent to create new skills (new only, no overwrite, cannot change trust)"},
    "perm.allow_web_fetch": {"zh": "允许 agent 抓取网页（BETA）（仅公网 http(s)，禁内网，每条需你确认）",
                             "en": "Allow agent to fetch web pages (BETA) (public http(s) only, no intranet, each call needs confirmation)"},
    "perm.keywords": {"zh": "拦截关键词", "en": "Blocked keywords"},
    "perm.keywords_hint": {"zh": "逗号分隔，大小写不敏感。命令含任一关键词时在执行前直接拒绝、不弹确认。留空则恢复默认 .env,sk-。",
                           "en": "Comma-separated, case-insensitive. Commands containing any keyword are rejected before execution, without a confirmation prompt. Leave empty to restore the default .env,sk-."},
    "perm.warning": {"zh": "⚠ 禁区始终对 agent 关闭：审计日志 / 会话记录原始文件 / .env 配置文件。关闭开关后恢复默认限制。",
                     "en": "⚠ Always off-limits to the agent: audit logs / raw session record files / .env config. Turning switches off restores default limits."},
    # ---- 上下文压缩 + 历史回查 ----
    "section.media": {"zh": "通用与图片（OpenAI 兼容 / 本地 SDXL）",
                      "en": "General & image (OpenAI-compatible / local SDXL)"},
    "section.task_limits": {"zh": "后台任务与超时", "en": "Background tasks & timeouts"},
    "section.tts": {"zh": "语音朗读", "en": "Speech"},
    "tts.auto_read": {"zh": "自动朗读新回复", "en": "Auto-read new replies"},
    "field.tts_engine": {"zh": "引擎", "en": "Engine"},
    "tts.engine.off": {"zh": "关闭（不朗读）", "en": "Off (no speech)"},
    "tts.model_hint": {"zh": "仅 qwen3 引擎生效：留空 = 默认模型 aufklarer/Qwen3-TTS-CoreML；也可填其它 Hugging Face 模型 ID。cosyvoice 等引擎忽略此字段（它们用模型目录 + 参考音色）。",
                       "en": "Only used by the qwen3 engine: empty = default model aufklarer/Qwen3-TTS-CoreML; you may enter another Hugging Face model ID. Other engines such as cosyvoice ignore this field (they use a model directory plus a reference voice)."},
    "tts.openai_hint": {"zh": "模型与音色由你的语音服务决定（常见如 tts-1 / alloy）；留空则用服务默认值。",
                        "en": "Model and voice are defined by your speech service (e.g. tts-1 / alloy); leave empty to use the service defaults."},
    "tts.engine.speech": {"zh": "speech-swift（本地）", "en": "speech-swift (local)"},
    "tts.engine.openai": {"zh": "OpenAI 兼容接口（/v1/audio/speech）",
                          "en": "OpenAI-compatible (/v1/audio/speech)"},
    "tts.engine.say": {"zh": "macOS say（系统嗓音，零依赖）",
                       "en": "macOS say (system voice, zero deps)"},
    "section.tts_speech": {"zh": "speech-swift（本地）", "en": "speech-swift (local)"},
    "field.tts_speech_engine": {"zh": "引擎", "en": "Engine"},
    "field.tts_speech_model": {"zh": "模型（可选，qwen3 用 --model）",
                               "en": "Model (optional; qwen3 uses --model)"},
    "field.tts_speech_args": {"zh": "额外参数（可选，原样传给 speech）",
                              "en": "Extra arguments (optional, passed to speech)"},
    "section.tts_openai": {"zh": "OpenAI 兼容（/v1/audio/speech）",
                           "en": "OpenAI-compatible (/v1/audio/speech)"},
    "section.tts_say": {"zh": "macOS say", "en": "macOS say"},
    "section.tts_common": {"zh": "通用", "en": "Common"},
    "field.tts_cli": {"zh": "speech CLI（命令或绝对路径）", "en": "speech CLI (command or path)"},
    "field.tts_bundle": {"zh": "CosyVoice3 模型目录（仅 cosyvoice）",
                         "en": "CosyVoice3 bundle (cosyvoice only)"},
    "field.tts_tokenizer": {"zh": "speech_tokenizer（仅 cosyvoice，可选）",
                            "en": "speech_tokenizer (cosyvoice only, optional)"},
    "field.tts_ref": {"zh": "参考音色 wav（可留空，自动生成）", "en": "Reference wav (optional; auto)"},
    "field.tts_ref_text": {"zh": "参考音色对应的文字", "en": "Reference transcript"},
    "field.tts_language": {"zh": "语言（chinese / english / …）", "en": "Language (chinese / english / …)"},
    "field.tts_base": {"zh": "Base URL（到 /v1 为止）", "en": "Base URL (up to /v1)"},
    "field.tts_model": {"zh": "模型名", "en": "Model"},
    "field.tts_voice": {"zh": "声音（voice）", "en": "Voice"},
    "field.tts_key": {"zh": "API key", "en": "API key"},
    "field.tts_say_voice": {"zh": "系统嗓音（say -v 的名字）", "en": "System voice (say -v name)"},
    "field.tts_max_chars": {"zh": "单次朗读最大字数", "en": "Max characters per read"},
    "tts.link": {"zh": "朗读", "en": "Read aloud"},
    "tts.stop": {"zh": "停止朗读", "en": "Stop"},
    "tts.speaking": {"zh": "正在合成语音…", "en": "Synthesizing…"},
    "tts.playing": {"zh": "正在朗读（点「停止朗读」可打断）", "en": "Speaking (press Stop to interrupt)"},
    "tts.failed": {"zh": "朗读失败", "en": "Speech failed"},
    "tts.disabled": {"zh": "朗读未启用：设置 → 语音", "en": "Speech is off: Settings → Voice"},
    "field.job_timeout": {"zh": "后台命令超时（秒，也是上限）",
                          "en": "Background command timeout in seconds (also the cap)"},
    "field.task_wait": {"zh": "同回合等待上限（秒）",
                        "en": "Same-turn wait budget (seconds)"},
    "field.child_timeout": {"zh": "后台子代理超时（秒）",
                            "en": "Background child agent timeout (seconds)"},
    "field.media_image_timeout": {"zh": "图片生成超时（秒）",
                                  "en": "Image generation timeout (s)"},
    "field.media_video_timeout": {"zh": "视频生成超时（秒）",
                                  "en": "Video generation timeout (s)"},
    "task.limits_hint": {"zh": "后台命令包括 run_bash / run_cmd / run_python / spawn_job；"
                               "同回合等待是 agent 在一轮里最多等后台结果多久，超时后剩余结果由自动唤醒补送。"
                               "媒体生成也在任务页里，可随时取消。",
                         "en": "Background commands include run_bash / run_cmd / run_python / spawn_job. "
                               "The same-turn budget is how long an agent turn waits for background results; "
                               "the rest arrives via auto-wake. Media tasks also live in the Tasks tab and "
                               "can be cancelled at any time."},
    "field.media_protocol": {"zh": "协议（comfyui / openai）", "en": "Protocol (comfyui / openai)"},
    "field.media_base": {"zh": "Base URL", "en": "Base URL"},
    "field.media_model": {"zh": "模型（ComfyUI 文件名 / OpenAI 模型名）",
                          "en": "Model (ComfyUI file name / OpenAI model)"},
    "field.media_key": {"zh": "API key", "en": "API key"},
    "media.cfg_hint": {"zh": "协议自动识别（能应答 /system_stats 的按 ComfyUI，否则按 OpenAI 兼容接口）。"
                             "模型名都按 ComfyUI models 目录里的文件名填；模型名含 Chroma 时自动走 Chroma 工作流，并启用图生图。",
                       "en": "The protocol is detected automatically (ComfyUI if /system_stats "
                             "answers, otherwise OpenAI-compatible). Model names must match the "
                             "files under ComfyUI's models folders. A model containing Chroma uses "
                             "the Chroma workflow and enables image→image."},
    "media.mode": {"zh": "直接生成媒体", "en": "Direct media"},
    "media.mode_hint": {"zh": "语言模型被跳过", "en": "Language model skipped"},
    "media.kind.image": {"zh": "图片", "en": "Image"},
    "media.kind.video": {"zh": "视频", "en": "Video"},
    "media.kind.i2v": {"zh": "图生视频", "en": "Image→video"},
    "media.kind.i2i": {"zh": "图生图", "en": "Image→image"},
    "media.steps": {"zh": "步数", "en": "Steps"},
    "media.seed": {"zh": "Seed", "en": "Seed"},
    "media.done": {"zh": "已生成", "en": "Generated"},
    "media.need_image": {"zh": "图生视频需要先上传或引用一张图片",
                         "en": "Image→video needs an uploaded/referenced image"},
    "media.need_prompt": {"zh": "请先输入要生成的内容", "en": "Type a prompt first"},
    "media.submitted": {"zh": "已提交后台任务 {id}（任务页可取消）",
                        "en": "Queued as background task {id} (cancel in Tasks)"},
    "media.sleep_skipped": {"zh": "有进行中的对话或后台任务，本次未休眠本地模型",
                            "en": "A chat turn or background task is active; the local model was not suspended this time"},
    "media.done_other": {"zh": "媒体任务完成（结果已写入原会话）",
                         "en": "Media task finished (result written to its session)"},
    "media.prefix": {"zh": "[直接生成媒体] ", "en": "[direct media] "},
    "media.cancelled": {"zh": "已取消生成", "en": "Generation cancelled"},
    "media.failed": {"zh": "生成失败", "en": "Generation failed"},
    "media.notice_role": {"zh": "媒体", "en": "Media"},
    "section.media_video": {"zh": "视频工作流（ComfyUI）",
                            "en": "Video workflows (ComfyUI)"},
    "field.media_video_base": {"zh": "视频 Base URL",
                               "en": "Video Base URL"},
    "field.media_video_model": {"zh": "文生视频模型（UNet 文件名）",
                                "en": "Text→video model (UNet file)"},
    "field.media_i2v_model": {"zh": "图生视频模型（VACE UNet 文件名）",
                              "en": "Image→video model (VACE UNet file)"},
    "field.media_video_clip": {"zh": "文本编码器（CLIP 文件名）",
                               "en": "Text encoder (CLIP file)"},
    "field.media_video_vae": {"zh": "VAE（文件名）", "en": "VAE (file)"},
    "media.err.no_base": {"zh": "媒体接口 URL 为空，请到「设置 → 媒体」填写",
                          "en": "Media URL is empty — fill it in Settings → Media"},
    "media.err.unreachable": {"zh": "连不上 {base}：{detail}",
                              "en": "Cannot reach {base}: {detail}"},
    "media.err.frames": {"zh": "视频帧数必须是 4n+1（例如 33 / 81）",
                         "en": "Video frames must be 4n+1 (e.g. 33 / 81)"},
    "media.err.image_required": {"zh": "图生视频 / 图生图需要一张参考图",
                                 "en": "Image→video / image→image needs a reference image"},
    "media.err.chroma_required": {"zh": "图生图需要 Chroma 模型：把「设置 → 媒体 → 模型」填成 Chroma1-HD-fp8mixed.safetensors",
                                  "en": "Image→image requires Chroma: set Settings → Media → Model to Chroma1-HD-fp8mixed.safetensors"},
    "media.err.unknown_kind": {"zh": "未知生成类型：{kind}", "en": "Unknown media kind: {kind}"},
    "media.err.openai_video": {"zh": "OpenAI 兼容协议目前只支持文生图；视频请用 ComfyUI 工作流",
                               "en": "OpenAI-compatible endpoints support text→image only; use a ComfyUI workflow for video"},
    "media.err.unknown_protocol": {"zh": "未知协议：{protocol}（comfyui / openai）",
                                   "en": "Unknown protocol: {protocol} (comfyui / openai)"},
    "media.err.completed": {"zh": "ComfyUI 任务已完成，但没有返回可下载的产物",
                            "en": "ComfyUI finished but returned no downloadable output"},
    "media.err.timeout": {"zh": "生成超时（{seconds} 秒）", "en": "Generation timed out after {seconds}s"},
    "media.err.node": {"zh": "ComfyUI 节点报错 {node}：{error}",
                       "en": "ComfyUI node error {node}: {error}"},
    "media.err.generic": {"zh": "ComfyUI 返回错误：{detail}", "en": "ComfyUI error: {detail}"},
    "media.err.empty": {"zh": "接口没有返回图片：{detail}",
                        "en": "The endpoint returned no image: {detail}"},
    "media.err.no_data": {"zh": "返回里既没有 b64_json 也没有 url",
                          "en": "Response has neither b64_json nor url"},
    "media.err.cancelled": {"zh": "已取消生成", "en": "Generation cancelled"},
    "section.context": {"zh": "上下文与历史回查", "en": "Context & history lookup"},
    "perm.ctx_compact": {"zh": "上下文紧张时自动折叠旧消息（只影响发给模型的内容，会话记录一条不丢）",
                         "en": "Auto-fold old messages when context is tight (send-side only; the session record is never changed)"},
    "perm.history_tools": {"zh": "允许 agent 回查本会话记录（只读；翻其它会话需你确认，密钥自动脱敏）",
                           "en": "Let the agent read back this conversation's record (read-only; other sessions need your confirmation, secrets are redacted)"},
    "field.history_tool_max": {"zh": "历史检索：工具结果上限（字符，0=不截断）",
                               "en": "History search: tool result cap (chars, 0=no cap)"},
    "field.ctx_window": {"zh": "上下文窗口（token）", "en": "Context window (tokens)"},
    "field.ctx_trigger": {"zh": "触发比例（≥0.80）", "en": "Trigger ratio (≥0.80)"},
    "field.ctx_target": {"zh": "压缩目标（占窗口比例）", "en": "Compression target (of window)"},
    "field.ctx_keep": {"zh": "最少保留回合（下限）", "en": "Minimum recent turns (lower bound)"},
    "perm.context_hint": {"zh": "折叠只发生在发送侧：会话记录与界面里的对话都不变，agent 可用 search_history / read_history 翻回原文。",
                          "en": "Folding happens on the send side only: the session record and the on-screen conversation stay intact, and the agent can read the original back with search_history / read_history."},
    "confirm.kind.history": {"zh": "翻查其它会话记录", "en": "history lookup (other session)"},
    "confirm.history": {"zh": "⚠ 允许 agent {label}？  {preview}",
                        "en": "⚠ Allow the agent to {label}?  {preview}"},
    "ctx.status": {"zh": "上下文", "en": "Context"},
    "ctx.usage": {"zh": "上下文 {pct}%", "en": "Context {pct}%"},
    "ctx.folded": {"zh": "已折叠 {n} 条", "en": "{n} folded"},
    "ctx.idle": {"zh": "上下文 —", "en": "Context —"},
    "ctx.compress": {"zh": "压缩上下文", "en": "Compress context"},
    "ctx.compressing": {"zh": "正在整理本会话记忆…", "en": "Building session memory…"},
    "ctx.progress": {"zh": "整理中 {i}/{n}", "en": "Building {i}/{n}"},
    "ctx.compress_done": {"zh": "已写入本会话记忆（收拢 {n} 条）",
                          "en": "Session memory saved ({n} messages folded)"},
    "ctx.nothing": {"zh": "没有可压缩的旧消息", "en": "No older messages to compress"},
    "ctx.fail": {"zh": "压缩失败：{e}", "en": "Compress failed: {e}"},
    "ctx.chat_compressing": {"zh": "—— 压缩中 ——", "en": "—— Compressing ——"},
    "ctx.chat_done": {"zh": "—— 压缩完成 ——", "en": "—— Compression complete ——"},
    "ctx.chat_failed": {"zh": "—— 压缩失败 ——", "en": "—— Compression failed ——"},
    "ctx.chat_nothing": {"zh": "—— 无需压缩 ——", "en": "—— Nothing to compress ——"},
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
    "toast.paste_file": {"zh": "长文本已保存为文件",
                         "en": "Long text saved as a file"},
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
    "toast.pick_session": {"zh": "先新建或选择一个会话", "en": "Create or select a session first"},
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
        except Exception as e:
            error_log.swallow("i18n.set_lang", e)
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
        except Exception as e:
            error_log.swallow("i18n.load_from_env", e)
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
    except Exception as e:
        error_log.swallow("i18n._write_env", e)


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
