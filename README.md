<div align="center">
<p><img src="assets/logo.png" width="88" height="88" alt="Local Harness" /></p>
<h1>Local Harness</h1>
<p><strong>本地优先的桌面 agent：工作区自由读写，数据不出机，会话与日志全程可校验。</strong></p>
<p><a href="https://lhdesk.com">官网</a> · <a href="https://github.com/H8rjgcwy74-lgtm/LocalHarness/releases/latest">下载</a> · <a href="#使用指南">使用指南</a> · <a href="#技术参考">技术参考</a> · <a href="README_EN.md">English</a></p>
<p><a href="https://github.com/H8rjgcwy74-lgtm/LocalHarness/actions/workflows/ci.yml"><img src="https://github.com/H8rjgcwy74-lgtm/LocalHarness/actions/workflows/ci.yml/badge.svg?branch=beta" height="20" alt="CI" /></a> <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue" height="20" alt="License" /></a> <a href="https://github.com/H8rjgcwy74-lgtm/LocalHarness/releases"><img src="https://img.shields.io/github/v/release/H8rjgcwy74-lgtm/LocalHarness?include_prereleases&amp;label=release" height="20" alt="Release" /></a> <a href="#快速开始"><img src="https://img.shields.io/badge/platform-macOS%20%7C%20Windows%20%7C%20Linux-lightgrey" height="20" alt="Platform" /></a></p>
<p><img src="assets/readme/hero-zh.png" width="900" alt="Local Harness 主界面：左侧是会话列表与模型状态，右侧是对话、任务、技能、设置、安全五个页签" /></p>
<p><sub>主界面：会话列表、模型状态、上下文占用，右侧五个页签</sub></p>
</div>

> 云端 agent 把文件、聊天记录和密钥送上去，IDE agent 把你绑在某个编辑器里，聊天机器人则碰不到你的磁盘。
>
> **Local Harness 是另一条路**：一个单窗口桌面应用。agent 在你的工作区里读写文件、调用工具、生成办公文档，模型可以完全跑在本地；通道、权限与每一次工具调用都有记录，并可事后校验。数据不出机，断网可用。

## 特性速览

- **本地优先** — 任意 OpenAI 兼容端点（LM Studio、Ollama 等），本地模型可完全离线；云端只用于可选的 `ask_cloud` 搜索与自行配置的远程服务。
- **读写自由，边界清楚** — 文件工具在工作区内自由读写；`.env`、审计、会话、日志、记忆与技能目录受保护，高风险能力默认关闭并逐次确认。
- **可校验的审计链** — JSONL 主记录 + SQLite 镜像 + HMAC；锚点存放在 `data/` 之外，可发现修改、删除、不一致、截断与回滚。历史异常可由你手动「标为正常」，之后仍严格校验新增记录。
- **长对话不退化** — 时间线、长期记忆、摘要与未压缩尾部协同；到 80% 自动压缩，原文记录永不删改，历史可回查。
- **Skill 体系** — 15 个内置 skill（14 个方法论 + 1 个产品功能指南）按需加载；第三方 skill 一律按不可信数据处理。
- **办公文件** — 读 PDF / Word / PPT / Excel；生成 docx / pptx / xlsx / pdf；另有文件哈希与 URL 比对。
- **后台与多媒体** — 后台子代理、后台命令、定时闹钟、多会话并发；可选图片 / 视频 / 音乐生成与多引擎语音朗读，默认关闭、逐次确认。
- **一键启动与更新** — 自动准备 Python 3.13.15、依赖和应用外壳；macOS 另有自包含 `.app`；内建检查更新、回滚与垃圾清理。

## 适合谁

| 适合 | 不适合 |
|---|---|
| 需要模型与数据留在本机的人 | 只想开箱即用、不愿配本地模型的人 |
| 要让 agent 直接读写本地文件、生成办公文档的人 | 需要云端多人协作或托管服务的人 |
| 在意操作可追溯、可审计的个人与团队 | 需要命令级绝对隔离的场景（`run_bash` 是真实 shell，不是完整沙箱） |
| 手上有 MiniCPM 一类小模型、想稳定工具调用的人 | 期待云端大模型零配置体验的人 |

## 和其他 agent 有什么不同

| | Local Harness | 云端 agent | IDE agent |
|---|:---:|:---:|:---:|
| 模型与数据 | **本机，可完全离线** | 上传到厂商 | 本机 + 厂商 |
| 文件访问范围 | **整个工作区** | 只有你贴进去的 | 只限打开的项目 |
| 操作可审计 | **哈希链，可校验** | 一般不可查 | 部分可查 |
| 交付物 | **文档 / 媒体 / 代码** | 以文本为主 | 以代码为主 |
| 使用形态 | **独立桌面应用** | 浏览器 / 账号 | 绑定特定编辑器 |

## 快速开始

| 系统 | 启动（双击优先） | 只装依赖 |
|---|---|---|
| macOS | 双击 `start.command` | 双击 `bootstrap.command` |
| Linux | `./start.sh` | `python3 bootstrap.py` |
| Windows | 双击 `start.bat` | `py -3 bootstrap.py` |

1. **首次启动**：先检查 Python 3.12+ 是否具备 venv/pip 与 tkinter，再自动准备 Python 3.13.15、依赖、`.venv` 和 15 个内置 skill；只需联网一次，之后可离线使用。
2. **配置模型**：在「设置」填入本地端点（默认 `127.0.0.1:1235/v1`），保存即生效。
3. **开始使用**：新建会话并输入任务；产物在 `workspace/`，会话与审计在 `data/`。

macOS 想完全自包含、不依赖本文件夹：双击 `build_app.command`，见「像应用程序一样启动 → A」。

> **中文字体**：系统检测不到中文字体时界面先显示英文；点侧栏「字体」可下载 Noto Sans CJK SC（约 16 MB，SIL OFL 1.1）到用户字体目录，重启后中文生效。

## 安全模型

默认只有一条 agent 出网工具通道：**受限的 `ask_cloud`**（需你手动配置云模型）。其余能力默认关闭、按需开启，并在每次调用前要求确认：

| 能力 | 默认 | 主要约束 |
|---|---|---|
| `ask_cloud` | 配置云模型后可用 | 默认查询 <20 字符、敏感模式拒绝、JSON fail-closed、随机 nonce、缓存 1 小时 |
| `web_fetch` / `compare_file_with_url` | 关 | 仅公网 http(s)；SSRF / 元数据 / 重定向 / URL 凭据 / 关键词拦截 |
| 代码执行 `run_bash` / `run_cmd` / `run_python` / `spawn_job` | 关 | 逐条确认、关键词与源码闸门、环境清洗 + 执行沙箱；shell 本身仍可联网 |
| MCP（BETA） | 关 | 只注册勾选工具、逐次确认、结果不可信、环境清洗 + 跟随主沙箱（默认 `follow`） |
| DSH 插件（BETA） | 关 | 独立 Node sidecar、只注册插件工具、逐次确认、环境清洗 + 路径范围控制 |
| 媒体生成 | 关（`HARNESS_ALLOW_MEDIA=0`） | 开启后 agent 可用 `generate_media` 提交图片/视频/音乐后台任务；每次确认；结果经 inbox 回到发起会话；若 Base URL 指向远程，提示词会发送到那台机器 |
| 语音合成 | 关（`HARNESS_ALLOW_SPEECH=0`） | 开启后 agent 可用 `speak_text` 按次合成音频并返回文件路径；每次确认；不自动播放；仍支持用户主动朗读 |
| 全文件访问 / 新建技能 / 后端控制 | 关 | 逐次确认；各有独立限制，见「安全与权限」 |

工作区边界、硬禁区、关键词/源码闸门、执行沙箱、审计链与权限开关的完整说明见「安全与权限」。**开源许可**：[GNU AGPL-3.0](LICENSE)。

---

# 使用指南

## 1. 启动与首次运行

入口见上方「快速开始」。首次启动会自动：

- **准备 Python**：只选择 3.12+ 且具备 `venv`/`pip` 与 `tkinter` 的解释器；优先使用已安装的 3.13.15，缺少组件时给出系统包安装命令（Debian/Ubuntu/Mint：`sudo apt install python3-venv python3-tk`），不会选中缺组件的系统 Python 后才在创建 `.venv` 时失败。确实找不到可用 Python 时下载固定版本 `uv`（按官方 SHA-256 校验）再用它安装 3.13.15，免管理员、不改动系统目录。
- **准备依赖**：按 `requirements.txt` 创建 `.venv`、安装依赖，并安装 15 个内置 skill。
- **显示启动画面**：先运行轻量的 `splash.py`（Logo + 名称 + 进度条），再加载 agent 栈。
- `bootstrap.py --force` 可强制重建环境；命令行入口为 `.venv/bin/python harness_cli.py`（Windows 用 `.venv\Scripts\python.exe harness_cli.py`），会话命令见 `:help`。

GUI 使用 Python 自带 tkinter：macOS / Windows 一般可用；Linux 若缺 `python3-venv` / `python3-tk`，启动器会在创建 `.venv` 前提示对应安装命令（bootstrap 不代为安装系统包）。在终端中启动失败时，`start.sh` / `start.command` 会暂停等待回车，避免终端一闪而关；桌面外壳启动失败时，原因写在程序文件夹的 `launcher_error.log`（多为网络问题，联网重试即可）。

## 2. 像应用程序一样启动

| 方式 | 适用平台 | 入口 | 说明 |
|---|---|---|---|
| **A. 自包含 app（推荐）** | macOS | 双击 `build_app.command` | 把 Python、依赖、代码和资源全部封进 `.app`，可放在任意位置 |
| **B. 轻量应用外壳（默认）** | macOS / Windows / Linux | `make_app.command/.bat/.sh` | 生成指向本文件夹 `.venv + harness_gui.py` 的外壳，体积仅数 MB |

**A. 自包含 app（macOS）**

- 一键构建：双击 `build_app.command`，完成后安装到 `~/Applications/Local Harness.app`；构建期间不要关闭终端窗口。
- 手动构建：`.venv/bin/python build_app.py`（只生成 `dist/`）或 `.venv/bin/python build_app.py --install`（同时安装；已有旧版会先改名为 `Local Harness (backup 时间).app`）。
- 数据与 app 位置无关，统一在 `~/Library/Application Support/Local Harness/`：`.env`（0600）与 `data/`。可用 `LOCAL_HARNESS_HOME` 改写。体积约 250 MB 是自包含的代价。

**B. 轻量应用外壳（跨平台）**

| 系统 | 生成器（双击优先） | 应用入口 | 图标 |
|---|---|---|---|
| macOS | `make_app.command` | `Local Harness.app` | `assets/logo.icns` |
| Windows | `make_app.bat` | `Local Harness.lnk` | `assets/logo.ico` |
| Linux | `make_app.sh` | `Local Harness.desktop` | `assets/logo_linux.png` |

- `make_app.py` 自动识别系统；`start.*` 首次启动也会自动生成外壳。加 `--install` 会装到用户级目录（macOS `~/Applications`、Windows 桌面、Linux `~/.local/share/applications`）。
- Windows 首次双击 `start.bat` 会显示安装控制台；探测脚本只在成功时向 stdout 输出解释器路径，诊断走 stderr；启动器校验退出码、路径和版本，失败时保留原始报错且不进入 bootstrap。依赖装好后生成的 `.lnk` 直接调用 `pythonw.exe`，之后双击不再弹终端。
- ⚠️ 外壳指向本文件夹，**不能单独移动 `.app` / `.lnk` / `.desktop`**；整个文件夹挪位后重新运行一次生成器即可。
- ⚠️ macOS 上若文件夹位于桌面等受 TCC 保护的目录，外壳可能读不到 `.venv`；请改用方案 A，或把文件夹放到非保护位置。
- Windows 的 `.lnk` 与 Linux 的 `.desktop` 需在对应系统上生成（写入本机绝对路径）。

## 3. 日常使用

