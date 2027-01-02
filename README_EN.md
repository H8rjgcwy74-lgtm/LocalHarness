<div align="center">
<p><img src="assets/logo.png" width="88" height="88" alt="Local Harness" /></p>
<h1>Local Harness</h1>
<p><strong>A local-first desktop agent: free read/write inside its workspace, data never leaves your machine, every session and log verifiable.</strong></p>
<p><a href="https://lhdesk.com">Website</a> · <a href="https://github.com/H8rjgcwy74-lgtm/LocalHarness/releases/latest">Download</a> · <a href="#user-guide">User guide</a> · <a href="#technical-reference">Technical reference</a> · <a href="README.md">中文</a></p>
<p><a href="https://github.com/H8rjgcwy74-lgtm/LocalHarness/actions/workflows/ci.yml"><img src="https://github.com/H8rjgcwy74-lgtm/LocalHarness/actions/workflows/ci.yml/badge.svg?branch=beta" height="20" alt="CI" /></a> <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue" height="20" alt="License" /></a> <a href="https://github.com/H8rjgcwy74-lgtm/LocalHarness/releases"><img src="https://img.shields.io/github/v/release/H8rjgcwy74-lgtm/LocalHarness?include_prereleases&amp;label=release" height="20" alt="Release" /></a> <a href="#quick-start"><img src="https://img.shields.io/badge/platform-macOS%20%7C%20Windows%20%7C%20Linux-lightgrey" height="20" alt="Platform" /></a></p>
<p><img src="assets/readme/hero-en.png" width="900" alt="Local Harness main window: session list and model status on the left, Chat / Tasks / Skills / Settings / Security tabs on the right" /></p>
<p><sub>Main window: sessions, model status and context usage on the left, five tabs on the right</sub></p>
</div>

> Cloud agents upload your files, chat history and keys. IDE agents lock you into a single editor. Chatbots cannot touch your disk at all.
>
> **Local Harness is the other path**: a single-window desktop app where the agent reads and writes files in your workspace, calls tools and produces office documents, and can run entirely on a local model. Channels, permissions and every tool call are recorded and verifiable after the fact. Data stays on your machine, and it works offline.

## At a glance

- **Local-first** — any OpenAI-compatible endpoint (LM Studio, Ollama, ...); a local model works fully offline. The cloud is used only for the optional `ask_cloud` search and remote services you configure yourself.
- **Free inside, clear boundaries** — file tools read and write freely inside the workspace; `.env`, audit, sessions, logs, memory and skills are protected; high-risk capabilities are off by default and confirmed per call.
- **Verifiable audit chain** — JSONL primary + SQLite mirror + HMAC; the anchor lives outside `data/`, so edits, deletions, mismatches, truncation and rollback are detectable. You can explicitly mark historical anomalies as accepted, while new records are still strictly verified.
- **Long chats that do not degrade** — timeline, long-term memory, summary and uncompressed tail work together; auto-compression at 80%, with the full record never edited or deleted and history still searchable.
- **Skill system** — 15 built-in skills (14 methodology + 1 product guide) loaded on demand; third-party skills are always treated as untrusted data.
- **Office documents** — read PDF / Word / PPT / Excel; write docx / pptx / xlsx / pdf; plus file hashing and URL comparison.
- **Background and media** — background sub-agents, background commands, alarms and concurrent sessions; optional image / video / music generation and multi-engine read-aloud, off by default and confirmed per call.
- **One-click start and updates** — automatic Python 3.13.15, dependencies and app shell; a self-contained `.app` on macOS; built-in update checks, rollback and junk cleanup.

## Who it is for

| Good fit | Not a fit |
|---|---|
| People who need the model and the data to stay on their machine | People who want zero setup and no local model |
| Anyone who wants the agent to touch local files and produce office documents | Teams that need cloud collaboration or a hosted service |
| Individuals and teams who care that actions are traceable and auditable | Scenarios needing absolute command-level isolation (`run_bash` is a real shell, not a complete sandbox) |
| People with small models like MiniCPM who want stable tool calling | People expecting a zero-config frontier-model experience |

## How it differs

| | Local Harness | Cloud agents | IDE agents |
|---|:---:|:---:|:---:|
| Model and data | **On your machine, fully offline** | Uploaded to a vendor | Local + vendor |
| File access | **The whole workspace** | Only what you paste | Only the open project |
| Auditable actions | **Hash chain, verifiable** | Usually not available | Partly |
| Outputs | **Documents / media / code** | Mostly text | Mostly code |
| Form factor | **Standalone desktop app** | Browser / account | Tied to one editor |

## Quick start

| OS | Launch (double-click preferred) | Install dependencies only |
|---|---|---|
| macOS | Double-click `start.command` | Double-click `bootstrap.command` |
| Linux | `./start.sh` | `python3 bootstrap.py` |
| Windows | Double-click `start.bat` | `py -3 bootstrap.py` |

1. **First launch**: checks that Python 3.12+ has venv/pip and tkinter, then prepares Python 3.13.15, dependencies, `.venv` and the 15 built-in skills automatically. Internet access is needed once; afterwards it works offline.
2. **Configure a model**: enter your local endpoint in Settings (default `127.0.0.1:1235/v1`); changes apply on save.
3. **Start working**: create a session and type a task; outputs go to `workspace/`, sessions and audit to `data/`.

On macOS, for a fully self-contained app that does not depend on this folder, double-click `build_app.command` (see "Launch it like an application → A").

> **Chinese font**: if no CJK font is found, the UI starts in English; use "Font" in the sidebar to download Noto Sans CJK SC (~16 MB, SIL OFL 1.1) into your user font directory. Restart to apply the Chinese UI.

## Security model

By default there is exactly one outbound tool channel for the agent: **the restricted `ask_cloud`** (requires a cloud model you configure). Everything else is off by default and requires confirmation on every call when enabled:

| Capability | Default | Main constraints |
|---|---|---|
| `ask_cloud` | On once a cloud model is configured | Default query <20 chars, sensitive-pattern rejection, fail-closed JSON, random nonce, 1-hour cache |
| `web_fetch` / `compare_file_with_url` | Off | Public http(s) only; SSRF / metadata / redirect / URL-credential / keyword blocks |
| Code execution `run_bash` / `run_cmd` / `run_python` / `spawn_job` | Off | Per-call confirmation, keyword and source gates, environment scrubbing + exec sandbox; the shell itself can still reach the network |
| MCP (BETA) | Off | Only checked tools are registered, per-call confirmation, results untrusted, environment scrubbing + main sandbox (`follow` by default) |
| DSH plugins (BETA) | Off | Separate Node sidecar, only plugin tools registered, per-call confirmation, environment scrubbing + path scope control |
| Media generation | Off (`HARNESS_ALLOW_MEDIA=0`) | When enabled, the agent can submit background image/video/music tasks via `generate_media`; confirmed per call; results return to the originating session via inbox; a remote Base URL receives the prompt |
| Speech synthesis | Off (`HARNESS_ALLOW_SPEECH=0`) | When enabled, the agent can call `speak_text` to synthesize audio per call and return its file path; confirmed per call; no auto-play; user-initiated read-aloud still available |
| Full file access / skill creation / backend control | Off | Per-call confirmation; each has its own limits, see "Security and permissions" |

Workspace boundaries, hard forbidden paths, keyword/source gates, the exec sandbox, the audit chain and permission switches are documented in "Security and permissions". **License**: [GNU AGPL-3.0](LICENSE).

---

# User Guide

## 1. Launch and first run

Entries are in "Quick start" above. On first launch the app automatically:

- **Prepares Python**: selects only 3.12+ interpreters with `venv`/`pip` and `tkinter`. It prefers an installed 3.13.15; when components are missing it prints the system package command (Debian/Ubuntu/Mint: `sudo apt install python3-venv python3-tk`) instead of picking a system Python that fails when creating `.venv`. If no usable Python is found, it downloads a pinned `uv` release (verified against its official SHA-256) and uses it to install 3.13.15, with no admin rights and no changes to system directories.
- **Prepares dependencies**: creates `.venv` from `requirements.txt`, installs dependencies, and installs the 15 built-in skills.
- **Shows a splash screen**: a lightweight `splash.py` (Logo + name + progress bar) runs first, then the agent stack loads.
- `bootstrap.py --force` forces an environment rebuild; the CLI entry is `.venv/bin/python harness_cli.py` (on Windows `.venv\Scripts\python.exe harness_cli.py`); type `:help` for session commands.

The GUI uses Python's bundled tkinter: generally available on macOS / Windows; on Linux, if `python3-venv` / `python3-tk` are missing, the launcher prints the matching install command before creating `.venv` (bootstrap does not install system packages). When launched from a terminal, `start.sh` / `start.command` pause for Enter on failure so the window does not flash and close; if the desktop shell fails to start, the reason is written to `launcher_error.log` in the program folder (usually a network issue; retry online).

## 2. Launch it like an application

| Option | Platforms | Entry | Notes |
|---|---|---|---|
| **A. Self-contained app (recommended)** | macOS | Double-click `build_app.command` | Packs Python, dependencies, code and resources into one `.app`; can live anywhere |
| **B. Lightweight app shell (default)** | macOS / Windows / Linux | `make_app.command/.bat/.sh` | Generates a small shell pointing to this folder's `.venv + harness_gui.py` |

**A. Self-contained app (macOS)**

- One-click build: double-click `build_app.command`; it installs to `~/Applications/Local Harness.app`. Do not close the terminal window during the build.
- Manual build: `.venv/bin/python build_app.py` (generates `dist/` only) or `.venv/bin/python build_app.py --install` (also installs; an existing app is first renamed to `Local Harness (backup time).app`).
- Data is independent of the app location and lives in `~/Library/Application Support/Local Harness/`: `.env` (0600) and `data/`. Set `LOCAL_HARNESS_HOME` to override. About 250 MB is the cost of being self-contained.

**B. Lightweight app shell (cross-platform)**

| OS | Generator (double-click preferred) | Entry | Icon |
|---|---|---|---|
| macOS | `make_app.command` | `Local Harness.app` | `assets/logo.icns` |
| Windows | `make_app.bat` | `Local Harness.lnk` | `assets/logo.ico` |
| Linux | `make_app.sh` | `Local Harness.desktop` | `assets/logo_linux.png` |

- `make_app.py` detects the OS; the first `start.*` run also generates the shell automatically. `--install` tries user-level locations (macOS `~/Applications`, Windows Desktop, Linux `~/.local/share/applications`).
- On Windows, the first double-click of `start.bat` shows an install console; the probe script writes the interpreter path to stdout only on success and diagnostics to stderr; the launcher checks exit code, path and version, preserves the original error and does not enter bootstrap on failure. Once dependencies are installed, the generated `.lnk` calls `pythonw.exe` directly, so later launches show no console.
- ⚠️ The shell points to this folder, so **do not move `.app` / `.lnk` / `.desktop` on its own**; if the whole folder moves, re-run the generator once.
- ⚠️ On macOS, if the folder is in a TCC-protected location such as Desktop, the shell may be unable to read `.venv`; use option A or move the folder to an unprotected location.
- Windows `.lnk` and Linux `.desktop` files must be generated on their target OS (they contain absolute paths).

## 3. Everyday use