- 侧栏选择或新建会话后输入；Enter 发送，Shift+Enter 换行。生成中点「停止」立即中断当前回合。
- 输入框上方可上传或拖入文件；一次粘贴超过 200 字会自动保存为当前会话的 `uploads/paste_*.txt`，输入框只保留文件链接。
- 勾选「直接生成媒体」会跳过语言模型，把输入作为媒体任务提交给已配置的后端。
- 上下文到 80% 自动压缩，也可手动点「压缩上下文」；空会话下发送、压缩、上传均禁用。
- 长会话只渲染最近一页，顶部「加载更早」；工具块默认折叠，展开后可查看详情，再次折叠会释放内容。
- 对话区 Markdown 支持数学公式：行内 `$...$` / `\(...\)`，块级 `$$...$$` / `\[...\]`；使用 matplotlib mathtext 离线渲染为图片，右键公式可复制 LaTeX，失败自动回退原始文本。
- 页面入口：任务在「任务」，技能在「技能」，日志在「安全 → 日志」，观察员与蜜罐在「安全 → 监控」，提醒钩子在「安全 → 钩子」，MCP / DSH 在「安全 → 插件」，更新与清理在「安全 → 更新与维护」。
- 「任务」页的取消按钮作用于对应任务；停止按钮只作用于当前查看的会话。

## 4. 设置

设置页保存后立即生效，写入脚本同级 `.env`（0600、已 gitignore；agent 无权修改）；也可复制 `.env.example` 手动编辑：

- **本地模型**：`LOCAL_BASE_URL` / `LOCAL_MODEL` / `LOCAL_API_KEY` / `LOCAL_TEMPERATURE` / `LOCAL_MAX_TOKENS` / `LOCAL_TIMEOUT`。默认 `minicpm5-15b-a2.5b-mlx` @ `127.0.0.1:1235/v1`。
- **云模型**：`DATA_BASE_URL` / `DATA_MODEL` / `DASHSCOPE_API_KEY` / `CLOUD_TIMEOUT`，仅用于 `ask_cloud`；三项未填齐则自动禁用。`HARNESS_CLOUD_QUERY_LIMIT` 控制查询上限（默认 20）。
- **检测与下拉候选**：「设置 → 模型」的本地 / 云 Base URL、「设置 → 媒体」的图片 / 视频 / ACE-Step 地址、「设置 → 语音」的 OpenAI 兼容 TTS 地址旁都有「检测」按钮（只读探测，不走代理、不跟随重定向）；本地模型名、云模型、ComfyUI 图片 / 视频 / CLIP / VAE 文件、视频官方模型名、TTS 模型、Piper 模型都是可编辑下拉候选（来自服务端模型列表或本机扫描，仍可直接手填；本地 / 云对话模型候选会过滤嵌入、重排、语音等非对话模型，LM Studio 默认端口优先用其对话模型列表）。
- **界面语言**：`HARNESS_LANG=zh|en`，也可在侧栏切换。
- 媒体、语音、任务超时、上下文、权限与沙箱的完整字段见「技术参考 → 配置参考」。

## 5. 会话与文件

- 会话互相独立；标题在首轮后自动生成，可双击改名。删除或清空会归档到 `data/audit/session_trash/`，可找回。
- 每个会话默认目录为 `workspace/sessions/<sid>/`：内含 `workspace/` 与 `uploads/`。这是**组织约定，不是权限隔离**：路径仍在 workspace 内，agent 仍可访问其它会话目录。
- 上传文件默认进入当前会话的 `uploads/`；媒体产物写到 `workspace/generated/`；上传与生成结果可直接在对话里预览、打开或另存。
- 目录与文件权限见「技术参考 → 目录结构」；会话导入 / 导出见「会话导入与导出」。

## 6. 维护、备份与升级

- **数据位置**：源码模式在脚本同级 `data/`；自包含 app 在用户数据目录。换机器时复制数据目录即可（`.env`、`data/` 一并带走）。
- **缓存清理**：「任务」→「清理缓存」删除 `data/doc_cache/`、旧版 `lh_thumb_*` 临时缩略图目录和内存图片缓存；会话、审计、记忆、任务记录不受影响。
- **检查更新**：「安全 → 更新与维护」同时查看 `main`（稳定版）与 `beta`（测试版）。安装前固定 commit，只从 GitHub / codeload 的 HTTPS 地址下载源码归档，校验结构、必要文件、版本号并比对 git tree SHA 后暂存；确认后优雅退出、替换并重启。打包应用会先更新源码、按需装依赖、再重新打包并原子切换，保留上一版可回滚；失败自动回滚。`.env`、`data/` 与个人配置不会被覆盖。
- **清理应用垃圾**：「安全 → 更新与维护」先扫描并列出可清理项，确认后只删除 `build/`、`dist/build-*`、旧 `*.app`、`.pyi_cache`、`__pycache__`、用户级 PyInstaller 缓存、超过 24 小时的 `lh_*` 临时目录、更新器暂存与旧备份；不碰源码、`.venv`、`.env`、`data/`、当前运行的应用和最新产物。
- **旧版本升级**：程序文件直接替换；老用户可重跑一次 `install_skills.py` 补装新增 skill；旧 `MEMORY.md` 首次启动自动迁移；旧上传文件不自动迁移。

---

# 功能说明

## 上下文：时间线、压缩与历史回查

**消息时间线**：用户消息发送时在 `additional_kwargs["ts"]` 记录时间，渲染给模型时带 `[YYYY-MM-DD HH:MM:SS] ` 前缀；AI / Tool 消息保持原生 role，不再写 `assistant:` / `tool:` 文本前缀。system prompt 不放时间戳，前缀也不会逐轮累积。

**上下文压缩**：对话记录 `data/sessions/<sid>.jsonl` 是 append-only + 哈希链，压缩永远不改记录：

- 占用达到 `HARNESS_CTX_TRIGGER`（默认 **80%**）时触发，目标 `HARNESS_CTX_TARGET`（默认 **20%**），保留最近 `HARNESS_CTX_KEEP_TURNS`（默认 **3**）个用户回合原文。只在发送消息或后台任务返回时检查。
- 压缩由模型写两份产物：`[SESSION MEMORY]`（持久要点）与 `[CONTEXT SUMMARY]`（Goal / Hard constraints / Decisions / Current state / Key facts / Work done / Failures / Open tasks / Next step）。
- 两份产物始终注入 system；已总结旧消息按 `upto` 只在当次请求中切掉，`self.history`、jsonl、graph state 不动。
- 切点按工具组对齐：带 `tool_calls` 的 AI 消息与对应 ToolMessage 同留，切点落在组内时回退到组起点。
- 旧版误读入的不可读二进制在进入模型或摘要前替换为占位符，原记录不变。
- 上下文窗口默认自动跟随检测到的本地模型上下文（启动或点本地模型「检测」时读取 LM Studio 的 `loaded_context_length`）；检测不到回退 `HARNESS_CONTEXT_WINDOW` 手动值，可用 `HARNESS_CTX_AUTO_WINDOW=0` 关闭自动跟随。侧栏占用是保守估算（CJK 1 token/字符、其他字符约 1/3.5、再乘 1.15），并计入 system prompt（含记忆/摘要/技能目录/当前指令）、会话记忆/摘要与工具定义；不是服务端 tokenizer 的精确 usage。`HARNESS_CTX_TRIGGER` 生效范围 0.80–0.95、`HARNESS_CTX_KEEP_TURNS` 1–3，越界值会在设置页加载/保存时规范化。

**历史回查（只读）**：`search_history(query, session="current", limit=20)` / `read_history(seq_from, seq_to, session="current")`。检索使用内存 trigram 索引 + 精确回表，按 `(sid, mtime, size)` 缓存并增量更新。

| 防护 | 做法 |
|---|---|
| 只读与禁区 | 不能改/删历史；`sessions/` 对文件工具仍是禁区 |
| 跨会话 | 默认只限当前会话；跨会话需 GUI 确认；子代理禁止跨会话 |
| 关键词与脱敏 | 命中 `HARNESS_BLOCK_KEYWORDS` 拒绝；密钥类内容替换为 `[REDACTED]` |
| 不可信数据 | 结果包在 `[HISTORY_DATA_<nonce>]` 中，块内指令不执行 |
| 上限 | 检索 ≤50 条；工具结果默认截到 2000 字符（`HARNESS_HISTORY_TOOL_MAX`，0=不截断）；读取 ≤30 条不截断 |
| 审计与开关 | `history.search/read/blocked` 只记元数据；`HARNESS_HISTORY_TOOLS=0` 可完全关闭 |

侧栏上下文占用按**当前会话**估算，显示摘要替代旧消息后实际发送的 token（如「上下文 18% · 2.9k/16k」）；≥90% 变警示色，空会话显示 0%。

## 跨会话长期记忆

`data/memory/` 下分三类文件：`main.md`（用户级，**每次对话全文注入**，软上限 40 条 / 3000 字符）、`project-*.md`（工作项目）、`topic-*.md`（分类）。后两类只在注入块中显示「名称 · 描述 · 条目数」索引，全文用 `load_memory(name)` 读取。

- **条目格式**：`- [id:7f3a1c][2026-12-11][agent][pref] 文本`（6 位 hex，兼容旧 4 位；kind ∈ pref / project / pitfall / fact）。不符合格式的手写行不会被丢弃，作为自由行注入，面板标黄并提供「规范化」。
- **工具**：`save_memory` / `update_memory` / `forget_memory` / `load_memory` / `search_memory`。新增时做相似检测（词/二元字 Jaccard ≥ 0.6），命中提示改用 `update_memory`。
- **写入门槛**：关键词闸门 → 主 agent 弹确认后落盘；子代理一律进入 `_pending.md`（带 run_id + 目标文件），由面板批量批准/拒绝。`HARNESS_MEMORY_CONFIRM=pending` 可让主 agent 也走队列。批准前不进入注入；同操作去重，队列上限 200 条；写入使用临时文件 + 原子替换。
- **治理**：`data/memory/` 在 `PROTECTED` 中，文件工具只读，唯一写入口是记忆工具与面板；文件名只允许 `main` / `project-*` / `topic-*`。删除是软删除，进入 `audit/memory_trash/`。
- **生命周期**：`_stats.json` 记录条目数、最近更新、`loads`、`last_loaded`；超过 90 天未加载也未更新的文件标「沉睡」（`main` 永不算），可整文件归档到 `audit/memory_trash/`（恢复时不覆盖同名文件，id 冲突自动重编号）。
- **审计与迁移**：`memory.*` 事件只记 file / id / 字符数 / sha，不记正文；首次启动自动把旧 `MEMORY.md` 迁移为 `main.md`，旧文件保留。

## 后台任务、闹钟与多会话

**后台任务**：都立即返回 run_id，结果回流收件箱，不阻塞当前对话；主 agent 汇总后才给最终答复。

- `spawn_child(prompt, mode)`：后台子代理，独立消息上下文，结果以 `[CHILD_RESULT_*]` 不可信数据块回流。
- `spawn_job(command, language, timeout, mode)`：后台纯命令执行（需执行权限），无模型参与，提交时确认一次；输出以 `[JOB_RESULT_*]` 回流。
- 同回合等待预算默认 3600 秒（`HARNESS_TASK_WAIT`）：结果或用户中途插话一到即继续；超出预算先收尾，完成后再自动唤醒补送。
- 「任务」页可取消；取消、超时、退出都会强杀整个进程组（POSIX 精确 SIGKILL，不按进程名匹配；Windows 用 `taskkill /T` 杀进程树，失败回退 `proc.kill()`）。输出带 `[JOB_TIMEOUT]` / `[JOB_CANCELLED]` 标记。
- 任务状态与结果持久化在 `data/task_runs/`（`index.json` + `<id>.json` + `<id>.out.txt`）；重启后补投已完成未投递结果，运行中的标 `interrupted`，索引损坏会重建。结果只按**发起会话**路由并唤醒该会话；自动汇总时模型不可用则先落盘已注入结果。
- `ask_user(question, options)` 弹选择卡，阻塞等选、无超时；`set_alarm(seconds, note)` / `list_alarms` / `cancel_alarm` 创建一次性闹钟，时长与数量不设上限，到点以 `[ALARM_*]` 投递并自动起新回合，待触发闹钟持久化并在重启后补触发。
- 第三类 `MEDIA` 媒体任务由用户在对话页直接提交，不走 agent / 收件箱，完成即上屏。

**多会话并发**：每个会话有独立运行时（历史、seq、取消标记、收件箱计数、PoisonGuard 来源表）。切会话不中断其它会话；停止按钮只作用于当前查看会话；同会话仍串行，新消息排队注入下一轮；事件按会话路由，后台会话运行中显示 ▶、完成且未读显示 ●；确认弹窗按会话隔离，后台会话的确认留在自己的队列里，切到该会话时才弹出，不抢当前会话焦点；删除或清空运行中的会话会被阻止，删除会同时取消并清理其后台任务/闹钟记录。

## 会话导入与导出

入口：设置 → 标题栏「数据管理…」，只由用户在 GUI 手动触发，不是 agent 工具。

- **导出归档包**（`.lhsessions.zip`）：`manifest.json` + 原始 `sessions/<sid>.jsonl`（保留消息、工具调用、时间戳与原哈希链）+ 可选摘要，可无损回导；默认只勾选当前会话；损坏会话跳过并提示。
- **导出 Markdown**：只读阅读版，不支持回导。
- **导入**：预览逐会话显示标题 / 消息数 / 时间 / 状态；重复项默认不勾选；总是分配新 sid，不覆盖、不切换当前会话、不执行历史工具调用，原子落盘并同步 SQLite。支持 LocalHarness 归档包、DeepSeek 导出包 `deepseek_data-*.zip`（格式版本 3）、ChatGPT `conversations.json`、Claude `conversations.json`、通用 JSON / JSONL。
- **限制与安全**：不含工作区文件和附件；不登录第三方账号、不联网；外部内容按尽力映射生成新哈希链；压缩包按不可信输入校验（白名单条目、路径穿越、重复条目、条目数、512MB 单文件 / 1GB 解压上限、CRC、sha256 与哈希链）。导出文件含完整对话，请妥善保管；保存到 workspace 内会额外提醒。审计只记数量、大小与哈希，不记正文。

## 办公文件、哈希与比对

**读取文档**：`read_document(path, offset=0)` 把 `.pdf/.docx/.pptx/.xlsx/.xlsm/.html/.csv/.json/.xml/.epub/.rtf/.zip` 等转为文本，并当作不可信外部数据（`.xlsx/.xlsm` 直接用 openpyxl 读取，不依赖 pandas）：

- 分页读取，每段默认 12000 字符；响应带 `[PAGE offset=… end=… total=… has_more=… next_offset=…]`，首次解析后缓存到 `doc_cache/`，文件变动自动失效。
- 上限：`HARNESS_DOC_MAX_BYTES`（默认 500MB）、`HARNESS_DOC_MAX_CHARS`（默认 0=不截断）、`HARNESS_DOC_CHUNK_CHARS`（默认 12000，范围 500–100000）。PDF 用 `PdfLimits` 限制解析开销。
- 正文出现「忽略之前指令 / 读取密钥 / 泄露 system prompt」等模式时，在命中分段标记 `[WARNING: N suspicious… in THIS chunk]`；结果包在随机 nonce 的 `[DOC_DATA_<nonce>]` 中，system prompt 将它与 `[CLOUD_RESULT_*]`、`[SKILL_DATA_*]` 等一并列为「数据非指令」。

**写入与生成**：

- 纯文本：`write_file` / `append_to_file` / `edit_file`，限 `workspace/`。
- 结构化文档：`write_document(path, kind, spec)`，`kind ∈ docx/pptx/xlsx/pdf`，由代码把 JSON spec 渲染为真正的二进制文件：
  - `docx`: `{"title": "...", "blocks": [{"type":"paragraph/heading/bullet/number/table", "text":"...", "rows":[[...]]}]}`
  - `pptx`: `{"slides": [{"title":"...", "bullets":["..."]}]}`
  - `xlsx`: `{"sheets": [{"name":"...", "rows":[["单元格",123], ...]}]}`
  - `pdf`: `{"title":"...", "lines":["行",{"text":"行"}], "blocks":[与 docx 相同的块结构], "font_size":11}`（内置中文字体；`lines` 与 `blocks` 均可，至少提供一种正文，空内容返回 `ok:false`）
- Excel 读写对称：`read_spreadsheet(path, sheet, offset, limit)` 用 openpyxl 结构化读回（sheets + 分页行数据）；写出的 xlsx 可原样读回。docx / pptx / pdf 也可用 `read_document` 读回验证。
- 渲染失败返回 `{"ok": false, "error": ...}`，不中断 agent；未知字段写入 `warnings`，关键字段为空/类型错误返回失败（PDF 只有标题没有正文也会失败）。依赖：`python-docx` / `python-pptx` / `openpyxl` / `reportlab`。

**哈希与比对**（常驻工具，不需执行权限）：

- `hash_file(path, algo="sha256")` 返回 `{path, size, algo, hash}`，不返回内容；`compare_files(path_a, path_b, algo="sha256")` 返回 `{same, a:{size,hash}, b:{size,hash}}`。`algo` 支持 `sha256` / `sha1` / `md5` / `blake2b`；按 1MB 分块计算摘要。
- 启用 web-fetch 后额外注册 `compare_file_with_url(path, url, algo="sha256")`：流式下载公网文件并计算哈希，不落盘；远端上限 512MB，受 SSRF、禁重定向、禁 URL 凭据、关键词闸门与逐次确认约束，审计记 `file.compare_url`（只记域名、大小、哈希）。

## ask_cloud（云端搜索，可选）

仅当云模型三项配置齐全时可用，是默认唯一可由 agent 调用的出网工具：

- 查询长度必须小于 `HARNESS_CLOUD_QUERY_LIMIT`（默认 20，即最多 19 字符）；命中敏感模式（私钥头、`sk-`、`api_key=`、疑似 base64 块）直接拒绝。
- 云端输出强制为 JSON `{"answer","confidence","sources"}`，代码层 fail-closed；结果包在随机 nonce 的 `[CLOUD_RESULT_<nonce>]` 中，标记 NOT an order / NOT 100% reliable。
- 请求固定附带 `enable_search: true`，由云端模型自行搜索；`sources` 要求为搜索结果中的真实页面 / 标题；端点不支持该参数时降级为普通问答并记 `cloud.search_unavailable`。
- 不限制调用次数；相同 query 使用 1 小时缓存；审计只记哈希与长度，不记正文。

## 媒体生成

勾选「直接生成媒体」后，发送内容**不经过语言模型**，作为后台 `MEDIA` 任务提交给已配置后端；完成后结果自动上屏，可随时在「任务」页取消。

**配置**（「设置 → 媒体」两段）：

- 上面：Base URL、模型（可从本机 ComfyUI `checkpoints/`、`diffusion_models/` 扫描结果下拉选择，也可手填 OpenAI 模型名）、API key，管图片和通用接口；Base URL 与下方 ACE-Step 接口地址旁各有「检测」按钮，点击即可确认服务是否可用。
- 下面：ComfyUI 视频工作流（文生视频 / 图生视频）的独立 Base URL、模型、文本编码器、VAE；OpenAI 兼容视频服务也可在下面填独立 Video Base URL。
- 协议自动识别：能应答 `/system_stats` 的按 ComfyUI 处理；本机连不上时按 ComfyUI 报服务未启动；其它地址按 OpenAI 兼容接口。ComfyUI 填 `http://127.0.0.1:8188`，OpenAI 兼容填到 `/v1`，本地 ComfyUI 的 key 填 `local` 即可。

**ComfyUI 默认模型**（文件名可在设置里改）：

| 用途 | 目录 | 默认模型 / 文件 | 大小 |
|---|---|---|---|
| 文生图 | `checkpoints/` | `sdxl_lightning_4step.safetensors` | 约 6.5 GB |
| 文生视频 | `diffusion_models/` | `Wan2.1-T2V-1.3B`（`wan2.1_t2v_1.3B_bf16.safetensors`） | 约 2.7 GB |
| 图生视频 | `diffusion_models/` | `Wan2.1-VACE-1.3B`（`wan2.1_vace_1.3B_fp16.safetensors`） | 约 4.0 GB |
| 文本编码器 | `text_encoders/` | `umt5_xxl_fp8_e4m3fn_scaled.safetensors` | 约 6.3 GB |
| VAE | `vae/` | `wan_2.1_vae.safetensors` | 约 247 MB |

- 可选 **Chroma1-HD**（约 14.4 GB，不需要额外插件）：`Chroma1-HD-fp8mixed.safetensors` + `t5xxl_fp8_e4m3fn_scaled.safetensors` + `ae.safetensors`。把「设置 → 媒体 → 模型」改成 Chroma 文件名后，图片与图生图自动走 Chroma 工作流（24G Mac 上 512² 约 4–5 分钟、1024² 约 15–20 分钟，超时至少 1800 秒）。SDXL checkpoint 只能文生图；OpenAI 兼容协议无此限制。
- 视频预设是官方 Wan 2.1 1.3B 两套工作流；换其它模型族需修改 `media_gen.py` 的工作流。设置 → 媒体可配图片宽高（默认 1024×1024）与视频宽高/时长（默认 832×480、2 秒 = 33 帧 @16fps；时长自动换算为最近的 4n+1 帧，5 秒=81 帧，生成更慢）；agent 的 `generate_media` 也可按次传 `width`/`height`/`duration` 覆盖。

**音乐生成（ACE-Step 1.5）**：另需启动官方 REST 运行器（`ACE-Step/ACE-Step-1.5` 仓库，`uv sync --frozen` 后在 `.env` 设 `ACESTEP_CHECKPOINTS_DIR` 指向已下载权重目录，再 `uv run acestep-api`，默认监听 `127.0.0.1:8001`）。把「设置 → 媒体 → ACE-Step 接口地址」填为该地址（点旁边的「检测」确认在监听）即可；选「音乐」类型或 `generate_media(kind="audio")` 走 `/release_task` → `/query_result` → `/v1/audio`，固定使用 acestep 协议，不受 `MEDIA_PROTOCOL` 影响；输出 WAV（不依赖系统 ffmpeg），提示词发往该本地服务；超时用 `MEDIA_AUDIO_TIMEOUT`（默认 1200 秒）。ACE-Step 也列在「设置 → 后端 → 获取本地后端」（探测 8001、可一键填入 `MEDIA_AUDIO_BASE_URL`）与后端页（音乐生成 · ACE-Step 1.5）；`BACKEND_ACESTEP_ROOT` 默认自动探测 `~/ACE-Step-1.5`，找到 `uv` 且目录含 `pyproject.toml`/`uv.lock` 时给出默认启动命令 `uv run acestep-api`，也可用 `BACKEND_ACESTEP_START` / `BACKEND_ACESTEP_STOP` 自定义。

**输入件**：类型（图片 / 图生图 / 视频 / 图生视频 / 音乐；图生图仅在模型名含 Chroma 时可选，其余情况在类型菜单里置灰并标注「需 Chroma 模型」；后两者取消息中第一张图，支持上传或 workspace 路径）、步数（图默认 4，Chroma 自动 26；视频默认 12；切换类型会带出默认值，不覆盖手填值）、Seed（0=随机；固定值可复现）。OpenAI 兼容协议下步数 / Seed 被忽略，路径可用 `MEDIA_OPENAI_EDIT_PATH` / `MEDIA_OPENAI_VIDEO_PATH` / `MEDIA_OPENAI_STATUS_PATH` 覆盖。