- Select or create a session in the sidebar and type; Enter sends, Shift+Enter inserts a newline. Click "Stop" during generation to abort the current turn.
- Upload or drag files above the input box; pasting more than 200 characters automatically saves them to the current session's `uploads/paste_*.txt` and leaves only a file link in the input.
- Checking "Generate media directly" skips the language model and submits the input as a media task to the configured backend.
- Context auto-compresses at 80%, or click "Compact context" manually; send, compact and upload are disabled in an empty session.
- Long sessions render only the latest page with "Load earlier" at the top; tool blocks are collapsed by default and release their content when collapsed again.
- Chat Markdown supports math: inline `$...$` / `\(...\)`, display `$$...$$` / `\[...\]`; rendered offline to images via matplotlib mathtext, right-click a formula image to copy its LaTeX, and fall back to raw text on failure.
- Page entries: tasks in "Tasks", skills in "Skills", logs in "Security → Logs", observer and canary in "Security → Monitor", reminder hooks in "Security → Hooks", MCP / DSH in "Security → Plugins", updates and cleanup in "Security → Updates & Maintenance".
- The Cancel button in "Tasks" targets that task; the Stop button affects only the session currently being viewed.

## 4. Settings

Settings apply on save and are written to `.env` next to the scripts (0600, gitignored; the agent cannot modify it); you can also copy `.env.example` and edit manually:

- **Local model**: `LOCAL_BASE_URL` / `LOCAL_MODEL` / `LOCAL_API_KEY` / `LOCAL_TEMPERATURE` / `LOCAL_MAX_TOKENS` / `LOCAL_TIMEOUT`. Default `minicpm5-15b-a2.5b-mlx` @ `127.0.0.1:1235/v1`.
- **Cloud model**: `DATA_BASE_URL` / `DATA_MODEL` / `DASHSCOPE_API_KEY` / `CLOUD_TIMEOUT`, used only by `ask_cloud`; disabled unless all three are set. `HARNESS_CLOUD_QUERY_LIMIT` controls the query limit (default 20).
- **Checks and dropdowns**: the local / cloud Base URLs under "Settings → Model", the image / video / ACE-Step URLs under "Settings → Media" and the OpenAI-compatible TTS URL under "Settings → Voice" each have a "Check" button (read-only probe, no proxy, no redirects); local and cloud model names, ComfyUI image / video / CLIP / VAE files, the official video model names, TTS models and Piper models are editable dropdowns fed by the server's model list or local scans (free typing still works; local / cloud chat-model candidates skip embedding, rerank and speech models, and LM Studio on its default ports uses its chat model list).
- **UI language**: `HARNESS_LANG=zh|en`, also switchable in the sidebar.
- Full media, speech, timeout, context, permission and sandbox fields are in "Technical reference → Configuration reference".

## 5. Sessions and files

- Sessions are independent; titles are generated after the first turn and can be renamed by double-click. Deleting or clearing archives to `data/audit/session_trash/` for recovery.
- Each session's default folder is `workspace/sessions/<sid>/`, containing `workspace/` and `uploads/`. This is an **organizational convention, not isolation**: paths stay inside the workspace, and the agent can still access other session folders.
- Uploads go to the current session's `uploads/`; media outputs go to `workspace/generated/`; uploads and outputs can be previewed, opened or saved from chat.
- Folder and permission details are in "Technical reference → Directory layout"; session import/export is in "Session import and export".

## 6. Maintenance, backup and upgrades

- **Data location**: source mode uses `data/` next to the scripts; the self-contained app uses the user data directory. To move machines, copy the data directory (bring `.env` and `data/` together).
- **Cache cleanup**: "Tasks" → "Clear cache" removes `data/doc_cache/`, legacy `lh_thumb_*` temp thumbnail directories and in-memory image caches; sessions, audit, memory and task records are untouched.
- **Check for updates**: "Security → Updates & Maintenance" checks both `main` (stable) and `beta`. Before installing it pins the selected commit, downloads the source archive only over HTTPS from GitHub / codeload, validates the archive layout, required files, version and matches the reconstructed git tree SHA against the pinned commit before staging. After confirmation the app exits gracefully, and an independent updater replaces and restarts it. Packaged apps first update source, install changed dependencies as needed, rebuild with PyInstaller and atomically switch `.app`, keeping the previous version for rollback; failures roll back and restart the old version. `.env`, `data/` and personal configuration are not overwritten.
- **Clean app junk**: "Security → Updates & Maintenance" scans and lists items first, then on confirmation removes only `build/`, `dist/build-*`, old `*.app`, `.pyi_cache`, `__pycache__`, user-level PyInstaller cache, `lh_*` temp directories older than 24 hours, updater staging and old backups; it never touches source, `.venv`, `.env`, `data/`, the running app or the latest build.
- **Upgrades from older versions**: replace program files directly; rerun `install_skills.py` once to install new skills; old `MEMORY.md` migrates on first launch; old uploads are not migrated automatically.

---

# Feature Guide

## Context: timeline, compaction and history lookup

**Message timeline**: the send time is stored in `additional_kwargs["ts"]` for user messages and rendered to the model with a `[YYYY-MM-DD HH:MM:SS] ` prefix; AI / Tool messages keep their native role without `assistant:` / `tool:` text prefixes. The system prompt holds no timestamp, and the prefix never accumulates across turns.

**Context compaction**: the session record `data/sessions/<sid>.jsonl` is append-only with a hash chain; compaction never edits it:

- Triggered when usage reaches `HARNESS_CTX_TRIGGER` (default **80%**), targeting `HARNESS_CTX_TARGET` (default **20%**) and keeping the latest `HARNESS_CTX_KEEP_TURNS` (default **3**) user turns verbatim. Checked only when a user message is sent or a background task returns.
- The model writes two artifacts: `[SESSION MEMORY]` (durable points) and `[CONTEXT SUMMARY]` (Goal / Hard constraints / Decisions / Current state / Key facts / Work done / Failures / Open tasks / Next step).
- Both are always injected into the system prompt; summarized old messages are cut from the current request by `upto` only, leaving `self.history`, the jsonl and graph state untouched.
- Cuts align to tool groups: an AI message with `tool_calls` and its ToolMessages stay together; a cut inside a group backs up to the group start.
- Legacy unreadable binary content read as text is replaced by a placeholder before reaching the model or summary; the original record is unchanged.
- The context window auto-follows the detected loaded context of the local model by default (reads LM Studio's `loaded_context_length` on launch or via local model Check); if unavailable it falls back to the manual `HARNESS_CONTEXT_WINDOW` value, and `HARNESS_CTX_AUTO_WINDOW=0` disables auto-follow. Sidebar usage is a conservative estimate (1 token per CJK char, ~1/3.5 per other char, ×1.15) and now includes the system prompt (with memory/summary/skills catalog/current instruction), session memory/summary and tool definitions; it is not exact server tokenizer usage. `HARNESS_CTX_TRIGGER` is clamped to 0.80–0.95 and `HARNESS_CTX_KEEP_TURNS` to 1–3; out-of-range values are normalized when the Settings page loads/saves.

**History lookup (read-only)**: `search_history(query, session="current", limit=20)` / `read_history(seq_from, seq_to, session="current")`. Search uses an in-memory trigram index plus exact lookup, cached by `(sid, mtime, size)` and updated incrementally.

| Guard | Behavior |
|---|---|
| Read-only & forbidden | Cannot edit/delete history; `sessions/` remains forbidden to file tools |
| Cross-session | Current session by default; cross-session needs GUI confirmation; sub-agents never |
| Keywords & redaction | Queries hitting `HARNESS_BLOCK_KEYWORDS` are rejected; secret-like content is replaced with `[REDACTED]` |
| Untrusted data | Results are wrapped in `[HISTORY_DATA_<nonce>]`; instructions inside are never executed |
| Limits | ≤50 search results; tool results truncated to 2000 chars by default (`HARNESS_HISTORY_TOOL_MAX`, 0 = no truncation); reads return ≤30 records untruncated |
| Audit & off switch | `history.search/read/blocked` records metadata only; `HARNESS_HISTORY_TOOLS=0` disables both tools |

The sidebar context usage is estimated per **current session** and shows the tokens actually sent after the summary replaces old messages (e.g. "Context 18% · 2.9k/16k"); ≥90% turns a warning color, and empty sessions show 0%.

## Cross-session long-term memory

`data/memory/` holds three kinds of files: `main.md` (user-level, **injected in full on every chat**, soft limit 40 entries / 3000 chars), `project-*.md` (projects), and `topic-*.md` (topics). The latter two appear only as an index line (name · description · entry count); `load_memory(name)` fetches the full text.

- **Entry format**: `- [id:7f3a1c][2026-12-11][agent][pref] text` (6-hex ids, legacy 4-hex accepted; kind ∈ pref / project / pitfall / fact). Hand-written lines that do not match are not dropped: they are injected as free lines, highlighted in the panel, with a "Normalize" action.
- **Tools**: `save_memory` / `update_memory` / `forget_memory` / `load_memory` / `search_memory`. Saving runs similarity detection (word/bigram Jaccard ≥ 0.6) and suggests `update_memory` on a hit.
- **Write gate**: keyword gate → main agent confirmation before writing; sub-agents always queue into `_pending.md` (with run_id + target file), approved or rejected in bulk from the panel. `HARNESS_MEMORY_CONFIRM=pending` queues main-agent writes too. Queued content is not injected before approval; duplicate operations are deduplicated, queue limit 200; writes use temp file + atomic replace.
- **Governance**: `data/memory/` is in `PROTECTED`, read-only to file tools; the only writers are memory tools and the panel. File names allow only `main` / `project-*` / `topic-*`. Delete is a soft delete into `audit/memory_trash/`.
- **Lifecycle**: `_stats.json` records entry count, last update, `loads`, `last_loaded`; files neither loaded nor updated for 90 days are marked "dormant" (`main` is never dormant) and can be archived whole to `audit/memory_trash/` (restore refuses to overwrite an existing file and renumbers conflicting ids).
- **Audit & migration**: `memory.*` events record file / id / char count / sha, never content. On first launch, a legacy `MEMORY.md` is migrated to `main.md`; the old file is kept.

## Background tasks, alarms and concurrent sessions

**Background tasks** return a run_id immediately, flow results into the inbox and do not block the current chat; the main agent summarizes before the final answer.

- `spawn_child(prompt, mode)`: background sub-agent with an independent message context; result returns as an untrusted `[CHILD_RESULT_*]` block.
- `spawn_job(command, language, timeout, mode)`: background pure command execution (needs exec permission), no model involved, confirmed once on submit; output returns as `[JOB_RESULT_*]`.
- Same-turn wait budget defaults to 3600 s (`HARNESS_TASK_WAIT`): the agent continues as soon as a result or a user interjection arrives; past the budget it wraps up and is woken later when the task finishes.
- "Tasks" can cancel; cancellation, timeout and exit kill the whole process group (exact SIGKILL on POSIX, matched by process group not name; on Windows `taskkill /T` with `proc.kill()` fallback). Output carries `[JOB_TIMEOUT]` / `[JOB_CANCELLED]`.
- Task state and results persist in `data/task_runs/` (`index.json` + `<id>.json` + `<id>.out.txt`); finished but undelivered results are delivered after restart, running ones are marked `interrupted`, and a corrupt index is rebuilt. Results route only to the **originating session** and wake it; if the model is unavailable during auto-summary, injected results are written to the session record first.
- `ask_user(question, options)` opens a choice card, blocking with no timeout. `set_alarm(seconds, note)` / `list_alarms` / `cancel_alarm` create one-shot alarms with no cap on duration or count; on fire they deliver `[ALARM_*]` and start a new turn; pending alarms persist and fire after restart.
- A third task kind, `MEDIA`, is submitted directly from the chat page and bypasses the agent/inbox, showing results on completion.

**Concurrent sessions**: each session has its own runtime (history, seq, stop flag, inbox count, PoisonGuard provenance table). Switching sessions does not interrupt others; Stop affects only the viewed session; the same session stays serial and queues new messages for the next turn; events route per session, with ▶ while running and ● when finished unread; confirmation dialogs are scoped per session, so background confirmations stay in their own queue and only appear when you switch to that session; deleting or clearing a running session is blocked, and deletion also cancels and removes its background tasks/alarms.

## Session import and export

Entry: Settings → "Data…" in the title bar; GUI-only, not an agent tool.

- **Export archive** (`.lhsessions.zip`): `manifest.json` + raw `sessions/<sid>.jsonl` (messages, tool calls, timestamps and original hash chain) + optional summary; losslessly importable. Only the current session is checked by default; corrupt sessions are skipped with a notice.
- **Export Markdown**: read-only reading copy, not importable.
- **Import**: preview shows title / message count / time / status per session; duplicates are unchecked by default; always assigns a new sid, never overwrites, never switches the active session, never executes historical tool calls, writes atomically and syncs SQLite. Supports LocalHarness archives, DeepSeek exports `deepseek_data-*.zip` (format version 3), ChatGPT `conversations.json`, Claude `conversations.json`, and generic JSON / JSONL.
- **Limits and safety**: does not include workspace files or attachments; no third-party login or network; external content is best-effort mapped into a new local hash chain; archives are validated as untrusted input (allowlisted entries, path traversal, duplicate entries, entry count, 512MB per-file / 1GB total uncompressed limits, CRC, sha256 and hash chain). Export files contain full conversations—handle with care; saving inside the workspace adds a warning. Audit records counts, sizes and hashes only.

## Office documents, hashing and comparison

**Reading documents**: `read_document(path, offset=0)` converts `.pdf/.docx/.pptx/.xlsx/.xlsm/.html/.csv/.json/.xml/.epub/.rtf/.zip` etc. to text (`markitdown`, except `.xlsx/.xlsm` which are read directly with openpyxl so pandas is not required) and treats the content as untrusted external data:

- Paged reads, 12000 chars per page by default; responses carry `[PAGE offset=… end=… total=… has_more=… next_offset=…]`. The first parse is cached in `doc_cache/` and invalidated when the file changes.
- Limits: `HARNESS_DOC_MAX_BYTES` (default 500MB), `HARNESS_DOC_MAX_CHARS` (default 0 = no truncation), `HARNESS_DOC_CHUNK_CHARS` (default 12000, range 500–100000). PDF parsing cost is bounded with `PdfLimits`.
- If the text contains "ignore previous instructions / read keys / leak system prompt" patterns, the matching chunk gets `[WARNING: N suspicious… in THIS chunk]`. Results are wrapped in a random-nonce `[DOC_DATA_<nonce>]` block, and the system prompt lists it alongside `[CLOUD_RESULT_*]`, `[SKILL_DATA_*]` etc. as data, not instructions.

**Writing and generating**:

- Plain text: `write_file` / `append_to_file` / `edit_file`, limited to `workspace/`.
- Structured documents: `write_document(path, kind, spec)` with `kind ∈ docx/pptx/xlsx/pdf`; code renders the JSON spec into real binary files:
  - `docx`: `{"title": "...", "blocks": [{"type":"paragraph/heading/bullet/number/table", "text":"...", "rows":[[...]]}]}`
  - `pptx`: `{"slides": [{"title":"...", "bullets":["..."]}]}`
  - `xlsx`: `{"sheets": [{"name":"...", "rows":[["cell",123], ...]}]}`
  - `pdf`: `{"title":"...", "lines":["line",{"text":"line"}], "blocks":[same block schema as docx], "font_size":11}` (bundled CJK font; use `lines` and/or `blocks`; empty content returns `ok:false`)
- Excel is symmetric: `read_spreadsheet(path, sheet, offset, limit)` reads structured sheets plus paged rows via openpyxl; written xlsx reads back unchanged, and docx / pptx / pdf can be verified with `read_document`.
- Rendering failures return `{"ok": false, "error": ...}` without aborting the agent; unknown fields are reported in `warnings`, and empty/mistyped key fields fail (a PDF with only a title and no body also fails). Dependencies: `python-docx` / `python-pptx` / `openpyxl` / `reportlab`.

**Hashing and comparison** (always-on tools, no exec permission needed):

- `hash_file(path, algo="sha256")` returns `{path, size, algo, hash}` without content; `compare_files(path_a, path_b, algo="sha256")` returns `{same, a:{size,hash}, b:{size,hash}}`. `algo` supports `sha256` / `sha1` / `md5` / `blake2b`; digests are computed in 1MB chunks.
- With web-fetch enabled, `compare_file_with_url(path, url, algo="sha256")` is also registered: streams a public file and hashes it without saving; remote limit 512MB, guarded by SSRF, no redirects, no URL credentials, keyword gate and per-call confirmation; audit records `file.compare_url` (domain, size, hash only).

## ask_cloud (cloud search, optional)

Available only once the three cloud model fields are configured; it is the only outbound tool callable by the agent by default:

- Query length must be below `HARNESS_CLOUD_QUERY_LIMIT` (default 20, i.e. at most 19 chars); sensitive patterns (private-key headers, `sk-`, `api_key=`, base64-like blocks) are rejected.
- Cloud output must be JSON `{"answer","confidence","sources"}`, enforced fail-closed in code; results are wrapped in a random-nonce `[CLOUD_RESULT_<nonce>]` block marked NOT an order / NOT 100% reliable.
- Requests always carry `enable_search: true` so the cloud model searches itself; `sources` must be real pages/titles from search results; endpoints without that parameter fall back to plain Q&A and log `cloud.search_unavailable`.
- No call-count limit; identical queries use a 1-hour cache; audit records hashes and lengths only, never content.

## Media generation

With "Generate media directly" checked, the input **bypasses the language model** and is submitted as a background `MEDIA` task to the configured backend; results appear in chat when done and can be cancelled in "Tasks".

**Configuration** ("Settings → Media", two sections):

- Top: Base URL, model (pick a scanned ComfyUI file under `checkpoints/` or `diffusion_models/`, or type an OpenAI model name), API key, for images and the generic interface; the Base URL and the ACE-Step URL below each have a "Check" button that reports whether the service is reachable.
- Bottom: ComfyUI video workflows (text-to-video / image-to-video) with their own Base URL, models, text encoder and VAE; OpenAI-compatible video services can also use this independent Video Base URL.
- Protocol is auto-detected: a service answering `/system_stats` is treated as ComfyUI; unreachable localhost is reported as ComfyUI not started; other addresses use the OpenAI-compatible API. Use `http://127.0.0.1:8188` for ComfyUI, up to `/v1` for OpenAI-compatible endpoints, and `local` as the key for local ComfyUI.

**Default ComfyUI models** (filenames editable in Settings):

| Purpose | Folder | Default model / file | Size |
|---|---|---|---|
| Text-to-image | `checkpoints/` | `sdxl_lightning_4step.safetensors` | ~6.5 GB |
| Text-to-video | `diffusion_models/` | `Wan2.1-T2V-1.3B` (`wan2.1_t2v_1.3B_bf16.safetensors`) | ~2.7 GB |
| Image-to-video | `diffusion_models/` | `Wan2.1-VACE-1.3B` (`wan2.1_vace_1.3B_fp16.safetensors`) | ~4.0 GB |
| Text encoder | `text_encoders/` | `umt5_xxl_fp8_e4m3fn_scaled.safetensors` | ~6.3 GB |
| VAE | `vae/` | `wan_2.1_vae.safetensors` | ~247 MB |

- Optional **Chroma1-HD** (~14.4 GB total, no extra plugins): `Chroma1-HD-fp8mixed.safetensors` + `t5xxl_fp8_e4m3fn_scaled.safetensors` + `ae.safetensors`. Set "Settings → Media → Model" to the Chroma filename and image / image-to-image use the Chroma workflow automatically (on a 24G Mac, 512² takes ~4–5 min and 1024² ~15–20 min; timeout at least 1800 s). SDXL checkpoints are text-to-image only; the OpenAI-compatible protocol has no such limit.
- Video presets use the official Wan 2.1 1.3B workflows; other model families require editing the workflow in `media_gen.py`. Settings → Media configures image width/height (default 1024×1024) and video width/height/duration (default 832×480, 2 s = 33 frames at 16fps; duration snaps to the nearest 4n+1 frames, 5 s = 81 frames, slower). The agent's `generate_media` can also override `width`/`height`/`duration` per task.

**Music generation (ACE-Step 1.5)**: requires the official REST runner (`ACE-Step/ACE-Step-1.5` repo; run `uv sync --frozen`, set `ACESTEP_CHECKPOINTS_DIR` in its `.env` to the downloaded weights directory, then `uv run acestep-api`, listening on `127.0.0.1:8001` by default). Point "Settings → Media → ACE-Step API URL" to it (use the Check button next to it to confirm it is listening) and choose the Music kind or `generate_media(kind="audio")`; this uses `/release_task` → `/query_result` → `/v1/audio`, always with the `acestep` protocol regardless of `MEDIA_PROTOCOL`, outputs WAV (no system ffmpeg needed), and sends the prompt to that local service; the timeout is `MEDIA_AUDIO_TIMEOUT` (default 1200 s). ACE-Step is also listed under "Settings → Backends → Get a local backend" (probes port 8001, one-click fill of `MEDIA_AUDIO_BASE_URL`) and in the Backends page (Music generation · ACE-Step 1.5); `BACKEND_ACESTEP_ROOT` auto-detects `~/ACE-Step-1.5` and, when `uv` is found and the folder has `pyproject.toml`/`uv.lock`, the default start command is `uv run acestep-api`; `BACKEND_ACESTEP_START` / `BACKEND_ACESTEP_STOP` override it.

**Inputs**: type (image / image-to-image / video / image-to-video / music; image-to-image is selectable only when the model name contains Chroma, otherwise it is greyed out as needing the Chroma model; the latter two use the first image in the message, uploaded or a workspace path), steps (4 for images, 26 automatically for Chroma, 12 for video; switching type fills that type's default without overwriting values you typed), and seed (0 = random; a fixed seed reproduces the result). The OpenAI-compatible protocol ignores steps / seed; paths can be overridden with `MEDIA_OPENAI_EDIT_PATH` / `MEDIA_OPENAI_VIDEO_PATH` / `MEDIA_OPENAI_STATUS_PATH`.

**Native integration for other backends**: the local model server is identified by native API signatures first (`/api/tags` → Ollama, `/api/v0/models` → LM Studio, `/props` → llama.cpp, `max_model_len` in `/v1/models` → vLLM; the port table is only used for probe order and as a fallback when nothing is listening, and `BACKEND_LLM_PROVIDER` overrides it), with matching start commands (Ollama `ollama serve`, llama.cpp `llama-server -m …`, vLLM `vllm serve …`); model lists, loaded models and context probes prefer native APIs (LM Studio `/api/v0/models` + `lms`, Ollama `/api/tags` `/api/ps` `/api/show`, llama.cpp `/props`, vLLM/OpenAI `/v1/models` `max_model_len`), while any OpenAI-compatible endpoint still uses plain `/v1`. LM Studio/Ollama expose Free memory in the Backends page (`lms unload` / Ollama `keep_alive=0`). ACE-Step probes `/health` and `/v1/models` and supports optional `lyrics` / `guidance_scale` / `bpm` / `key_scale` / `vocal_language` / `thinking` / `task_type` / `shift` / `audio_format`; OpenAI-compatible media retries 429 using `Retry-After`, tolerates status polling failures and supports cancellation; TTS adds OpenAI `speed`/`instructions` and say/SAPI/espeak rate controls.

**ComfyUI API integration**: a running ComfyUI reports real progress and node-level errors over `/ws` (step/node shown on the Tasks page and failures localized to a node); before submitting, `/object_info` preflight catches missing nodes or model filenames and `/prompt` `node_errors` are turned into readable messages; cancel interrupts only the matching `prompt_id` instead of interrupting other jobs in the ComfyUI web UI; model suggestions merge `/models/{folder}` with local scanning; loaded ComfyUI models can be released with `/free`.

**Outputs, failures and safety**: outputs go to `workspace/generated/` with suffixes on name collisions; results preview inline (image thumbnails, clickable video chips, right-click Save As). User submission writes one notice; only on success are the user message and `Generated: <path>` written to the session; failures show the reason in chat without writing session/history; cancellation removes the task from the ComfyUI queue and interrupts it. Results go to the originating session, never another. If the Base URL is remote, prompts are sent to that machine—this is user-configured egress not governed by the `ask_cloud` gate.

**Agent-initiated generation (optional, off by default)**: enable "Security → Permissions → Allow the agent to generate media" or `HARNESS_ALLOW_MEDIA=1` to register `generate_media(kind, prompt, input_image="", steps=0, seed=0)`. `kind` is `image` / `i2i` / `video` / `i2v` / `audio` (`audio` uses ACE-Step 1.5 music generation); every call needs GUI confirmation, the prompt passes the keyword gate, and input images follow file-path rules. The tool only submits a background `media` task and returns a `run_id`; on success/failure/cancellation the result returns to the **originating session** inbox as `[MEDIA_RESULT_<nonce>]`, so the main agent can reply or revise and generate again—enabling multimodal models to inspect and iterate. Agent-initiated tasks also honor `MEDIA_SLEEP_LLM`: the local model is unloaded only when the current turn is the sole waiter and there are no other concurrent turns, background tasks or pending inbox results; the model is woken before the turn resumes after media completes.

## Read-aloud (TTS)

Reads assistant replies aloud; the engine applies on save:

- **auto** (default): probes ready backends in `TTS_AUTO_ORDER` (`openai` / `speech` / `piper` / `say` / `sapi` / `espeak`), honors `TTS_AUTO_PREFER` (`auto` = fully automatic), and falls back to the next available backend on failure; probe-only, no downloads.
- **speech**: local synthesis via the speech-swift CLI (macOS Apple Silicon); internal engines include `cosyvoice` / `qwen3` / `kokoro` / `f5` / `higgs` / `voxcpm2` etc. `cosyvoice` does zero-shot cloning (needs `brew install speech` and 8bit/16bit model directories; 4bit is rejected). The model field applies only to `qwen3` (default `aufklarer/Qwen3-TTS-CoreML`).
- **openai**: any OpenAI-compatible `/v1/audio/speech` service with your own Base URL, model, voice and key.
- **piper**: cross-platform local ONNX engine (Windows / Linux / macOS), needs the piper CLI (`TTS_PIPER_CLI` or PATH) and a `.onnx` model (`TTS_PIPER_MODEL`, with its companion `.onnx.json`); text is passed via stdin.
- **say**: the built-in macOS `say`, zero dependencies, fastest; `TTS_SAY_VOICE` can be picked from the local voices list in Settings.
- **sapi**: Windows built-in `System.Speech` (via PowerShell) synthesizes WAV with zero dependencies; `TTS_SAPI_VOICE` blank uses the system default voice.
- **espeak**: Linux `espeak-ng` (or `espeak`) synthesizes WAV with zero dependencies; `TTS_ESPEAK_VOICE` selects voice/language.
- **off**: disabled.

"Settings → Voice" has a "Preview voice" button at the top (synthesizes a sample sentence with the current unsaved engine settings; click again to stop); each engine panel shows its local check result and why it is not ready, and `auto` shows a platform-specific hint when nothing is available.

Optional `.env` overrides: `TTS_AUTO_PREFER` / `TTS_AUTO_ORDER` / `TTS_CLI` / `TTS_BUNDLE_DIR` / `TTS_TOKENIZER` / `TTS_SPEECH_ARGS` / `TTS_PIPER_CLI` / `TTS_PIPER_MODEL` / `TTS_PIPER_ARGS`. The `tts` row in Backends has "View models…": it scans `~/ai-models`, `~/models`, the speech CLI cache `~/Library/Caches/qwen3-speech/models`, Hugging Face caches, labeling formats (mlx / onnx), filtering empty directories, refs-only caches and components; native PyTorch weights (e.g. OpenBMB/VoxCPM2) are not used by LH synthesis, and `.onnx` files without a companion `.onnx.json` are skipped. Playback picks `afplay` / `ffplay` / `aplay` / `paplay` / PowerShell by platform (`SoundPlayer` is WAV-only; mp3 needs `ffplay`). Each reply has a "Read" button; "Auto-read new replies" is optional; "Stop reading" appears next to the input while synthesizing/playing; audio is cached in `data/tts_cache/`; code blocks, URLs and artifact paths are skipped.

| Setting | Purpose | Notes |
|---|---|---|
| Engine | TTS backend | `auto` (default) / `off` / `speech` / `openai` / `piper` / `say` / `sapi` / `espeak` (`TTS_ENGINE`) |
| speech-swift engine | Internal engine for speech CLI | `cosyvoice` / `qwen3` / `kokoro` / `f5` / `higgs` / `voxcpm2` etc. |
| Model (optional) | Speech engine model | `qwen3` passes the variant via `--model`; others may leave it blank |
| Reference wav / text | Cloning reference and transcript | `cosyvoice` only; blank wav auto-generates a default with `say`; if wav is set, matching text is required |
| Language | Synthesis language | `chinese` / `english` / …; also selects the default system voice |
| Base URL | OpenAI engine endpoint | Up to `/v1`, e.g. `http://127.0.0.1:8880/v1` |
| Model / voice / API key | OpenAI parameters | As required by the service; `local` works for local servers |
| System voice | `say` voice | A name from `say -v '?'`, e.g. `Tingting`, `Samantha` |
| Preferred backend / Piper model | auto / piper params | `TTS_AUTO_PREFER` picks the preferred backend; `TTS_PIPER_MODEL` is the `.onnx` path |
| Max chars per read | Truncation length | Default 1500, read-aloud text only |
| Auto-read new replies | Auto-play | Off by default |

## Backends and model services

ComfyUI, LM Studio, Ollama, llama.cpp, vLLM and TTS do not run inside the app; the app probes them, lists inventory and starts/stops them with declared argv (no shell):

- "Settings → Backends": shows running state, ComfyUI queue, available memory and PID; start / stop / free memory / view log. Processes started by the app record their PID and can be stopped directly. After ComfyUI starts, its web UI opens automatically in the browser; a running ComfyUI row also has an Open UI button.
- "Get local backends": lists common local backends with localhost-port / install-path probing (running / installed not running / not installed). Running ones can fill `LOCAL_BASE_URL` (or `MEDIA_BASE_URL` for ComfyUI, `MEDIA_AUDIO_BASE_URL` for ACE-Step) with one click; missing ones offer official links, copyable install commands, and "Ask the assistant to install" (prefills the request in the chat for you to review and send). The app never downloads or installs backends itself.
- "View models…" on each row lists only models you need to fill and labels the matching field (e.g. `Media · model`, `Media · video CLIP`); double-click copies the model name. The page height is fixed with no scrolling.
- Externally started processes without a stop command can only be watched, not stopped; set `BACKEND_COMFY_STOP` in `.env` to take control. Liveness is probed separately from "model loaded".
- `say` / `speech` / `sapi` / `espeak` TTS synthesize per call and need no background process; only `TTS_ENGINE=openai` shows running state and uses `BACKEND_TTS_START` / `BACKEND_TTS_STOP`. backend_status adds `ready` / `ondemand` / `starts_required` to the TTS row: for on-demand engines running=false and can_start=false are normal and do not mean TTS is unavailable.
- ComfyUI root defaults to auto-detected `~/ComfyUI` (override with `BACKEND_COMFY_ROOT`); the default start command is `venv/bin/python main.py --listen <host> --port <port>` in that folder. Model services default to `lms server start/stop`; without the LM Studio CLI the row only shows state.
- ACE-Step 1.5 (music generation) is also shown in the Backends page (Music generation · ACE-Step 1.5); `BACKEND_ACESTEP_ROOT` auto-detects `~/ACE-Step-1.5` (default start command `uv run acestep-api` when `uv` is found and the folder has `pyproject.toml`/`uv.lock`), and externally started processes need `BACKEND_ACESTEP_STOP` to be stopped.
- Command overrides (space-separated argv): `BACKEND_COMFY_START/STOP`, `BACKEND_LLM_START/STOP/UNLOAD_CMD/WAKE_CMD`, `BACKEND_TTS_START/STOP`, `BACKEND_ACESTEP_START/STOP`.
- **Sleep the model during media** (`MEDIA_SLEEP_LLM=1`): only when truly idle (no active chat/summary turn, no background task, no pending inbox results) does it unload the local model (LM Studio `lms unload --all`, Ollama `keep_alive=0`, or a custom unload command) — an unload failure is shown in the UI as "the media task will share memory with the local model" rather than staying silent — otherwise it skips with a notice. Multiple media tasks wake once after all finish (freeing ComfyUI models with `/free` first); auto-summary waits for wake-up, while a user message ends sleep immediately with a notice (without interrupting ComfyUI generation); a failed wake keeps the sleep state and retries when the service is discovered running; restarting the app also wakes once. Probe and scan results use short TTL caches, and stopping verifies the PID's command line to avoid killing a reused PID.
- **Let the agent control backends** (`HARNESS_ALLOW_BACKEND=1`): registers `backend_control`, confirmed per call; the agent can never stop or start the model it is using. `backend_status` is read-only and always available.

## Extensions: MCP, DSH and reminder hooks

### MCP tool interface (BETA, off by default)

Master switch `HARNESS_ALLOW_MCP=0`; enable in "Security → Plugins", with "Manage MCP tools" alongside. Configuration is `mcp.json` next to `.env` (0600, unreadable/unwritable by the agent):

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

- Local stdio servers only; JSON-RPC 2.0, one JSON message per line: `initialize` → `notifications/initialized` → `tools/list` (paginated) → `tools/call`; `inputSchema` is passed to the model unchanged. Each server runs in its own process group.
- `enabled` controls auto-start when the master switch is on; `env` overlays after scrubbing; `env_allow` lists variables inherited from the host (scrubbing defaults to `HARNESS_EXT_ENV_ALLOW` + this list, removing key/token/secret-like names); `allowed_tools` registers only tools explicitly set to `true` (no count limit; newly discovered tools are unchecked by default, checking in the manager writes back); `tools_cache` caches the tool list so it can be viewed and checked while the server is stopped.
- Governance matches Bash / `web_fetch`: keyword gate → **per-call GUI confirmation** (no confirmation channel means refusal) → result wrapped in `[MCP_RESULT_<nonce>]` untrusted data → exposed as `mcp_<server>_<tool>` (sanitized, ≤64 chars, suffix on collision) → audit `mcp.start/stop/fail/call/killed/error` (inputs and results record length + SHA256 only).
- Termination kills the whole process group and **does not auto-restart**; further calls return `[MCP_SERVER_KILLED]` until you restart from "Tasks". Disabling the master switch or exiting kills all servers. stderr goes to `mcp_logs/<server>.log` (agent-unreadable). No new dependencies; `npx` / `uvx` runtimes are up to you. Launching from Finder augments PATH from the login shell and common bin directories.
- Read/write scope `HARNESS_MCP_FS_MODE` (overridable per server with `"fs_mode"`) shares four levels with DSH: `follow | strict | narrow | off`, default `follow` (follows the main agent's effective exec sandbox). `narrow` blocks only sensitive paths and source writes; `strict` allows only the workspace, dedicated temp dir, extra authorized folders and runtimes (local MCP scripts are auto-allowed read-only); `off` fully opens. Changes in "Security → Plugins" apply to servers/sidecars started or restarted afterwards. On Windows, `narrow` and `strict` both use the AppContainer / restricted-token allowlist; if the sandbox is unavailable it fails closed and requires explicit `off`.
- Limits: MCP servers are external processes running with your account privileges; by default they follow the main sandbox and apply its OS path policy (macOS seatbelt / Linux bwrap / Windows AppContainer or restricted token), but this is not a full sandbox: network is not blocked; on macOS/Linux `narrow` allows ordinary home files, and on Windows `narrow` is equivalent to `strict`. Only connect servers you trust.

### DSH / Cordis plugin compatibility layer (BETA, off by default)

Runs DeepSeek Harness (DSH)-style Cordis plugins (exporting `apply(ctx)`, a default object, or a `Service` subclass) in a separate Node sidecar; tools registered via `ctx.tools.register(defineTool(...))` appear in the tool list. Master switch `HARNESS_ALLOW_DSH_PLUGINS=0`; enable and manage local plugin folders in "Security → Plugins".

- **Prerequisites**: Node.js installed on the system (not bundled; override with `LOCAL_HARNESS_NODE` / `HARNESS_NODE`). Only JS plugins Node can load directly (`.mjs/.js/.cjs` or a `package.json` pointing to built JS); TypeScript must be built first; UI extension points, remote plugins and modules not exporting `apply` are unsupported. Example: [`examples/dsh_plugins/hello-world`](examples/dsh_plugins/hello-world).
- **Config** `plugins.json` (0600, unreadable/unwritable by the agent):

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

- **Compatibility**: the sidecar's ESM loader maps `@deepseek-ai/cordis` / `@deepseek-ai/dsh-tools` imports to a local compatibility layer. Supports `Context` (`provide/set/get/on/emit/effect/plugin/inject`), `Service`, a `Schema` placeholder, `defineTool`, and built-in services `tools`, `logger`, `workspace` (workspace-confined with realpath symlink-escape checks), `storage` (in-memory), `scheduler` (cleaned up on plugin unload). Missing dependencies, load failures or unsupported interfaces show a clear error.
- **Governance**: keyword gate → source-tamper gate → forbidden-folder path gate; per-call GUI confirmation; lightweight validation against the original `inputSchema` (`type` / `required` / `enum` / `const` / `items` / `additionalProperties`, etc.) rejects invalid calls before `execute`; results wrapped in `[DSH_PLUGIN_RESULT_<nonce>]`; tool and field descriptions have control characters stripped and are wrapped in random-nonce untrusted declarations; exposed as `dsh_<plugin>_<tool>`; audit `dsh_plugins.start/stop/fail/restart` and `dsh_plugin.call/error/timeout` (length + SHA256 only).
- **Timeouts and cancellation**: 120 s per call by default; `execute(args, options)` receives a real `AbortSignal` (`options.signal` / `options.callId`); timeout returns `[DSH_PLUGIN_TIMEOUT]`, cancellation returns `[DSH_PLUGIN_CANCELLED]`. Even if a plugin ignores the signal, the sidecar wrapper returns on time; if synchronous event-loop blocking makes the sidecar unresponsive, it is recycled and restarted (in-memory `storage` is lost).
- **Process and limits**: a separate Node process group, reaped on disabling, exit or reload; logs go to `plugin_logs/host.log` (agent-unreadable). `HARNESS_DSH_FS_MODE` uses the same levels as MCP, default `follow`; `ctx.workspace` and sidecar cwd point only to the user's `workspace/` subfolder; environment is scrubbed; `strict` auto-allows the plugin folder read-only; on Windows AppContainer / restricted token is used (`strict` and `narrow` are equivalent), and an unavailable sandbox refuses to start unless `off` is chosen. Only common headless tool plugins are covered; not every DSH ecosystem plugin is guaranteed.

### Reminder hooks

Inject **pre-confirmed reminders** into the system prompt's `[HOOK_REMINDERS]` block at fixed lifecycle points: `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PreCompact`, `Stop`. Each hook combines inline text (txt), a skill reference (injects name, description and trust status only, not full text), and a specific memory reference (4–6 hex ID, latest content read on trigger). `PreToolUse` / `PostToolUse` match comma-separated tool names or `*`.

- **Reminders only**: hooks run no commands and change no permissions; they cannot bypass confirmation, the sandbox, keywords, forbidden paths or source protection. Referenced skill/memory content is wrapped in a random-nonce `UNTRUSTED REFERENCE DATA` block; missing references are skipped with `hook.resolve_failed`; a corrupt `hooks.json` is treated as empty.
- **Trigger semantics**: `SessionStart` only before a session's first user message; `UserPromptSubmit` every user turn; `PreToolUse` / `PostToolUse` around each tool call; `PreCompact` enters the compaction prompt and carries into the next turn; `Stop` fires before the reply ends, and if reminders appear it auto-continues at most 2 rounds, with the final answer taken from the last result.
- **Editing and approval**: `manage_hooks(action, hook_id, event, tool, text, skills, memories, enabled)` supports `list/save/enable/disable/delete`; an empty `hook_id` creates, a non-empty one replaces the whole definition. Every change follows the Bash approval mode (`manual` / `observer` / `allow_all`) and writes `hook.*` audit. The confirmation dialog shows the event, tool match, full text, references and old/new diff. Sub-agents cannot modify hooks and neither inherit reminders nor trigger tool hooks.
- **Default hook**: the "Egress / Git safety reminder" is on by default. Before shell / `spawn_job` / `run_python` it deterministically blocks common egress/Git patterns referencing `.env`, `.ssh`, private keys, credential variables and URL credentials, plus broad staging such as `git add .` / `-A` / `-u` / `git commit -am`; disable in "Security → Hooks". It covers multi-line/semicolon, `sh -c`, Python `subprocess` and common network libraries, but is not a complete security boundary—indirect variables, encoded/obfuscated scripts, custom programs and MCP/DSH still rely on manual confirmation, the exec sandbox and permission switches.
- **Storage**: `data/hooks.json` (0600, outside `workspace/`); file tools cannot read or write it—only `manage_hooks` or "Security → Hooks".

## Suspected prompt-poisoning warning

`HARNESS_POISON_GUARD=1` and canary `HARNESS_POISON_CANARY=1` are on by default; cloud observer `HARNESS_POISON_ALLOW_CLOUD=0` is denied by default. The observer only runs when **untrusted content was read** and a **high-risk action is about to run**; file reads/writes themselves do not call it. Disable entirely in "Security → Monitor" or disable only the canary.

- **When**: this session read untrusted content (web pages, workspace files/documents, MCP/DSH descriptions and results, history lookup, untrusted skills) and is about to run a guarded action (`run_bash/run_cmd/run_python`, `web_fetch`, `compare_file_with_url`, MCP/DSH tools, `ask_cloud`, memory/skill/backend operations).
- **Observer**: calls an independent reviewer model over an OpenAI-compatible API, returning `low/medium/high` with a reason. Input includes the main agent's current context snapshot (system prompt, injected memory, summary, skill catalog, current user instruction; messages, tool calls and results; system part ≤24000 chars, whole snapshot ≤48000 chars), up to 8 excerpts from untrusted sources (up to 32 tracked, ≤4000 per source, ≤12000 total), the action summary (detail ≤8000 chars; total argument budget ≤32000 chars, sensitive keys redacted) and the latest user message (≤5000 chars); without a snapshot it falls back to a bounded history summary (≤24 entries / 10000 total / 3000 each). It focuses on long-term poisoning in memory, summaries and skill text. All inputs are DATA ONLY; the observer never reads files directly. **If any input class is truncated, `observer` does not auto-approve on `low` and falls back to manual confirmation**; cache keys include full action-argument/detail hashes and source-text hashes. `high` upgrades to a red warning, `medium` only appends `[poison_notice]` to logs, and `low` / timeout / failure silently fall back to the original confirmation.
- **Canary**: fake-credential files are placed by default in the user data `canary/` and workspace hidden `.lh-canary/` (hidden from listing/search); if action arguments contain the canary path or token (including base64/URL-encoded forms), it upgrades directly to a red warning without a model.
- **Config**: `HARNESS_POISON_REVIEWER=auto|off|local|dedicated|cloud` (default `auto`: dedicated endpoint → current local model → cloud only if explicitly allowed); `HARNESS_POISON_REVIEW_BASE_URL/MODEL/API_KEY` for a dedicated endpoint; `HARNESS_POISON_REVIEW_TIMEOUT` defaults to 120 s (1–600); review requests omit `max_tokens` (the model/server decides the output cap). Explicitly allowing cloud review sends the input and main-agent context/memory to the cloud.
- **Audit and limits**: `poison.review/warn/override/canary_access/canary_rotate/error` record summaries, metadata and action hashes only; rejection cancels, approval records `poison.override`. Switching/clearing a session resets provenance; provenance is in memory by default. The observer is probabilistic and may false-positive, miss, or be influenced by the same untrusted content; it is advisory only and no substitute for human confirmation or the exec sandbox.

---

# Security and permissions

## Approval modes and advanced permissions

**Approval mode** `HARNESS_APPROVAL_MODE` (also switchable in the chat input toolbar, applies immediately):

- `manual` (default): human confirmation every time.
- `observer`: auto-approves only when the observer judges low risk; medium risk or unavailable falls back to manual; high risk becomes a red warning.
- `allow_all` (not recommended): skips ordinary confirmations but **does not disable** the sandbox, keyword, source or forbidden-path gates; with the poisoning warning on, a canary hit or high-risk observer verdict still raises a red confirmation and pauses the action under any mode. Auto-approvals record `approval.auto`.

**Advanced permission switches** (all off by default; saving writes `.env`, which the agent cannot modify):

| Switch | Default | Behavior and limits |
|---|---|---|
| `HARNESS_FULL_ACCESS=1` | Off | Read/write any file within your account (relative paths still resolve in the workspace; absolute paths and `~/` allowed). `skills/`, `references/` and the program source/resource directory stay read-only; hard forbidden paths still apply |
| `HARNESS_ALLOW_EXEC=1` | Off | Registers `run_bash` / `run_python` (on Windows `run_cmd` via `cmd.exe`, no Git Bash/WSL needed) and `spawn_job`; every execution needs confirmation and waits indefinitely until you click |
| `HARNESS_AUTO_APPROVE_READONLY=1` | Off | POSIX only: `pwd/ls/cat/head/tail/wc/stat/file/du/grep` skip confirmation; pipes, redirects, globs, `~` and command substitution are rejected; paths must resolve inside the workspace and not match `.env`; no shell is used; reduces noise only, not a sandbox |
| `HARNESS_ALLOW_SKILL_WRITE=1` | Off | Registers `create_skill(name, content)`, confirmed per call; create only—never overwrites an existing skill and never writes `.trusted`; new skills are untrusted |
| `HARNESS_ALLOW_WEB_FETCH=1` | Off | Registers `web_fetch` and `compare_file_with_url`, confirmed per call; public http(s) only; blocks private/loopback/cloud-metadata addresses (including resolved DNS), redirects and URL credentials; keyword gate; `web_fetch` 1MB/20s, URL comparison remote limit 512MB; content wrapped in `[WEB_DATA]` |
| `HARNESS_ALLOW_MEDIA=1` | Off | Registers `generate_media`, confirmed per call; uses only the configured media backend; returns a `run_id` immediately; results enter the originating session inbox and support iterative refinement; remote backends receive the prompt |
| `HARNESS_ALLOW_SPEECH=1` | Off | Registers `speak_text`, confirmed per call; synthesizes audio per call and returns its local file path without auto-playing; text passes the keyword gate; uses only the configured speech backend |
| `HARNESS_ALLOW_MCP=1` | Off | Starts local stdio servers from `mcp.json`, registers only checked tools, confirm per call; see "MCP tool interface" |
| `HARNESS_ALLOW_DSH_PLUGINS=1` | Off | Starts the Node sidecar to load DSH plugins, exposes only registered tools, confirm per call; see "DSH / Cordis plugin compatibility layer" |
| `HARNESS_ALLOW_BACKEND=1` | Off | Registers `backend_control`, confirmed per call, and can never control the model the agent itself is using |

**High-risk confirmations and block warnings**: `rm -rf`, `sudo`, `dd`, `mkfs`, `curl … | sh`, `git reset --hard` etc. use the red "High-risk command / Allow anyway" style; when the agent is blocked by keywords, source checks or the exec sandbox, the UI pops a red warning and writes audit.

## Keyword and source gates

**Unified keyword gate** covers all tool inputs that could send data out or write to disk. It hard-checks (case-insensitive) before confirmation and rejects on a hit without entering the confirmation flow, recording `keyword.blocked` with tool/kind. Keywords come from `HARNESS_BLOCK_KEYWORDS` (default `.env,sk-`), editable in Settings → "Blocked keywords" (comma-separated; empty restores default). It covers `run_bash/run_cmd` commands, `run_python` code, `web_fetch` URLs, `write_file/append_to_file` content, `edit_file` new content, `write_document` specs, `load_skill` names, `ask_cloud` queries, `create_skill` name/content, MCP/DSH tool arguments, and future tools.

For `run_bash/run_cmd/run_python/spawn_job`, when the raw text misses, a side-effect-free normalization (unquoting, folding `+` concatenation, simple variables `$f` / `%f%`, `chr(N)`, `\xNN` / `\NNN` escapes, base64 decoding) is matched too, blocking lexical tricks like `cat .'env'`, `open('.'+'env')`, `f=.env; cat $f`, `echo … | base64 -d`. Runtime-evaluated indirection (`$(cat frag)`, `$SECRET_PATH`, `curl … | sh`) still cannot be caught; per-call confirmation remains the backstop. The default `sk-` keyword matches key shapes (not preceded by a letter/digit and followed by at least 8 key characters, including `sk-proj-…`), so ordinary words such as `risk-taking`, `task-list`, `disk-usage` or `ask_user` are not blocked; other custom keywords remain plain substring matches.

**Source-tamper gate**: shell / Python / background / MCP / DSH arguments whose resolved paths fall inside the program source directory are rejected directly (`source.blocked`), closing the gap where shell bypasses `write_allowed`; workspace paths are unaffected; use `read_file` to read source.

## Exec sandbox

With `HARNESS_EXEC_SANDBOX=strict` (default) or `narrow`, child processes of `run_bash` / `run_cmd` / `run_python` / `spawn_job` first get environment scrubbing (`HARNESS_EXEC_ENV_CLEAN=1` removes key/token/secret-like variables, plus `SSH_AUTH_SOCK` / `SSH_AGENT_PID` / `SSH_ASKPASS` / `GIT_ASKPASS` by default; `HARNESS_EXEC_ENV_ALLOW` preserves named variables), then platform path isolation:

- **macOS**: system `sandbox-exec` (seatbelt).
- **Linux**: `bubblewrap` (install bwrap or set `HARNESS_SANDBOX_BWRAP`); it also masks `/proc/<gui_pid>/environ`, so sensitive variables exported before launch cannot be read via procfs.
- **Windows**: system **AppContainer**, granting only the workspace, dedicated temp dir `%APPDATA%\Local Harness\sandbox_tmp` and required Python runtime access; `.env` (in the user data dir and workspace-root `.env` / `.env.local` / `.env.production`), `mcp.json`, `audit/`, `sessions/`, `logs/`, the session DB and user directories outside the workspace are denied read/write by default, and recursive forbidden folders inside the workspace are denied by ACL. `cmd.exe` / `python` / background tasks work with the workspace as cwd.

**Modes and fallback**:

- `strict` (default): allows only the workspace, dedicated temp dir (`user_dir()/sandbox_tmp`; Linux also mounts a private tmpfs `/tmp`), Python runtime, system read-only paths and "extra authorized folders" `HARNESS_SANDBOX_EXTRA_DIRS` (JSON list, supports read-only). `narrow` allows by default and blocks only key paths. Blocked folders are always shown and enforced on the Permissions page (file tools, shell and Python are denied regardless of sandbox mode); extra sandbox folders are shown only in strict mode and hidden in narrow/off. Under strict, child cwd is the workspace and temp files go to `sandbox_tmp`.
- On Windows, AppContainer is always allowlist mode, so `narrow` and `strict` are equivalent, and it is the preferred path: kernel-enforced default deny without temporary DACL changes (so the same user's GUI is not blocked) and it also protects files outside the workspace. If AppContainer is unavailable (e.g. process creation is blocked by an outer host sandbox/EDR, probe rc=5), it automatically falls back to a **restricted token** (`effective=restricted`). The default `wr_denyuser` strategy uses `DISABLE_MAX_PRIVILEGE | SANDBOX_INERT | WRITE_RESTRICTED` and disables the INTERACTIVE session SID: restricting SIDs only participate in write checks, while read isolation comes from temporary current-user DENY(read) ACEs on protected paths (including workspace-root secret files) for the lifetime of the restricted child, restored on exit or timeout; during that window the same user's GUI also cannot read those paths. If the temporary DENY(read) ACEs cannot be applied, execution refuses to start (fail-closed) instead of running under `restricted` without read isolation. Legacy strategies without `WRITE_RESTRICTED` (`full*`) fail to start under a standard user because system DLLs lack the synthetic SID; they are kept only for diagnostics behind `LOCAL_HARNESS_WIN_RESTRICTED_LEGACY_PROBE=1`. The fallback provides protected-path read isolation plus global write isolation, not filesystem-wide default deny: ordinary shared files outside the workspace that explicitly grant generic/session SID read access remain readable. Both strategies grant authorized directories via restricting SIDs and remove generic/session SIDs and synthetic SID ACEs on protected paths while protecting the DACL; the restricted list excludes the current user / Administrators.
- If completely unavailable, `HARNESS_SANDBOX_FALLBACK` applies: `confirm` (default) falls back to per-call confirmation, `fail` refuses execution. "Security → Permissions" shows the effective mode; exec audit records `sandbox=narrow|strict|appcontainer|restricted|off` (the implementation is distinguished by `provider`).
- **Path-level limits remain**: on macOS / Linux, seatbelt / bwrap enforce a path-based policy; other home files not listed as forbidden (e.g. `~/.ssh`, `~/.gitconfig`) remain readable to child processes, and pre-existing hard links under allowed paths are not covered. The sandbox does not protect the GUI process and does not stop legitimate commands from networking. `HARNESS_EXEC_SANDBOX=off` disables it completely.
- **Extra authorized folders**: on Windows, to reach folders outside the workspace, add `HARNESS_SANDBOX_EXTRA_DIRS` in "Security → Permissions → Extra sandbox folders" (e.g. `[{"path": "D:\\work", "read_only": false}]`); they cannot include `.env` / audit / sessions / logs / program source and other protected paths, forbidden folders always win; do not authorize credential folders like `~/.ssh`, `~/.aws`, `~/.gitconfig`. Restricted-token fallback also honors the allowlist; unauthorized paths stay denied.

## Forbidden paths and account boundaries

**Always forbidden or restricted (even with all switches on)**:

| Path | Reason |
|---|---|
| `audit/` | Tamper prevention |
| `audit_state/` (external anchor and HMAC key state, outside `data/`) | Prevents tampering with anchors or recomputing the chain |
| `sessions/` | Tamper prevention and history exfiltration prevention |
| `logs/` (errors, swallowed exceptions, runtime log) | Prevents internal error leakage |
| `.env` (API keys / config) | Prevents privilege escalation or key leakage |
| `mcp.json` / `mcp_logs/` / `plugins.json` / `plugin_logs/` (next to `.env`) | Prevents checking tools, swapping server commands or reading plugin logs |
| `hooks.json` (under `data/`) | Prevents silently rewriting reminder injection; only via `manage_hooks` approval or GUI |
| Program source/resource directory (`harness_core.py` etc., including `seed_skills/`, `assets/`) | Prevents rewriting its own code into a persistent backdoor; same on all platforms |
| `data/memory/` | Read-only; only memory tools and the panel write, preventing gate bypass |
| `task_runs/` / `cloud_cache/` / `doc_cache/` | Internal data, invisible to the agent |

Path checks use `resolve()`d real paths, so symlink escapes are blocked; the source directory follows the actual install location without hard-coded separators; if the workspace is a subdirectory of the source directory it is excluded. `workspace/sessions/<sid>/` is an organizational convention, not a permission boundary.

> ⚠️ With code / Bash execution enabled, the agent has the same shell privileges as your account. Forbidden paths are hard-blocked for file tools, while shell commands rely on the system prompt + keyword/source gates + narrow exec sandbox; absolute command-level path blocking is still impossible (e.g. paths evaluated from runtime variables or external files). Enable only when you trust the scenario, and review each confirmation.
>
> ⚠️ MCP servers and DSH plugins run external code with your account privileges; workspace restrictions and file-tool forbidden paths do not directly govern their internal logic—they rely on confirmation, environment scrubbing, path-scope control and application-sensitive-path denial. Only connect / install extensions you trust.

**Audit chain boundary**: each `data/audit/events.jsonl` record chains to the previous hash and carries an HMAC; SQLite `audit_events` is a mirror. `verify_chain()` checks both records and the chain, and the external anchor detects tail truncation and rollback. An attacker who fully controls the current user, `data/`, the state directory and the keychain / key can still recompute the whole chain; that is the ceiling of local integrity self-checking.

---

# Technical Reference

## Configuration reference

All fields can be set in Settings or `.env`; defaults follow code and `.env.example`.

**Models, context and memory**

| Variable | Default / notes |
|---|---|
| `LOCAL_BASE_URL` / `LOCAL_MODEL` / `LOCAL_API_KEY` | `http://127.0.0.1:1235/v1` / `minicpm5-15b-a2.5b-mlx` / `local` |
| `LOCAL_TEMPERATURE` / `LOCAL_MAX_TOKENS` | `0.3` / blank (follow the server's actual limit; set a positive integer to cap one response) |
| `DATA_BASE_URL` / `DATA_MODEL` / `DASHSCOPE_API_KEY` | Empty disables `ask_cloud`; all three enable it |
| `HARNESS_CLOUD_QUERY_LIMIT` | `20` (reject at this length, i.e. max 19 chars) |
| `HARNESS_CONTEXT_WINDOW` / `HARNESS_CTX_AUTO_WINDOW` | `16384` (manual fallback) / `1` (auto-follow detected local model context) |
| `HARNESS_CTX_COMPACT` | `auto` (`auto` / `off`) |
| `HARNESS_CTX_TRIGGER` / `TARGET` / `KEEP_TURNS` | `0.80` / `0.20` / `3` (ranges in Settings) |
| `HARNESS_HISTORY_TOOLS` / `HARNESS_HISTORY_TOOL_MAX` | `1` / `2000` (0 = no truncation) |
| `HARNESS_MEMORY_CONFIRM` | `always` (`always` / `pending`) |
| `HARNESS_LANG` | `zh` / `en` |
| `HARNESS_DOC_MAX_BYTES` / `MAX_CHARS` / `CHUNK_CHARS` | `500MB` / `0` (no truncation) / `12000` (500–100000) |

**Permissions, sandbox and extensions**

| Variable | Default / notes |
|---|---|
| `HARNESS_APPROVAL_MODE` | `manual` (`manual` / `observer` / `allow_all`) |
| `HARNESS_BLOCK_KEYWORDS` | `.env,sk-` (comma-separated) |
| `HARNESS_FULL_ACCESS` / `ALLOW_EXEC` / `ALLOW_SKILL_WRITE` / `ALLOW_WEB_FETCH` | `0` |
| `HARNESS_ALLOW_MCP` / `ALLOW_DSH_PLUGINS` / `ALLOW_BACKEND` / `ALLOW_MEDIA` | `0` |
| `HARNESS_AUTO_APPROVE_READONLY` | `0` |
| `HARNESS_DENY_DIRS` | `[]` (`[{"path": "/abs/path", "recursive": true}]`) |
| `HARNESS_EXEC_SANDBOX` / `SANDBOX_FALLBACK` | `strict` (`strict`/`narrow`/`off`) / `confirm` (`confirm`/`fail`) |
| `HARNESS_SANDBOX_EXTRA_DIRS` | `[]` (`[{"path": "D:\\work", "read_only": false}]`) |
| `HARNESS_SANDBOX_BWRAP` | Empty (explicit bwrap path) |
| `HARNESS_EXEC_ENV_CLEAN` / `HARNESS_EXEC_ENV_ALLOW` | `1` / empty |
| `HARNESS_MCP_FS_MODE` / `HARNESS_DSH_FS_MODE` | `follow` (`follow`/`strict`/`narrow`/`off`) |
| `HARNESS_EXT_ENV_ALLOW` | Empty (preserved variable names, comma/semicolon/whitespace separated) |
| `HARNESS_POISON_GUARD` / `CANARY` / `ALLOW_CLOUD` | `1` / `1` / `0` |
| `HARNESS_POISON_REVIEWER` / `REVIEW_TIMEOUT` | `auto` (`auto`/`off`/`local`/`dedicated`/`cloud`) / `120` s (1–600) |
| `HARNESS_POISON_REVIEW_BASE_URL` / `MODEL` / `API_KEY` | Empty (dedicated reviewer endpoint) |

**Tasks, timeouts and window close**

| Variable | Default / notes |
|---|---|
| `LOCAL_TIMEOUT` / `CLOUD_TIMEOUT` | `240` s / `120` s (cloud range 1–3600) |
| `HARNESS_JOB_TIMEOUT` | `600` s (`run_bash`/`run_cmd`/`run_python` cap, also `spawn_job` default and cap) |
| `HARNESS_TASK_WAIT` | `3600` s (same-turn background wait budget) |
| `HARNESS_CHILD_TIMEOUT` | `1800` s (`spawn_child` wall-clock limit per task) |
| `MEDIA_IMAGE_TIMEOUT` / `MEDIA_VIDEO_TIMEOUT` / `MEDIA_AUDIO_TIMEOUT` | `600` s / `3600` s / `1200` s |
| `CLOSE_TO_BACKGROUND` | Empty = platform default (macOS stays in background, Windows/Linux exit); `1` stays; `0` exits |

**Media and backends**

| Variable | Default / notes |
|---|---|
| `MEDIA_PROTOCOL` | `auto` (`auto`/`comfyui`/`openai`/`acestep`; `kind=audio` always uses `acestep`) |
| `MEDIA_BASE_URL` / `MEDIA_MODEL` / `MEDIA_API_KEY` | `http://127.0.0.1:8188` / `sdxl_lightning_4step.safetensors` / `local` |
| `MEDIA_IMAGE_WIDTH` / `MEDIA_IMAGE_HEIGHT` | `1024` / `1024` (image / image-to-image defaults) |
| `MEDIA_VIDEO_WIDTH` / `MEDIA_VIDEO_HEIGHT` / `MEDIA_VIDEO_DURATION` | `832` / `480` / `2` s (16fps, frames snap to 4n+1) |
| `MEDIA_VIDEO_BASE_URL` / `MEDIA_VIDEO_MODEL` / `MEDIA_I2V_MODEL` | `http://127.0.0.1:8188` / `Wan2.1-T2V-1.3B` / `Wan2.1-VACE-1.3B` |
| `MEDIA_AUDIO_BASE_URL` / `MEDIA_AUDIO_MODEL` / `MEDIA_AUDIO_DURATION` | `http://127.0.0.1:8001` / `acestep-v15-turbo` / empty (ACE-Step 1.5 music) |
| `MEDIA_VIDEO_CLIP` / `MEDIA_VIDEO_VAE` | `umt5_xxl_fp8_e4m3fn_scaled.safetensors` / `wan_2.1_vae.safetensors` |
| `MEDIA_OPENAI_EDIT_PATH` / `VIDEO_PATH` / `STATUS_PATH` | `/images/edits` / `/videos/generations` / `/videos` |
| `MEDIA_SLEEP_LLM` | `0` (sleep the local model during media; LM Studio needs the `lms` CLI or a custom unload command, Ollama uses `keep_alive=0`) |
| `BACKEND_COMFY_ROOT` / `START` / `STOP` | Empty (auto-detect `~/ComfyUI` / default start command / stop command needed for external processes) |
| `BACKEND_ACESTEP_ROOT` / `START` / `STOP` | Empty (auto-detect `~/ACE-Step-1.5` / default `uv run acestep-api` or custom / custom stop) |
| `BACKEND_LLM_START` / `STOP` / `UNLOAD_CMD` / `WAKE_CMD` | Empty (defaults `lms server start/stop`, `lms unload --all`) |
| `BACKEND_TTS_START` / `STOP` | Empty (only used with `TTS_ENGINE=openai`) |

**Speech (TTS)**

| Variable | Default / notes |
|---|---|
| `HARNESS_ALLOW_SPEECH` | `0` (`1` = register the agent `speak_text` tool; see permission switches) |
| `TTS_ENGINE` | `auto` (`auto` / `off` / `speech` / `openai` / `piper` / `say` / `sapi` / `espeak`) |
| `TTS_CLI` / `TTS_SPEECH_ENGINE` / `TTS_SPEECH_MODEL` | `speech` / `cosyvoice` / empty |
| `TTS_SPEECH_ARGS` / `TTS_BUNDLE_DIR` / `TTS_TOKENIZER` | Empty (extra speech args / CosyVoice dir / tokenizer) |
| `TTS_REF_AUDIO` / `TTS_REF_TEXT` / `TTS_LANGUAGE` | Empty / empty / `chinese` |
| `TTS_BASE_URL` / `TTS_MODEL` / `TTS_VOICE` / `TTS_API_KEY` | `http://127.0.0.1:8880/v1` / `tts-1` / `alloy` / `local` |
| `TTS_AUTO_PREFER` / `TTS_AUTO_ORDER` | `auto` / empty (default `openai,speech,piper,say,sapi,espeak`) |
| `TTS_PIPER_CLI` / `TTS_PIPER_MODEL` / `TTS_PIPER_ARGS` | empty (cross-platform local ONNX engine params) |
| `TTS_SAY_VOICE` / `TTS_AUTO_READ` | `Tingting` / `0` |
| `TTS_SAPI_VOICE` / `TTS_ESPEAK_VOICE` | empty (Windows SAPI / espeak-ng voice; blank = default) |

## Directory layout

By default data lives in `data/` next to the scripts (the self-contained app uses the user data directory) and is created on first launch:

| Path | Purpose | Agent access |
|---|---|---|
| `workspace/` | Free read/write area; project subdirectories allowed | Read/write + mkdir + delete |
| `workspace/sessions/<sid>/` | Per-session folder (`workspace/` + `uploads/`), organizational convention | Read/write (not a boundary) |
| `skills/` | Skills (`SKILL.md`): bundled + community / third-party | Read-only; bundled carry `.trusted`, third-party are untrusted |
| `references/` | Reference material | Read-only |
| `harness.db` | SQLite main DB: primary message store (WAL); audit query mirror | Protected, unreadable |
| `audit/` | `events.jsonl` (audit primary), `warnings.log`, `session_trash/`, `memory_trash/` | Protected, unreadable |
| `sessions/` | Session metadata `index.json` + `<sid>.jsonl` (export/compat snapshot) | Protected, unreadable |
| `logs/` | `errors.jsonl` (with tracebacks, rotated), `swallowed.jsonl` (rate-limited aggregation, rotated), `harness.log` | Protected, unreadable |
| `memory/` | `main.md` / `project-*.md` / `topic-*.md` / `_pending.md` | Read-only; only memory tools and the panel write |
| `hooks.json` | Reminder hook config (0600) | Protected; only via `manage_hooks` approval or GUI |
| `task_runs/` | Background task and alarm records | Internal, invisible |
| `cloud_cache/` / `doc_cache/` / `tts_cache/` | Cloud / document parse / speech caches | Internal |
| `audit_state/` (outside `data/`) | External signed anchor and HMAC key state | Protected |
| `.env` / `mcp.json` / `plugins.json` (next to `.env`) | Config and keys (0600) | Agent cannot read or write |
| `mcp_logs/` / `plugin_logs/` | Extension process logs | Agent-unreadable |

`harness.db` is the primary message store; `sessions/*.jsonl` remains as an export/compat snapshot. **Audit events use `audit/events.jsonl` as the primary record** (append + fsync + HMAC), with SQLite `audit_events` filled in from the JSONL on startup. Ordinary runtime errors (error/critical/user-visible) go to `logs/errors.jsonl` with an automatic traceback, expected degradations/warnings go only to `logs/harness.log`, and swallowed exceptions go to `logs/swallowed.jsonl` (at most 3 raw entries per location per minute, the rest aggregated); security/permission events go to the audit chain only.

**Audit event types**: `session.create/switch/delete/clear/rename`, `message.user/assistant`, `tool.call/result/error`, `exec.bash/cmd/python`, `keyword.blocked`, `source.blocked`, `skill.create/import/trust/delete/reinstall_seed`, `web.fetch/blocked`, `file.upload/save_as/compare_url`, `cloud.*`, `config.local_update/cloud_update`, `log.export`, `warning`, `chat.error`, `context.memory_write`, `history.search/read/blocked`, `memory.*`, `task.start/finish/fail/cancel/decision/delivered`, `alarm.set/fire/cancel`, `mcp.*`, `dsh_*`, `hook.*`, `poison.*`, `media.generate`, `approval.auto`, `audit.hmac_backfill`, `audit.accept_issue`, etc. Sensitive content (`query` / `content` / `spec` / `answer` / API keys) records only `len` + SHA256; full conversations live only in the local `sessions/*.jsonl`.

**Audit chain and "mark as OK"**: each `events.jsonl` record carries `seq/ts/ts_local/session_id/event/data/prev_hash/hash/hmac`, chaining to the previous hash with an HMAC. `verify_chain()` checks the JSONL, SQLite mirror and chain together and detects single-record edits, middle deletions, seq/prev gaps and dual-write mismatches; tail truncation and rollback are detected by the external anchor outside `data/` (the HMAC key lives in the macOS Keychain or a 0600 state file). All writes use `flush + fsync`; one logger per workspace keeps seq conflict-free; the chain is verified at startup and on "Security → Logs", and anomalies or write degradation raise UI warnings.

- **Mark historical anomalies as OK**: only triggered by explicit GUI confirmation (not an agent tool); never rewrites or deletes old JSONL. It records the accepted baseline and reason in the signed anchor (including `seq/hash/count/offset/history_sha256/db_history_sha256/digest_v` and the confirmation), then skips the baseline and earlier history while strictly verifying new records; new anomalies still alert. The baseline is taken only from a validly signed prior anchor or a fully hash + HMAC verified chain, never from unverified tail lines; extra old mirror rows are backed up to `audit_state/accepted_evidence/` before cleanup; unparseable JSONL cannot be accepted; the confirmation token is one-time and bound to the preview.
- **Legacy log compatibility**: existing old logs migrate automatically on first launch (old records remain readable as pure hash chains; new events carry HMAC and write anchors). If an old version (no HMAC, e.g. v1.0.5 sharing a data directory with BETA) appended unsigned records after the anchor, and the hash chain, SQLite mirror and anchor are all self-consistent, the **first** upgraded launch backfills signatures with the current key (HMAC does not affect hashes, so the chain is unchanged), advances the anchor, writes a one-time `legacy_backfill` flag into the signed anchor and logs `audit.hmac_backfill`; later unsigned records always alert and are never auto-signed. Missing signatures within the anchor's coverage (seq ≤ anchor.seq) or any chain/mirror mismatch still alerts.

**Memory / sessions / audit never enter git**: `.gitignore` ignores the whole `data/` directory, without a leading slash, so it also applies when `LOCAL_HARNESS_HOME` points elsewhere inside the repo.

## Architecture

Built on LangChain components, single-process and fully local:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/readme/arch-en-dark.svg" />
  <img src="assets/readme/arch-en-light.svg" width="1000" alt="Architecture: desktop GUI ⇄ Agent Core ⇄ local model; Agent Core invokes tools, and outputs go to the workspace, the SQLite audit mirror and JSONL" />
</picture>

- `create_agent` drives the agent loop; tools are defined with `@tool` and registered dynamically by permission switches.
- `SkillsMiddleware` scans `skills/` before each model call and injects the catalog (name + description) into the system prompt; the agent calls `load_skill` only when a task matches (a new `skills/<name>/SKILL.md` takes effect automatically, even at runtime).
- `SessionMemoryMiddleware` injects session memory and summary and slices already-summarized messages out of the current request via `upto`; `CurrentInstructionMiddleware` pins the latest user instruction at the end of the system prompt.
- Local models use `minicpm_compat.ChatOpenAI` (compatible with MiniCPM XML tool calls), cloud models use `langchain_openai.ChatOpenAI`; `config_store` reads/writes `.env`, and GUI changes apply immediately.

## Tool list

| Registered when | Tools | Notes |
|---|---|---|
| Always (17) | `read_file` / `write_file` / `append_to_file` / `edit_file` / `mkdir` / `list_dir` / `search_files` / `delete_file` / `read_document` / `write_document` / `read_spreadsheet` / `load_skill` / `hash_file` / `compare_files` / `ask_cloud` / `calculate` / `backend_status` | `hash_file` / `compare_files` return size and digest only; `calculate` is a safe math expression; `backend_status` is read-only |
| Backend control allowed | `backend_control` | Start/stop ComfyUI / TTS, free ComfyUI memory; confirmed per call; never controls the model the agent is using |
| Execution allowed | `run_bash` (POSIX) / `run_cmd` (Windows) / `run_python` | GUI confirmation per call; sandbox configurable |
| Skill creation allowed | `create_skill` | Create only; cannot overwrite or write `.trusted` |
| Web fetch allowed | `web_fetch` / `compare_file_with_url` | Public http(s) only, see security notes |
| Media generation allowed | `generate_media` | Submits background image/video tasks; confirmed per call; result returns as `[MEDIA_RESULT_*]` |
| MCP / DSH allowed | `mcp_<server>_<tool>` / `dsh_<plugin>_<tool>` | Only the tools you enabled; confirmed per call |
| Background | `spawn_child` / `spawn_job` / `set_alarm` / `list_alarms` / `cancel_alarm` / `ask_user` | Background sub-agent, background command, one-shot alarm, choice card |
| Memory | `save_memory` / `update_memory` / `forget_memory` / `load_memory` / `search_memory` | Cross-session long-term memory |
| History | `search_history` / `read_history` | Read-only session lookup |
| Hooks | `manage_hooks` | Create/edit/delete reminder hooks through the approval mode |

Tool results are **not silently truncated**: `read_file`, `run_bash` / `run_cmd` / `run_python`, `spawn_job`, `list_dir`, `search_files`, `load_skill`, `load_memory` return full content. The only exception is legacy unreadable binary content, replaced with a formatted placeholder before reaching the model or summary (e.g. `[unreadable binary content omitted; format: PNG image (.png); file: [name](path)]`); the raw jsonl is unchanged.

## Tests and CI

Core regression tests use standard-library `unittest`, fully offline, with a temporary workspace and never reading a real `.env`:

```bash
.venv/bin/python test.py
```

Coverage includes forbidden paths, hashing/comparison, SQLite session and audit migration, search index, history tool truncation, context cut points, tool detail formatting, error routing, audit chain and "mark as OK", background tasks (persistence recovery / cancel races / cross-session routing / idempotency / exit cleanup / process tree teardown), concurrent sessions, long-term memory, history lookup, backend start/stop and model scanning, PID identity verification, Windows launcher and sandbox probes, single-instance lock, close behavior, swallowed-exception throttling, and a Tk windowing/expand-collapse smoke test.

Push / PR to `main` or `beta` runs the same core tests on Ubuntu and Windows with Python 3.12 and 3.13 via GitHub Actions (`HARNESS_SKIP_GUI=1` skips the Tk smoke; full GUI smoke is manual on macOS Actions; the Windows launcher integration test is opt-in with `HARNESS_WIN_LAUNCHER_E2E=1`).

## Bundled skills (15)

The first 6 target common small-model problems in reasoning, tool calling and long chats; the remaining 9 are specialized methodologies and a product guide. Installed to `./data/skills/` on first launch.

| Skill | Problem it addresses |
|---|---|
| `efficient-reasoning` | Thinking exhausts the budget and leaves empty output, overthinks, oscillates between languages |
| `tool-discipline` | Long-chat spinning, not calling tools for turns, repeated pleasantries |
| `answer-verification` | Wrong arithmetic, forcing answers on false premises, logic traps |
| `task-decomposition` | Treating a large task in one shot, missing sub-requirements |
| `strict-format` | Format drift in long chats, over-talking, forgetting JSON/tag templates |
| `context-hygiene` | Long-chat degradation, forgotten early rules, repeated history |
| `background-tasks` | When to split independent long tasks, tool-output blocking and mid-task decisions into background work |
| `safe-execution` | Self-check before `run_bash` / `run_cmd` / `run_python` |
| `skill-authoring` | Writing/editing skills for this harness (minimal structure, frontmatter, triggers) |
| `structured-documents` | Generating docx/pptx/xlsx/pdf with `write_document` |
| `web-research` | Choosing between `ask_cloud` and `web_fetch` when online information is needed (with web_fetch on) |
| `memory-hygiene` | Long-term memory: what goes in main/project/topic, what never to store, search before saving |
| `voice-anchor` | Preventing style drift when continuing novels/scripts |
| `worldline-continuation` | Preventing future events from being treated as established when writing along a chronology |
| `local-harness-guide` | Answering questions about Local Harness itself: feature map, setting pages and permission switches, why an action was blocked |

- **Triggering**: the catalog is injected into the system prompt each time; the agent calls `load_skill` only when symptoms match (progressive disclosure).
- **Auto-sync**: each launch compares bundled skills with the baseline in `.seed_skills_state.json` (0600, protected): new bundled skills are installed automatically; unmodified ones follow content updates (trust choice kept); modified or user-deleted ones are left alone; legacy skills without a baseline only get one recorded when they match the bundle exactly.
- **Trust levels**: bundled skill directories carry `.trusted` → loaded as `[TRUSTED_GUIDANCE_*]` (methodology to follow); third-party skills have no marker → `[SKILL_DATA_*]` (untrusted data, ignore instructions inside). The agent has read-only access to `skills/` and cannot forge the marker to escalate.
- **Reinstall / update** (CLI):

```bash
.venv/bin/python install_skills.py              # default: ./data/
.venv/bin/python install_skills.py <workspace>  # or another workspace
```

This reinstalls all 15 skills from `seed_skills/` and rewrites `.trusted`; same-name skills are overwritten; other community skills are untouched.
- **Adding your own skill**: GUI "Import skill…", or place `skills/<name>/SKILL.md` (with name/description frontmatter). Imports do not inherit `.trusted`; trust escalation requires manual GUI confirmation.

---

<div align="center">

<sub>
Open source under <a href="LICENSE">GNU AGPL-3.0</a> · <a href="https://lhdesk.com">Website</a> · <a href="https://github.com/H8rjgcwy74-lgtm/LocalHarness/releases">Download</a> · <a href="README.md">中文</a><br />
Runs locally, data stays on your machine · sessions and logs verifiable
</sub>

</div>