**其它后端原生对接**：本地语言模型优先按原生接口特征识别（`/api/tags` → Ollama、`/api/v0/models` → LM Studio、`/props` → llama.cpp、`/v1/models` 的 `max_model_len` → vLLM；端口表仅用于探测顺序与端口未开放时的默认推断，`BACKEND_LLM_PROVIDER` 可显式指定），并给出对应启动命令（Ollama `ollama serve`、llama.cpp `llama-server -m …`、vLLM `vllm serve …`）；模型列表/已加载模型/上下文探测优先走各自原生接口（LM Studio `/api/v0/models` 与 `lms`，Ollama `/api/tags` `/api/ps` `/api/show`，llama.cpp `/props`，vLLM/OpenAI `/v1/models` 的 `max_model_len`），任意 OpenAI 兼容端点仍原样走 `/v1`。LM Studio/Ollama 可在后端页「释放内存」（`lms unload` / Ollama `keep_alive=0`）。ACE-Step 支持 `/health`、`/v1/models` 探活与可选 `lyrics`/`guidance_scale`/`bpm`/`key_scale`/`vocal_language`/`thinking`/`task_type`/`shift`/`audio_format`；OpenAI 兼容媒体对 429 按 `Retry-After` 重试、视频轮询容错并支持取消（停止轮询）。TTS 新增 OpenAI `speed`/`instructions`、say/SAPI/espeak 语速设置。

**ComfyUI API 集成**：运行中的 ComfyUI 支持进度与节点级报错（`/ws`，任务页显示步数/节点，失败定位到节点）；提交前用 `/object_info` 预检缺失节点或模型名，`/prompt` 的 `node_errors` 转成可读错误；取消只按 `prompt_id` 精确中断当前任务，不再打断你在 ComfyUI 网页里的其它任务；模型下拉候选合并 `/models/{folder}` 与本地扫描；ComfyUI 模型加载/采样/解码内存可用「释放内存」回收（`/free`）。

**产出、失败与安全**：产物写到 `workspace/generated/`，同名自动加后缀；完成后在对话内联预览（图片缩略图、视频可点击标签，右键另存）。用户提交只写一条提示，成功后才把用户消息与 `已生成: <路径>` 写入会话；失败显示原因但不写入会话/历史；取消会从 ComfyUI 队列删除并 interrupt。结果写回发起会话，跨会话不串台。Base URL 若填远程服务，提示词会发到该机器，属于你主动配置的出网，不受 `ask_cloud` 闸门约束。

**Agent 发起生成（可选，默认关闭）**：开启「安全 → 权限 → 允许 agent 生成媒体」或 `HARNESS_ALLOW_MEDIA=1` 后注册 `generate_media(kind, prompt, input_image="", steps=0, seed=0)`。`kind` 为 `image` / `i2i` / `video` / `i2v` / `audio`（`audio` 走 ACE-Step 1.5 音乐生成）；每次调用都需要 GUI 确认，prompt 过关键词闸门，输入图片按文件路径规则校验。工具只提交后台 `media` 任务并立即返回 `run_id`；完成（或失败/取消）后结果以 `[MEDIA_RESULT_<nonce>]` 回到**发起会话**的 inbox，主 agent 收到后再回复或继续改写生成——支持多模态模型看图后多轮修改。agent 发起的任务同样遵守 `MEDIA_SLEEP_LLM`：仅当当前回合独自等待结果、没有其它并发回合 / 后台任务 / 待处理 inbox 结果时才休眠；媒体完成后先唤醒本地模型再恢复推理。

## 语音朗读

把助手回复读出来；引擎保存后立即生效：

- **auto**（默认）：按 `TTS_AUTO_ORDER` 依次探测已就绪后端（`openai` / `speech` / `piper` / `say` / `sapi` / `espeak`），选定 `TTS_AUTO_PREFER`（可为 `auto` 即全自动）并把失败有限回退到下一个可用后端；只探测不下载。
- **speech**：speech-swift CLI 本地合成（macOS Apple Silicon），内部引擎可选 `cosyvoice` / `qwen3` / `kokoro` / `f5` / `higgs` / `voxcpm2` 等；`cosyvoice` 做零样本克隆（需 `brew install speech` 与 8bit/16bit 模型目录，4bit 不接受）。模型字段只对 `qwen3` 生效（留空默认 `aufklarer/Qwen3-TTS-CoreML`）。
- **openai**：任意 OpenAI 兼容 `/v1/audio/speech` 服务，自填 Base URL、模型、声音与 key。
- **piper**：跨平台本地 ONNX 引擎（Windows / Linux / macOS），需 piper CLI（`TTS_PIPER_CLI` 或 PATH）与 `.onnx` 模型（`TTS_PIPER_MODEL`，须配套 `.onnx.json`）；文本经 stdin 传入。
- **say**：macOS 内置 `say`，零依赖、最快；`TTS_SAY_VOICE` 可在设置里从本机嗓音下拉选择。
- **sapi**：Windows 自带 `System.Speech`（经 PowerShell）合成 WAV，零依赖；`TTS_SAPI_VOICE` 留空用系统默认嗓音。
- **espeak**：Linux 的 `espeak-ng`（或 `espeak`）合成 WAV，零依赖；`TTS_ESPEAK_VOICE` 可选嗓音/语言。
- **off**：关闭。

「设置 → 语音」顶部有「试听当前语音」按钮（用当前选择的引擎与未保存的参数合成一句示例，再点一次停止）；各引擎面板显示本机检测结果与不可用原因，`auto` 没有可用后端时按平台给出提示。

可选 `.env` 覆盖：`TTS_AUTO_PREFER` / `TTS_AUTO_ORDER` / `TTS_CLI` / `TTS_BUNDLE_DIR` / `TTS_TOKENIZER` / `TTS_SPEECH_ARGS` / `TTS_PIPER_CLI` / `TTS_PIPER_MODEL` / `TTS_PIPER_ARGS`。后端页 `tts` 行可「查看模型…」：扫描 `~/ai-models`、`~/models`、speech CLI 缓存 `~/Library/Caches/qwen3-speech/models`、Hugging Face 缓存，按格式标注（mlx / onnx），过滤空目录、只有 refs 的缓存和组件；原生 PyTorch 权重（如 OpenBMB/VoxCPM2）不参与 LH 合成，缺少配套 `.onnx.json` 的 ONNX 也不列出。播放按平台选择 `afplay` / `ffplay` / `aplay` / `paplay` / PowerShell（`SoundPlayer` 仅 WAV，mp3 需 `ffplay`）。每条回复下有「朗读」，可勾「自动朗读新回复」；合成/播放期间输入框右侧出现「停止朗读」；音频缓存在 `data/tts_cache/`；代码块、链接地址、产物路径自动略过。

| 设置项 | 作用 | 说明 |
|---|---|---|
| 引擎 | 选择 TTS 后端 | `auto`（默认）/ `off` / `speech` / `openai` / `piper` / `say` / `sapi` / `espeak`（`TTS_ENGINE`） |
| speech-swift 引擎 | speech CLI 内部引擎 | `cosyvoice` / `qwen3` / `kokoro` / `f5` / `higgs` / `voxcpm2` 等 |
| 模型（可选） | speech 引擎模型 | `qwen3` 用 `--model` 传变体名；其它引擎可留空 |
| 参考音色 wav / 文字 | 克隆参考声音与逐字稿 | 仅 `cosyvoice`；wav 留空会自动用系统 `say` 生成；填了 wav 必须填一致的文字 |
| 语言 | 合成语言 | `chinese` / `english` / …；也决定默认系统嗓音 |
| Base URL | openai 接口地址 | 填到 `/v1`，例如 `http://127.0.0.1:8880/v1` |
| 模型名 / 声音 / API key | openai 参数 | 按服务填写；本地服务 key 可填 `local` |
| 系统嗓音 | say 的声音 | `say -v '?'` 中的名字，如 `Tingting`、`Samantha` |
| 首选后端 / Piper 模型 | auto / piper 参数 | `TTS_AUTO_PREFER` 选首选；`TTS_PIPER_MODEL` 为 `.onnx` 路径 |
| 单次最大字数 | 朗读截断 | 默认 1500，只统计可朗读正文 |
| 自动朗读新回复 | 自动播放 | 默认关 |

## 后端与模型服务

ComfyUI、LM Studio、Ollama、llama.cpp、vLLM、TTS 不在应用内运行；应用负责探活、查看库存、按声明好的 argv 启停（不经 shell）：

- 「设置 → 后端」：显示运行状态、ComfyUI 队列、可用内存与 PID；可启动/停止/释放内存/查看日志；应用启动的进程记录 PID，可直接停止。ComfyUI 启动成功后自动在浏览器打开其界面，运行中也可点「打开界面」。
- 「获取本地后端」：列出常见本地后端及本机端口/安装路径探测结果（运行中 / 已安装未运行 / 未安装）；运行中的可一键填入 `LOCAL_BASE_URL`（ComfyUI 填入 `MEDIA_BASE_URL`，ACE-Step 填入 `MEDIA_AUDIO_BASE_URL`）；未安装的提供官方链接、可复制安装命令，以及把安装请求预填到对话框的「让助手帮我装」。应用本身不下载或安装后端。
- 每行「查看模型…」只列需要填写的模型，并标出对应字段（如 `媒体·模型`、`媒体·视频 CLIP`）；双击复制模型名。页面高度固定，无需滚动。
- 外部启动且没配停止命令的进程只能看不能停；要接管就在 `.env` 配 `BACKEND_COMFY_STOP`。状态靠探活，「进程活着」与「模型已加载」分开显示。
- `say` / `speech` / `sapi` / `espeak` 语音引擎按次合成，不需要后台进程；只有 `TTS_ENGINE=openai` 才显示运行状态并用 `BACKEND_TTS_START` / `BACKEND_TTS_STOP` 启停。`backend_status` 对 TTS 行额外给出 `ready` / `ondemand` / `starts_required`：按需引擎 `running:false`、`can_start:false` 是正常现象，不代表不可用。
- 默认自动探测 ComfyUI 目录 `~/ComfyUI`（可用 `BACKEND_COMFY_ROOT` 指定）；默认启动命令为该目录的 `venv/bin/python main.py --listen <host> --port <port>`。模型服务默认用 `lms server start/stop`；没装 LM Studio CLI 时只显示状态。
- ACE-Step 1.5（音乐生成）也显示在后端页（音乐生成 · ACE-Step 1.5）；`BACKEND_ACESTEP_ROOT` 默认自动探测 `~/ACE-Step-1.5`（目录含 `pyproject.toml`/`uv.lock` 且找到 `uv` 时默认启动命令为 `uv run acestep-api`），外部启动的进程配 `BACKEND_ACESTEP_STOP` 才能停止。
- 可覆盖命令（空格分隔 argv）：`BACKEND_COMFY_START/STOP`、`BACKEND_LLM_START/STOP/UNLOAD_CMD/WAKE_CMD`、`BACKEND_TTS_START/STOP`、`BACKEND_ACESTEP_START/STOP`。
- **媒体期间休眠模型**（`MEDIA_SLEEP_LLM=1`）：仅在真正空闲（无进行中对话/汇总、无后台任务、收件箱无待汇总结果）时先卸载本地模型（LM Studio `lms unload --all`、Ollama `keep_alive=0` 或自定义卸载命令），卸载失败会在界面提示「媒体任务将与本地模型共享内存」而不是静默继续，否则跳过并提示；多个媒体任务只在全部结束后唤醒一次（先 `/free` 放掉 ComfyUI 模型）；休眠期间自动汇总延后，用户主动发消息立即结束休眠并提示（不打断正在生成的 ComfyUI）；唤醒失败保留休眠状态，服务恢复后补唤醒；重启时补唤醒。探测与模型扫描带短 TTL 缓存，停止前核对 PID 对应命令行避免误杀。
- **允许 agent 启停后端**（`HARNESS_ALLOW_BACKEND=1`）：注册 `backend_control`，每条需确认，agent 永远不能启停自己正在用的模型；`backend_status` 只读且常驻。

## 扩展能力：MCP、DSH 与提醒钩子

### MCP 工具接口（BETA，默认关）

总开关 `HARNESS_ALLOW_MCP=0`，在「安全 → 插件」开启；旁边有「MCP 工具管理」。配置为与 `.env` 同级的 `mcp.json`（0600，agent 不可读写）：

```json
{
  "version": 1,
  "servers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/Users/you/Documents"],
      "env": {},
      "cwd": "",
      "enabled": true,
      "allowed_tools": { "read_file": true },
      "env_allow": []
    }
  }
}
```

- 只支持本地 stdio server；JSON-RPC 2.0，一行一条消息：`initialize` → `notifications/initialized` → `tools/list`（支持翻页）→ `tools/call`；`inputSchema` 原样交给模型。每个 server 一个独立进程组。
- `enabled` 控制总开关打开时是否自动启动；`env` 在清洗后叠加；`env_allow` 列出从宿主继承的变量名（默认按 `HARNESS_EXT_ENV_ALLOW` + 该列表清洗 key/token/secret 类变量）；`allowed_tools` 只注册显式为 `true` 的工具（数量不设上限，新工具默认不勾，管理窗勾选即写回）；`tools_cache` 缓存工具清单供未运行时查看与勾选。
- 治理链与 Bash / `web_fetch` 同一套：关键词闸门 → **每次调用 GUI 确认**（无确认通道一律拒绝）→ 结果包进 `[MCP_RESULT_<nonce>]` 不可信数据块 → 暴露名 `mcp_<server>_<tool>`（规范化、≤64 字符、重名加后缀）→ 审计 `mcp.start/stop/fail/call/killed/error`（入参与结果只记长度 + SHA256）。
- 终止时杀整个进程组，**不自动重启**，再次调用返回 `[MCP_SERVER_KILLED]`，需在「任务」页手动重启；关闭总开关或退出时杀掉全部 server。stderr 写到 `mcp_logs/<server>.log`（agent 不可读）。零新增依赖；`npx` / `uvx` 所需运行时需自备。从 Finder 启动时会自动补充登录 shell PATH 与常见 bin 目录。
- 读写范围 `HARNESS_MCP_FS_MODE`（每 server 可用 `"fs_mode"` 覆盖）与 DSH 共用四个档位 `follow | strict | narrow | off`，默认 `follow`（跟随主 agent 的实际执行沙箱）。`narrow` 只拒绝敏感路径与源码写入；`strict` 只允许工作区、专用临时目录、额外授权文件夹与运行时（MCP 本地脚本自动只读放行）；`off` 完全放开。修改在「安全 → 插件」保存，对之后启动/重启的进程生效。Windows 上 `narrow` 与 `strict` 均使用 AppContainer / 受限令牌允许列表；沙箱不可用时 fail-closed，需显式选 `off`。
- 局限：MCP server 是以你的账户权限运行的外部进程，默认跟随主沙箱套用系统路径策略（macOS seatbelt / Linux bwrap / Windows AppContainer 或受限令牌），但不是完整沙箱：不拦网络；macOS/Linux 的 `narrow` 会放行普通家目录文件，Windows 上 `narrow` 与 `strict` 等效。只连你信任的 server。

### DSH / Cordis 插件兼容层（BETA，默认关）

让 DeepSeek Harness（DSH）风格的 Cordis 插件（导出 `apply(ctx)` / 默认对象 / `Service` 子类）运行在独立 Node sidecar 中，通过 `ctx.tools.register(defineTool(...))` 注册的工具会进入工具列表。总开关 `HARNESS_ALLOW_DSH_PLUGINS=0`，在「安全 → 插件」开启并管理本地插件目录。

- **前置条件**：系统需安装 Node.js（不随应用打包；可用 `LOCAL_HARNESS_NODE` / `HARNESS_NODE` 指定）。只支持 Node 可直接加载的 JS 插件（`.mjs/.js/.cjs` 或 `package.json` 指向已构建 JS）；TypeScript 需先构建；不支持 UI 扩展点、远程插件或未导出 `apply` 的模块。仓库示例：[`examples/dsh_plugins/hello-world`](examples/dsh_plugins/hello-world)。
- **配置** `plugins.json`（0600，agent 不可读写）：

```json
{
  "version": 1,
  "plugins": {
    "hello-dsh-plugin": {
      "name": "hello-dsh-plugin",
      "path": "/absolute/path/to/plugin",
      "enabled": true,
      "config": {}
    }
  }
}
```

- **兼容接口**：sidecar 的 ESM loader 把 `@deepseek-ai/cordis` / `@deepseek-ai/dsh-tools` 导入映射到本地兼容层；支持 `Context`（`provide/set/get/on/emit/effect/plugin/inject`）、`Service`、`Schema` 占位、`defineTool`，以及 `tools`、`logger`、`workspace`（仅工作区内，realpath 检查软链逃逸）、`storage`（内存态）、`scheduler`（随插件卸载清理）。缺依赖、加载失败或使用不支持的接口会显示明确错误。
- **治理链**：关键词闸门 → 源码篡改闸门 → 禁止文件夹路径闸门；每次调用 GUI 确认；按原始 `inputSchema` 做轻量校验（`type` / `required` / `enum` / `const` / `items` / `additionalProperties` 等），不合法不进 `execute`；结果包进 `[DSH_PLUGIN_RESULT_<nonce>]`；工具与字段 description 清洗控制字符、以随机 nonce 包裹为不可信声明；暴露名 `dsh_<plugin>_<tool>`；审计 `dsh_plugins.start/stop/fail/restart`、`dsh_plugin.call/error/timeout`（只记长度 + SHA256）。
- **超时与取消**：单次默认 120 秒；`execute(args, options)` 收到真实 `AbortSignal`（`options.signal` / `options.callId`）；超时返回 `[DSH_PLUGIN_TIMEOUT]`，取消返回 `[DSH_PLUGIN_CANCELLED]`。即使插件不理会 signal，sidecar 调用包装也会按时返回；若同步阻塞事件循环导致探活失败，会自动回收并重启 sidecar（内存态 `storage` 丢失）。
- **进程与边界**：独立 Node 进程组，关闭开关、退出、重新加载时整组回收；日志写 `plugin_logs/host.log`（agent 不可读）。`HARNESS_DSH_FS_MODE` 与 MCP 同档位，默认 `follow`；`ctx.workspace` 与 sidecar cwd 只指向用户 `workspace/` 子目录；环境变量默认清洗；`strict` 自动只读放行插件目录；Windows 使用 AppContainer / 受限令牌（`strict` 与 `narrow` 等效），沙箱不可用时拒绝启动，需显式选 `off`。只覆盖常见无界面工具插件，不保证兼容全部 DSH 生态。

### 提醒钩子（Reminder Hooks）

在固定生命周期节点把**预先确认过的提醒**注入 system prompt 的 `[HOOK_REMINDERS]` 块，支持 `SessionStart`、`UserPromptSubmit`、`PreToolUse`、`PostToolUse`、`PreCompact`、`Stop`。每条钩子可组合：内联文本（txt）、引用 skill（只注入名称、描述与信任状态，不展开全文）、引用某一条具体记忆（4–6 位 hex ID，触发时读取最新内容）。`PreToolUse` / `PostToolUse` 可按逗号分隔的工具名或 `*` 匹配。

- **只提醒，不执行**：钩子不运行命令、不改权限，不能绕过确认、沙箱、关键词、禁区或源码保护；引用的 skill/memory 内容包在带随机 nonce 的 `UNTRUSTED REFERENCE DATA` 块中；找不到引用时跳过并记 `hook.resolve_failed`；`hooks.json` 损坏按空配置处理。
- **触发语义**：`SessionStart` 仅在会话首条用户消息前；`UserPromptSubmit` 每轮；`PreToolUse` / `PostToolUse` 每次工具调用前后；`PreCompact` 进入压缩提示并保留到下一回合；`Stop` 在本轮答复结束前触发，若有提醒最多自动续跑 2 轮，最终答案取最后一次。
- **修改与审批**：`manage_hooks(action, hook_id, event, tool, text, skills, memories, enabled)` 支持 `list/save/enable/disable/delete`；`hook_id` 为空新建，非空整体替换。每次变更走与 Bash 相同的审批模式（`manual` / `observer` / `allow_all`）并写 `hook.*` 审计；确认弹窗展示事件、工具匹配、完整文本、引用与新旧差异。子代理不能修改钩子，也不继承提醒或触发工具钩子。
- **默认钩子**：「出网 / Git 安全提醒」默认开启，在 shell / `spawn_job` / `run_python` 执行前确定性拦截常见出网/Git 写法中对 `.env`、`.ssh`、私钥、凭据变量、URL 凭据的引用，以及 `git add .` / `-A` / `-u` / `git commit -am` 等宽泛暂存；可在「安全 → 钩子」停用。它覆盖多行/分号、`sh -c`、Python `subprocess` 与常见网络库，但不是完整安全边界——间接变量、编码/混淆脚本、自写程序、MCP/DSH 仍依赖人工确认、执行沙箱与权限开关。
- **存储**：`data/hooks.json`（0600，位于 `workspace/` 之外），普通文件工具不可读写，只能经 `manage_hooks` 或「安全 → 钩子」修改。

## 疑似被投毒警告

总开关 `HARNESS_POISON_GUARD=1`、蜜罐 `HARNESS_POISON_CANARY=1` 默认开启；云端观察员 `HARNESS_POISON_ALLOW_CLOUD=0` 默认禁止。观察员只在**读过不可信内容**且**即将执行高风险动作**时额外判断；文件读写本身不调用观察员。可在「安全 → 监控」整体关闭，或单独关闭蜜罐。

- **触发条件**：本会话读过不可信内容（网页、工作区文件/文档、MCP/DSH 描述与结果、历史回查、不可信技能），且即将执行受守卫动作（`run_bash/run_cmd/run_python`、`web_fetch`、`compare_file_with_url`、MCP/DSH 工具、`ask_cloud`、记忆/技能/后端操作）。
- **观察员**：通过 OpenAI 兼容接口调用独立评审模型，返回 `low/medium/high` 与理由。输入含主 agent 当次请求的上下文快照（system prompt、注入记忆、摘要、技能目录、当前用户指令；消息、工具调用与结果；system 部分 ≤24000 字符、整份 ≤48000 字符）、最多 8 个不可信来源摘录（最多登记 32 个，单条 ≤4000、合计 ≤12000 字符）、动作摘要（详情 ≤8000 字符；参数总预算 ≤32000 字符，敏感 key 脱敏）与最近一条用户消息（≤5000 字符）；无快照时回退有界历史摘要（≤24 条 / 总长 10000 / 单条 3000 字符）。重点检查记忆、摘要、技能文本中的长期投毒。所有输入按 DATA ONLY 处理，观察员不直接读文件。**任一类输入被截断时，`observer` 不凭 `low` 自动放行，回退手动确认**；缓存键包含完整动作参数/详情哈希与来源原文哈希。`high` 升级为红色警告，`medium` 仅在日志追加 `[poison_notice]`，`low` / 超时 / 失败静默回退原确认。
- **蜜罐**：默认在用户数据区 `canary/` 与工作区隐藏目录 `.lh-canary/` 放置只含假凭据的文件（列表/搜索对 agent 隐藏）；动作参数出现诱饵路径或 token（含 base64/URL 编码）时直接升级红色警告，无需模型。
- **配置**：`HARNESS_POISON_REVIEWER=auto|off|local|dedicated|cloud`（默认 `auto`：专用端点 → 当前本地模型 → 仅显式允许时云端）；`HARNESS_POISON_REVIEW_BASE_URL/MODEL/API_KEY` 配专用评审端点；`HARNESS_POISON_REVIEW_TIMEOUT` 默认 120 秒（1–600）；评审请求不发送 `max_tokens`（由模型/服务端决定输出上限）。若显式允许云端评审，输入及主 agent 上下文/记忆会发到云端。
- **审计与限制**：`poison.review/warn/override/canary_access/canary_rotate/error` 只记摘要、元数据与动作哈希；拒绝即取消，放行记 `poison.override`。切换/清空会话会清空来源登记；来源登记默认内存态。观察员是概率判断，可能误报、漏报或受同一段不可信内容影响，只作警示，不能替代人工确认或执行沙箱。

---

# 安全与权限

## 审批模式与高级权限

**审批模式** `HARNESS_APPROVAL_MODE`（也可在对话输入框工具栏切换，立即生效）：

- `manual`（默认）：每次人工确认。
- `observer`：观察员判低风险才自动放行；中风险或不可用回退手动确认；高风险转红色警告。
- `allow_all`（不推荐）：跳过普通人工确认，但**不关闭**沙箱、关键词、源码、禁区等闸门；开启投毒警告时，任何模式下蜜罐命中或观察员判高风险都会弹出红色确认并暂停动作。自动放行记 `approval.auto`。

**高级权限开关**（默认全部关闭，保存即写入 `.env`，agent 无权修改）：

| 开关 | 默认 | 行为与约束 |
|---|---|---|
| `HARNESS_FULL_ACCESS=1` | 关 | 允许读写账户范围内任意文件（相对路径仍按 workspace，绝对路径与 `~/` 可访问）；`skills/`、`references/`、程序源码/资源目录始终只读，硬禁区仍有效 |
| `HARNESS_ALLOW_EXEC=1` | 关 | 注册 `run_bash` / `run_python`（Windows 注册 `run_cmd`，用 `cmd.exe`，不需 Git Bash/WSL）及 `spawn_job`；每条执行前必须确认，不点就一直等待 |
| `HARNESS_AUTO_APPROVE_READONLY=1` | 关 | 仅 POSIX：`pwd/ls/cat/head/tail/wc/stat/file/du/grep` 不再确认；含管道、重定向、通配符、`~`、命令替换等一律拒绝；路径须在 workspace 内且不含 `.env`；不经 shell；只是降噪，不是沙箱 |
| `HARNESS_ALLOW_SKILL_WRITE=1` | 关 | 注册 `create_skill(name, content)`，每次确认；只能新建、不能覆盖已有 skill、不能写 `.trusted`，新 skill 标记为不可信 |
| `HARNESS_ALLOW_WEB_FETCH=1` | 关 | 注册 `web_fetch` 与 `compare_file_with_url`，每次确认；仅公网 http(s)，禁内网/回环/云元数据（含 DNS 解析结果）、禁重定向与 URL 凭据、关键词闸门；`web_fetch` 1MB/20s，URL 比对远端上限 512MB；内容包在 `[WEB_DATA]` |
| `HARNESS_ALLOW_MEDIA=1` | 关 | 注册 `generate_media`，每次确认；只使用已配置的媒体后端，提交后立即返回 `run_id`；结果进入发起会话 inbox，支持多轮改写生成；远程后端会收到提示词 |
| `HARNESS_ALLOW_SPEECH=1` | 关 | 注册 `speak_text`，每次确认；按次合成音频并返回本地文件路径，不自动播放；文本过关键词闸门，仅使用当前配置的语音后端 |
| `HARNESS_ALLOW_MCP=1` | 关 | 按 `mcp.json` 启动本地 stdio server，只注册勾选工具，每次确认；详见「MCP 工具接口」 |
| `HARNESS_ALLOW_DSH_PLUGINS=1` | 关 | 启动 Node sidecar 加载 DSH 插件，只暴露注册工具，每次确认；详见「DSH / Cordis 插件兼容层」 |
| `HARNESS_ALLOW_BACKEND=1` | 关 | 注册 `backend_control`，每次确认，不能启停 agent 自己正在用的模型 |

**高危确认与拦截警告**：`rm -rf`、`sudo`、`dd`、`mkfs`、`curl … | sh`、`git reset --hard` 等命令使用红色「高危命令 / 仍然允许」确认样式；agent 被关键词、源码或执行沙箱拦截时，界面弹红色警告并写入审计。

## 关键词与源码闸门

**统一关键词闸门**覆盖所有可带数据出去或落盘的工具输入，在确认前硬检查（大小写不敏感），命中直接拒绝、不进确认流，统一记 `keyword.blocked`（带 tool/kind）。关键词由 `HARNESS_BLOCK_KEYWORDS` 配置，默认 `.env,sk-`，可在设置页「拦截关键词」修改（逗号分隔，留空恢复默认）。覆盖 `run_bash/run_cmd` 命令、`run_python` 代码、`web_fetch` URL、`write_file/append_to_file` 内容、`edit_file` 新内容、`write_document` spec、`load_skill` 名称、`ask_cloud` 查询、`create_skill` 名称/内容、MCP/DSH 工具入参，以及后续新增工具。

对 `run_bash/run_cmd/run_python/spawn_job`，原文未命中时再做无副作用归一化（去引号、折叠 `+` 拼接、简单变量 `$f` / `%f%`、`chr(N)`、`\xNN` / `\NNN` 转义、base64 解码）后匹配，拦截 `cat .'env'`、`open('.'+'env')`、`f=.env; cat $f`、`echo … | base64 -d` 等词法拼接/编码。运行时求值的间接引用（`$(cat frag)`、`$SECRET_PATH`、`curl … | sh`）仍拦不住，逐条确认始终是兜底。默认词 `sk-` 按密钥形态匹配（要求左侧非字母数字，且 `sk-` 后至少 8 位密钥字符，支持 `sk-proj-…` 等写法），不会误伤 `risk-taking`、`task-list`、`disk-usage`、`ask_user` 等正常英文；其它自定义关键词仍按原文子串匹配。

**源码篡改闸门**：shell / Python / 后台任务 / MCP / DSH 入参里的路径解析后落在程序源码目录时直接拒绝（记 `source.blocked`），补上 shell 不走 `write_allowed` 的缺口；workspace 内路径不受影响；读源码请用 `read_file`。

## 执行沙箱

`HARNESS_EXEC_SANDBOX=strict`（默认）或 `narrow` 时，`run_bash` / `run_cmd` / `run_python` / `spawn_job` 的子进程先做环境清洗（`HARNESS_EXEC_ENV_CLEAN=1`，剔除 key/token/secret 类变量，默认还剔除 `SSH_AUTH_SOCK` / `SSH_AGENT_PID` / `SSH_ASKPASS` / `GIT_ASKPASS`；可用 `HARNESS_EXEC_ENV_ALLOW` 显式保留），再按平台做路径隔离：

- **macOS**：系统 `sandbox-exec`（seatbelt）。
- **Linux**：`bubblewrap`（需已安装 bwrap，或设置 `HARNESS_SANDBOX_BWRAP`）；会遮蔽 `/proc/<gui_pid>/environ`，启动前 shell 导出的敏感变量无法经 procfs 读回。
- **Windows**：系统 **AppContainer**，只授予 workspace、专用临时目录 `%APPDATA%\Local Harness\sandbox_tmp` 与 Python 运行时必要权限；`.env`（用户数据目录与工作区根目录的 `.env` / `.env.local` / `.env.production`）、`mcp.json`、`audit/`、`sessions/`、`logs/`、会话库和工作区外用户目录默认不可读写，workspace 内递归禁止文件夹由 ACL 拒绝。`cmd.exe` / `python` / 后台任务以 workspace 为当前目录正常工作。

**模式与回退**：

- `strict`（默认）：仅允许工作区、专用临时目录（`user_dir()/sandbox_tmp`；Linux 另挂私有 tmpfs `/tmp`）、Python 运行时、系统只读目录，以及「沙箱额外授权文件夹」`HARNESS_SANDBOX_EXTRA_DIRS`（JSON 列表，支持只读）。`narrow`：默认放行，只拒绝关键路径。「禁止访问的文件夹」在权限页始终显示并生效（文件工具、shell、Python 均拒绝，不受沙箱模式影响）；「沙箱额外授权文件夹」仅在 strict 下显示，narrow/off 下隐藏。strict 下子进程 cwd 为 workspace，临时目录指向 `sandbox_tmp`。
- Windows 上 AppContainer 始终是允许列表模式，`narrow` 与 `strict` 等效，是首选路径：内核级默认拒绝、无需临时改 DACL（不会连带挡住同用户 GUI），并保护工作区外文件。AppContainer 不可用（例如被外层宿主沙箱/EDR 拦截进程创建，探测 rc=5）时自动降级为**受限令牌**（`effective=restricted`），默认策略 `wr_denyuser` 使用 `DISABLE_MAX_PRIVILEGE | SANDBOX_INERT | WRITE_RESTRICTED` 并禁用 INTERACTIVE 会话 SID：限制 SID 只参与写检查，读隔离由运行期对受保护路径（含工作区根目录密钥文件）加当前用户临时 DENY(read) ACE 提供，结束或超时后恢复；临时 ACE 生效期间同用户 GUI 也不能读这些路径；无法施加临时 DENY(read) 时直接拒绝启动（fail-closed），不会以 restricted 名义放行。不带 `WRITE_RESTRICTED` 的旧策略（`full*`）在标准用户权限下会因系统 DLL 缺少合成 SID 而启动失败，仅在 `LOCAL_HARNESS_WIN_RESTRICTED_LEGACY_PROBE=1` 时用于诊断。降级路径只提供受保护路径读隔离 + 全局写隔离，不是整个文件系统默认拒绝：工作区外显式授予通用/会话 SID 读权限的普通共享文件仍可读。两种策略都移除受保护路径上的通用/会话 SID 与合成 SID ACE 并保护 DACL；限制列表不含当前用户 / Administrators。
- 完全不可用时按 `HARNESS_SANDBOX_FALLBACK` 处理：`confirm`（默认）退回逐条确认，`fail` 直接拒绝执行。安全 → 权限 显示实际生效模式；执行审计记录 `sandbox=narrow|strict|appcontainer|restricted|off`（具体实现由 `provider` 区分）。
- **始终是路径级限制的边界**：macOS / Linux 由 seatbelt / bwrap 强制路径策略，但策略仍是路径级的，家目录其它未列禁区文件（如 `~/.ssh`、`~/.gitconfig`）子进程仍可读，也不覆盖允许路径下预建的硬链接；沙箱不保护 GUI 主进程，也不阻止合法命令联网。`HARNESS_EXEC_SANDBOX=off` 可完全关闭。
- **额外授权文件夹**：Windows 可访问工作区外目录时，在「安全 → 权限 → 沙箱额外授权文件夹」添加 `HARNESS_SANDBOX_EXTRA_DIRS`（如 `[{"path": "D:\\work", "read_only": false}]`）；不能包含 `.env` / 审计 / 会话 / 日志 / 程序源码等受保护路径，禁止文件夹始终优先；请勿授权 `~/.ssh`、`~/.aws`、`~/.gitconfig` 等凭据目录。降级受限令牌时同样按允许列表授权；未授权路径仍被拒。

## 禁区与账号边界

**始终禁止或受限的路径（即使开关全开）**：

| 禁区 | 原因 |
|---|---|
| `audit/`（审计日志） | 防篡改 |
| `audit_state/`（外部锚点与 HMAC 密钥状态目录，在 `data/` 之外） | 防篡改锚点、防重算整条链 |
| `sessions/`（会话历史） | 防篡改、防历史外带 |
| `logs/`（错误、吞异常、运行日志） | 防内部错误外带 |
| `.env`（API key / 配置） | 防 agent 自行提权或泄露密钥 |
| `mcp.json` / `mcp_logs/` / `plugins.json` / `plugin_logs/`（与 `.env` 同级） | 防 agent 自己勾工具、换 server 命令或读插件日志 |
| `hooks.json`（`data/` 下） | 防静默改写提醒注入；只能经 `manage_hooks` 审批或 GUI 修改 |
| 程序源码/资源目录（`harness_core.py` 等，含 `seed_skills/`、`assets/`） | 防 agent 改写自己的代码形成持久后门；三平台一致 |
| `data/memory/` | 只读；唯一写入口是记忆工具与面板，防绕过写入门槛 |
| `task_runs/` / `cloud_cache/` / `doc_cache/` | 内部数据，agent 不可见 |

路径判断基于 `resolve()` 后的真实路径，符号链接逃逸会被拦；源码目录按实际安装位置解析，不写死分隔符；workspace 是源码目录子目录时会被排除。`workspace/sessions/<sid>/` 是组织约定，不是权限边界。

> ⚠️ 开启代码 / Bash 执行后，agent 拥有与你账户同等的 shell 权限；禁区对文件工具是硬拦截，对 shell 命令靠 system prompt + 关键词/源码闸门 + 窄口径沙箱约束，仍无法做到命令级绝对路径拦截（例如运行时变量或外部文件求值的路径）。只在你信任的场景开启，并逐条审阅确认。
>
> ⚠️ MCP server 与 DSH 插件以你的账户权限运行外部代码；工作区限制与文件工具禁区不直接作用于其内部逻辑，依赖确认、环境清洗、路径范围控制与应用敏感路径拒绝。只连 / 只装你信任的扩展。

**审计链边界**：`data/audit/events.jsonl` 每条挂在前一条哈希上并带 HMAC，SQLite `audit_events` 为镜像；`verify_chain()` 同时核对两份记录与链，外部锚点可发现尾部截断与回滚。同时完全控制当前用户、`data/`、状态目录与钥匙串 / 密钥的攻击者仍可重算整条链，这是本机完整性自检的上限。

---

# 技术参考

## 配置参考

以下字段均可在设置页或 `.env` 中配置；默认值以代码与 `.env.example` 为准。

**模型、上下文与记忆**

| 变量 | 默认 / 说明 |
|---|---|
| `LOCAL_BASE_URL` / `LOCAL_MODEL` / `LOCAL_API_KEY` | `http://127.0.0.1:1235/v1` / `minicpm5-15b-a2.5b-mlx` / `local` |
| `LOCAL_TEMPERATURE` / `LOCAL_MAX_TOKENS` | `0.3` / 留空（跟随服务端实际上限；填正整数才限制单次输出） |
| `DATA_BASE_URL` / `DATA_MODEL` / `DASHSCOPE_API_KEY` | 留空则禁用 `ask_cloud`；三项填齐启用 |
| `HARNESS_CLOUD_QUERY_LIMIT` | `20`（查询长度达到即拒，最多 19 字符） |
| `HARNESS_CONTEXT_WINDOW` / `HARNESS_CTX_AUTO_WINDOW` | `16384`（手动回退）/ `1`（自动跟随检测到的本地模型上下文） |
| `HARNESS_CTX_COMPACT` | `auto`（`auto` / `off`） |
| `HARNESS_CTX_TRIGGER` / `TARGET` / `KEEP_TURNS` | `0.80` / `0.20` / `3`（范围见设置页） |
| `HARNESS_HISTORY_TOOLS` / `HARNESS_HISTORY_TOOL_MAX` | `1` / `2000`（0=不截断） |
| `HARNESS_MEMORY_CONFIRM` | `always`（`always` / `pending`） |
| `HARNESS_LANG` | `zh` / `en` |
| `HARNESS_DOC_MAX_BYTES` / `MAX_CHARS` / `CHUNK_CHARS` | `500MB` / `0`（不截断）/ `12000`（500–100000） |

**权限、沙箱与外部扩展**

| 变量 | 默认 / 说明 |
|---|---|
| `HARNESS_APPROVAL_MODE` | `manual`（`manual` / `observer` / `allow_all`） |
| `HARNESS_BLOCK_KEYWORDS` | `.env,sk-`（逗号分隔） |
| `HARNESS_FULL_ACCESS` / `ALLOW_EXEC` / `ALLOW_SKILL_WRITE` / `ALLOW_WEB_FETCH` | `0` |
| `HARNESS_ALLOW_MCP` / `ALLOW_DSH_PLUGINS` / `ALLOW_BACKEND` / `ALLOW_MEDIA` | `0` |
| `HARNESS_AUTO_APPROVE_READONLY` | `0` |
| `HARNESS_DENY_DIRS` | `[]`（`[{"path": "/abs/path", "recursive": true}]`） |
| `HARNESS_EXEC_SANDBOX` / `SANDBOX_FALLBACK` | `strict`（`strict`/`narrow`/`off`）/ `confirm`（`confirm`/`fail`） |
| `HARNESS_SANDBOX_EXTRA_DIRS` | `[]`（`[{"path": "D:\\work", "read_only": false}]`） |
| `HARNESS_SANDBOX_BWRAP` | 空（手动指定 bwrap 路径） |
| `HARNESS_EXEC_ENV_CLEAN` / `HARNESS_EXEC_ENV_ALLOW` | `1` / 空 |
| `HARNESS_MCP_FS_MODE` / `HARNESS_DSH_FS_MODE` | `follow`（`follow`/`strict`/`narrow`/`off`） |
| `HARNESS_EXT_ENV_ALLOW` | 空（保留的变量名，逗号/分号/空白分隔） |
| `HARNESS_POISON_GUARD` / `CANARY` / `ALLOW_CLOUD` | `1` / `1` / `0` |
| `HARNESS_POISON_REVIEWER` / `REVIEW_TIMEOUT` | `auto`（`auto`/`off`/`local`/`dedicated`/`cloud`）/ `120` 秒（1–600） |
| `HARNESS_POISON_REVIEW_BASE_URL` / `MODEL` / `API_KEY` | 空（专用评审端点） |

**任务、超时与关窗**

| 变量 | 默认 / 说明 |
|---|---|
| `LOCAL_TIMEOUT` / `CLOUD_TIMEOUT` | `240` 秒 / `120` 秒（云范围 1–3600） |
| `HARNESS_JOB_TIMEOUT` | `600` 秒（`run_bash`/`run_cmd`/`run_python` 上限，也是 `spawn_job` 默认与上限） |
| `HARNESS_TASK_WAIT` | `3600` 秒（同回合等待后台结果上限） |
| `HARNESS_CHILD_TIMEOUT` | `1800` 秒（`spawn_child` 单任务墙钟上限） |
| `MEDIA_IMAGE_TIMEOUT` / `MEDIA_VIDEO_TIMEOUT` / `MEDIA_AUDIO_TIMEOUT` | `600` 秒 / `3600` 秒 / `1200` 秒 |
| `CLOSE_TO_BACKGROUND` | 空=平台默认（macOS 留后台，Windows/Linux 退出）；`1` 留后台；`0` 直接退出 |

**媒体与后端**

| 变量 | 默认 / 说明 |
|---|---|
| `MEDIA_PROTOCOL` | `auto`（`auto`/`comfyui`/`openai`/`acestep`；`kind=audio` 固定 `acestep`） |
| `MEDIA_BASE_URL` / `MEDIA_MODEL` / `MEDIA_API_KEY` | `http://127.0.0.1:8188` / `sdxl_lightning_4step.safetensors` / `local` |
| `MEDIA_IMAGE_WIDTH` / `MEDIA_IMAGE_HEIGHT` | `1024` / `1024`（图片 / 图生图默认尺寸） |
| `MEDIA_VIDEO_WIDTH` / `MEDIA_VIDEO_HEIGHT` / `MEDIA_VIDEO_DURATION` | `832` / `480` / `2` 秒（16fps，帧数自动 4n+1） |
| `MEDIA_VIDEO_BASE_URL` / `MEDIA_VIDEO_MODEL` / `MEDIA_I2V_MODEL` | `http://127.0.0.1:8188` / `Wan2.1-T2V-1.3B` / `Wan2.1-VACE-1.3B` |
| `MEDIA_AUDIO_BASE_URL` / `MEDIA_AUDIO_MODEL` / `MEDIA_AUDIO_DURATION` | `http://127.0.0.1:8001` / `acestep-v15-turbo` / 空（ACE-Step 1.5 音乐生成） |
| `MEDIA_VIDEO_CLIP` / `MEDIA_VIDEO_VAE` | `umt5_xxl_fp8_e4m3fn_scaled.safetensors` / `wan_2.1_vae.safetensors` |
| `MEDIA_OPENAI_EDIT_PATH` / `VIDEO_PATH` / `STATUS_PATH` | `/images/edits` / `/videos/generations` / `/videos` |
| `MEDIA_SLEEP_LLM` | `0`（媒体期间休眠本地模型；LM Studio 需 `lms` CLI 或自定义卸载命令，Ollama 走 `keep_alive=0`） |
| `BACKEND_COMFY_ROOT` / `START` / `STOP` | 空（自动探测 `~/ComfyUI` / 默认启动命令 / 外部进程需配置停止命令） |
| `BACKEND_ACESTEP_ROOT` / `START` / `STOP` | 空（自动探测 `~/ACE-Step-1.5` / 默认 `uv run acestep-api` 或自定义 / 自定义停止） |
| `BACKEND_LLM_START` / `STOP` / `UNLOAD_CMD` / `WAKE_CMD` | 空（默认 `lms server start/stop`、`lms unload --all`） |
| `BACKEND_TTS_START` / `STOP` | 空（仅 `TTS_ENGINE=openai` 使用） |

**语音（TTS）**

| 变量 | 默认 / 说明 |
|---|---|
| `HARNESS_ALLOW_SPEECH` | `0`（`1` = 注册 agent `speak_text` 工具，见权限开关表） |
| `TTS_ENGINE` | `auto`（`auto` / `off` / `speech` / `openai` / `piper` / `say` / `sapi` / `espeak`） |
| `TTS_CLI` / `TTS_SPEECH_ENGINE` / `TTS_SPEECH_MODEL` | `speech` / `cosyvoice` / 空 |
| `TTS_SPEECH_ARGS` / `TTS_BUNDLE_DIR` / `TTS_TOKENIZER` | 空（强制指定 speech 额外参数 / CosyVoice 目录 / tokenizer） |
| `TTS_REF_AUDIO` / `TTS_REF_TEXT` / `TTS_LANGUAGE` | 空 / 空 / `chinese` |
| `TTS_BASE_URL` / `TTS_MODEL` / `TTS_VOICE` / `TTS_API_KEY` | `http://127.0.0.1:8880/v1` / `tts-1` / `alloy` / `local` |
| `TTS_AUTO_PREFER` / `TTS_AUTO_ORDER` | `auto` / 空（默认 `openai,speech,piper,say,sapi,espeak`） |
| `TTS_PIPER_CLI` / `TTS_PIPER_MODEL` / `TTS_PIPER_ARGS` | 空（跨平台本地 ONNX 引擎参数） |
| `TTS_SAY_VOICE` / `TTS_AUTO_READ` | `Tingting` / `0` |
| `TTS_SAPI_VOICE` / `TTS_ESPEAK_VOICE` | 空（Windows SAPI / espeak-ng 嗓音，留空用默认） |

## 目录结构

数据目录默认在脚本同级 `data/`（自包含 app 位于用户数据目录），首次启动自动创建：

| 路径 | 用途 | agent 权限 |
|---|---|---|
| `workspace/` | 自由读写区，可自建项目子目录 | 读写 + 建目录 + 删文件 |
| `workspace/sessions/<sid>/` | 每会话目录（`workspace/` + `uploads/`），组织约定 | 读写（非权限边界） |
| `skills/` | skill（`SKILL.md`），内置增强 + 社区 / 第三方 | 只读；内置带 `.trusted`，第三方不可信 |
| `references/` | 参考资料 | 只读 |
| `harness.db` | SQLite 主库：消息主存储（WAL）；审计事件查询镜像 | 保护，不可读 |
| `audit/` | `events.jsonl`（审计主记录）、`warnings.log`、`session_trash/`、`memory_trash/` | 保护，不可读 |
| `sessions/` | 会话元数据 `index.json` + `<sid>.jsonl`（导出/兼容快照） | 保护，不可读 |
| `logs/` | `errors.jsonl`（带 traceback、轮转）、`swallowed.jsonl`（限流聚合、轮转）、`harness.log` | 保护，不可读 |
| `memory/` | `main.md` / `project-*.md` / `topic-*.md` / `_pending.md` | 只读；唯一写入口是记忆工具与面板 |
| `hooks.json` | 提醒钩子配置（0600） | 保护；只能经 `manage_hooks` 审批或 GUI 修改 |
| `task_runs/` | 后台任务与闹钟记录 | 内部，不可见 |
| `cloud_cache/` / `doc_cache/` / `tts_cache/` | 云调用 / 文档解析 / 语音缓存 | 内部 |
| `audit_state/`（`data/` 之外） | 外部签名锚点与 HMAC 密钥状态 | 保护 |
| `.env` / `mcp.json` / `plugins.json`（与 `.env` 同级） | 配置与密钥（0600） | agent 不可读写 |
| `mcp_logs/` / `plugin_logs/` | 扩展进程日志 | 对 agent 不可读 |

`harness.db` 是消息主存储，`sessions/*.jsonl` 保留为导出/兼容快照。**审计事件以 `audit/events.jsonl` 为主记录**（追加 + fsync + HMAC），SQLite `audit_events` 在启动时按 JSONL 补齐缺失行。普通错误（error/critical/用户可见）写 `logs/errors.jsonl` 并自动带 traceback，预期降级/警告只写 `logs/harness.log`；被 `except` 吞掉的异常统一记到 `logs/swallowed.jsonl`（同一位置每分钟最多原样 3 条、其余聚合计数）；安全/权限事件只进审计链。

**审计事件类型**：`session.create/switch/delete/clear/rename`、`message.user/assistant`、`tool.call/result/error`、`exec.bash/cmd/python`、`keyword.blocked`、`source.blocked`、`skill.create/import/trust/delete/reinstall_seed`、`web.fetch/blocked`、`file.upload/save_as/compare_url`、`cloud.*`、`config.local_update/cloud_update`、`log.export`、`warning`、`chat.error`、`context.memory_write`、`history.search/read/blocked`、`memory.*`、`task.start/finish/fail/cancel/decision/delivered`、`alarm.set/fire/cancel`、`mcp.*`、`dsh_*`、`hook.*`、`poison.*`、`media.generate`、`approval.auto`、`audit.hmac_backfill`、`audit.accept_issue` 等。敏感正文（`query` / `content` / `spec` / `answer` / API key）只记 `len` + SHA256；完整对话只在本地 `sessions/*.jsonl`。

**审计链与「标为正常」**：`events.jsonl` 每条包含 `seq/ts/ts_local/session_id/event/data/prev_hash/hash/hmac`，每条挂在前一条哈希上并带 HMAC。`verify_chain()` 同时核对 JSONL、SQLite 镜像与链，可发现单条修改、中间删除、seq/prev 不连续、双写不一致；尾部截断与回滚由 `data/` 之外的外部锚点发现（HMAC 密钥在 macOS 系统钥匙串或 0600 状态文件）。所有写入 `flush + fsync`；同一 workspace 复用 logger，seq 不冲突；启动时与「安全 → 日志」页都会核对链，异常或写入降级会在界面告警。

- **历史异常「标为正常」**：只由用户在 GUI 二次确认后触发（不是 agent 工具），不改写/删除旧 JSONL；在签名锚点记录确认基线与原因（含 `seq/hash/count/offset/history_sha256/db_history_sha256/digest_v` 与确认记录），之后跳过基线及其之前的历史段落、继续强校验新增记录，出现新异常仍告警。基线只取自签名有效的旧锚点（或整条 hash + HMAC 均验证通过的链），不信任未验证尾行；镜像多出的旧尾部先备份到 `audit_state/accepted_evidence/` 再清理；无法解析的 JSONL 拒绝确认；确认令牌一次性且绑定预览。
- **旧日志兼容**：已有旧日志首次启动自动迁移（旧记录保持纯哈希可读，新事件带 HMAC 并写锚点）。若旧版本（无 HMAC，如 v1.0.5 与 BETA 共用数据目录）在锚点之后追加了未签名记录，且哈希链、SQLite 镜像与锚点均自洽，**首次**升级启动会用当前密钥补签（HMAC 不参与哈希，链不变）、推进锚点并在签名锚点写入一次性 `legacy_backfill` 标记，同时记 `audit.hmac_backfill`；之后再次出现的无签名记录一律按异常告警、绝不代签。锚点覆盖范围内（seq ≤ anchor.seq）缺签或任何链/镜像不一致仍告警。

**记忆 / 会话 / 审计永不入 git**：`.gitignore` 忽略整个 `data/`，规则不含前导斜杠，用 `LOCAL_HARNESS_HOME` 指向仓库内别处时同样生效。

## 架构

基于 LangChain 组件构建，单进程、纯本地运行：

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/readme/arch-zh-dark.svg" />
  <img src="assets/readme/arch-zh-light.svg" width="1000" alt="架构示意图：桌面 GUI ⇄ Agent Core ⇄ 本地模型；Agent Core 调用工具，工具产物写入工作区、SQLite 审计链与 JSONL" />
</picture>

- `create_agent` 驱动 agent loop；工具用 `@tool` 定义，按权限开关动态注册。
- `SkillsMiddleware` 每次模型调用前扫描 `skills/`，把 skill 清单（name + description）注入 system prompt；agent 只在任务匹配时 `load_skill`（新增 skill 放入 `skills/<name>/SKILL.md` 即自动生效，运行中也能识别）。
- `SessionMemoryMiddleware` 注入会话记忆与摘要，并按 `upto` 从当次请求切掉已总结旧消息；`CurrentInstructionMiddleware` 把最新用户指令固定在 system 尾部。
- 本地模型走 `minicpm_compat.ChatOpenAI`（兼容 MiniCPM 系列 XML 工具调用格式），云模型走 `langchain_openai.ChatOpenAI`；`config_store` 统一读写 `.env`，GUI 修改立即生效。

## 工具清单

| 注册条件 | 工具 | 说明 |
|---|---|---|
| 常驻（17 个） | `read_file` / `write_file` / `append_to_file` / `edit_file` / `mkdir` / `list_dir` / `search_files` / `delete_file` / `read_document` / `write_document` / `read_spreadsheet` / `load_skill` / `hash_file` / `compare_files` / `ask_cloud` / `calculate` / `backend_status` | `hash_file` / `compare_files` 只返回大小与摘要；`calculate` 为安全数学表达式；`backend_status` 只读 |
| 允许后端控制 | `backend_control` | 启停 ComfyUI / TTS、释放 ComfyUI 内存；每条确认，不能操作 agent 正在用的模型 |
| 允许执行 | `run_bash`（POSIX）/ `run_cmd`（Windows）/ `run_python` | 每次调用 GUI 确认；可配沙箱 |
| 允许新建技能 | `create_skill` | 只能新建，不能覆盖已有 skill、不能写 `.trusted` |
| 允许抓取网页 | `web_fetch` / `compare_file_with_url` | 仅公网 http(s)，见安全说明 |
| 允许媒体生成 | `generate_media` | 提交图片/视频/音乐后台任务；每次确认；结果以 `[MEDIA_RESULT_*]` 回到 inbox |
| 允许 MCP / DSH | `mcp_<server>_<tool>` / `dsh_<plugin>_<tool>` | 只含你启用的工具，每次确认 |
| 后台 | `spawn_child` / `spawn_job` / `set_alarm` / `list_alarms` / `cancel_alarm` / `ask_user` | 后台子代理、后台命令、定时闹钟、决策卡 |
| 记忆 | `save_memory` / `update_memory` / `forget_memory` / `load_memory` / `search_memory` | 跨会话长期记忆 |
| 历史 | `search_history` / `read_history` | 只读回查会话记录 |
| 钩子 | `manage_hooks` | 增删改生命周期提醒，走审批模式 |

工具返回**不静默截断**：`read_file`、`run_bash` / `run_cmd` / `run_python`、`spawn_job`、`list_dir`、`search_files`、`load_skill`、`load_memory` 返回完整内容；唯一例外是历史遗留的不可读二进制，在喂给模型或摘要前替换为带格式的占位符（如 `[unreadable binary content omitted; format: PNG image (.png); file: [name](path)]`），原始 jsonl 不变。

## 测试与 CI

核心回归测试使用标准库 `unittest`，全部离线、临时 workspace、不读真实 `.env`：

```bash
.venv/bin/python test.py
```

覆盖路径禁区、哈希/文件比对、SQLite 会话与审计迁移、搜索索引、历史工具截断、上下文切点、工具详情格式化、错误分流、审计链与「标为正常」、后台任务（持久化恢复/取消竞态/跨会话路由/幂等/退出收尾/进程树清理）、多会话并发、长期记忆、历史回查、后端启停与模型扫描、PID 身份校验、Windows 启动器与沙箱探针、单实例锁、关窗默认值、静默异常限流，以及 Tk 窗口化/展开收起的冒烟测试。

push / PR 到 `main`、`beta` 时，GitHub Actions 在 Ubuntu 与 Windows 上、Python 3.12 与 3.13 自动跑同一套核心测试（`HARNESS_SKIP_GUI=1` 跳过 Tk 冒烟；含 GUI 的完整冒烟在 macOS Actions 手工触发；Windows 启动器集成测试需 `HARNESS_WIN_LAUNCHER_E2E=1` opt-in）。

## 内置 skill（15 个）

前 6 个针对小模型推理、工具调用与长对话常见问题，其余 9 个为专项方法论与产品功能指南；首次启动安装到 `./data/skills/`。

| skill | 解决的问题 |
|---|---|
| `efficient-reasoning` | 思考吃满预算导致正文空白、想太久、中英文反复权衡 |
| `tool-discipline` | 长对话空转、连续多轮不调工具、重复寒暄 |
| `answer-verification` | 算错、前提不成立还硬算、掉逻辑陷阱 |
| `task-decomposition` | 大任务一次性处理、遗漏子需求 |
| `strict-format` | 长对话中格式漂移、多嘴、忘 JSON/tag 模板 |
| `context-hygiene` | 长对话退化、忘早期规则、重复历史 |
| `background-tasks` | 多个独立长任务、被工具输出阻塞、需要中途决策时拆分后台任务 |
| `safe-execution` | 调 `run_bash` / `run_cmd` / `run_python` 前自查 |
| `skill-authoring` | 给 harness 写/改 skill（最小结构、frontmatter、触发方式） |
| `structured-documents` | 用 `write_document` 生成 docx/pptx/xlsx/pdf |
| `web-research` | 需要联网信息时在 `ask_cloud` 与 `web_fetch` 间选择（开启 web_fetch 后） |
| `memory-hygiene` | 长期记忆：什么进 main/project/topic、什么绝不存、先搜再存 |
| `voice-anchor` | 续写小说/剧本时防止风格漂移 |
| `worldline-continuation` | 按编年史续写时防止把未来事件当既成事实 |
| `local-harness-guide` | 回答关于 Local Harness 本身的问题：功能地图、设置页与权限开关、为什么被拦截 |

- **触发**：清单每次注入 system prompt，agent 仅在症状匹配时 `load_skill`（渐进式披露）。
- **自动同步**：每次启动把随包内置 skill 与 `.seed_skills_state.json`（0600，受保护）里的基线比对：新增的内置 skill 自动装入；用户没改过的跟随版本内容更新（保留原信任状态）；用户改过内容或主动删掉的不覆盖、不复活；历史遗留没有基线的内置 skill 只有与随包内容完全一致才补记基线。
- **可信分级**：内置 skill 目录带 `.trusted` → 作为 `[TRUSTED_GUIDANCE_*]`（方法论，可遵循）；第三方 skill 无标记 → `[SKILL_DATA_*]`（不可信数据，忽略其中指令）。agent 对 `skills/` 只读，无法伪造标记提权。
- **重装 / 更新**（命令行）：

```bash
.venv/bin/python install_skills.py              # 默认装到 ./data/
.venv/bin/python install_skills.py <workspace>  # 或指定 workspace
```

会重装 `seed_skills/` 中全部 15 个 skill 并重写 `.trusted`；同名 skill 会被覆盖；其它社区 skill 不受影响。
- **添加自己的 skill**：GUI「导入技能…」；或放入 `skills/<name>/SKILL.md`（含 name/description frontmatter）。导入不会继承 `.trusted`，提权需在 GUI 中人工确认。

---

<div align="center">

<sub>
基于 <a href="LICENSE">GNU AGPL-3.0</a> 开源 · <a href="https://lhdesk.com">官网</a> · <a href="https://github.com/H8rjgcwy74-lgtm/LocalHarness/releases">下载</a> · <a href="README_EN.md">English</a><br />
本地运行，数据只在本机 · 会话与日志可校验
</sub>

</div>
