"""
harness_cli.py — 命令行入口（无图形界面时用）

    python harness_cli.py            # 默认用脚本同级的 data/
    python harness_cli.py --workspace /path/to/other

会话命令：:sessions / :new [标题] / :switch <id> / :delete <id> / :clear / :log [n] / :verify / :help / :quit
"""

from __future__ import annotations

import json
import argparse

from harness_core import (init_workspace, default_workspace, Agent, build_cloud_llm,
                          runtime_config, SUBDIRS)


def _short(sid: str | None) -> str:
    return (sid or "")[-8:]


def _print_sessions(agent: Agent):
    rows = sorted(agent.list_sessions(), key=lambda s: s.get("created_at", ""))
    active = agent.active_session_id()
    if not rows:
        print("  （无会话）")
        return
    for s in rows:
        mark = "*" if s["id"] == active else " "
        print(f" {mark} {_short(s['id'])}  {s.get('title','')}  "
              f"{s.get('message_count',0)} 条  {s.get('updated_at','')}")


def _print_help():
    print("""命令:
  :sessions          列出所有会话（* = 当前）
  :new [标题]        新建并切换到新会话
  :switch <id>       切换会话（id 可用后 8 位）
  :delete <id>       删除会话（历史归档到 audit/session_trash/）
  :clear             清空当前会话消息（归档）
  :log [n]           显示最近 n 条审计事件（默认 20）
  :verify            校验 events.jsonl 哈希链
  :help              显示本帮助
  :quit / exit / quit / q    退出""")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", default=str(default_workspace()))
    ap.add_argument("--model", default=None, help="覆盖 .env 的 LOCAL_MODEL")
    ap.add_argument("--base-url", default=None, help="覆盖 .env 的 LOCAL_BASE_URL")
    ap.add_argument("--env", default=None)
    args = ap.parse_args()

    ws = init_workspace(args.workspace)
    print(f"workspace: {ws}")
    print("分区:", ", ".join(SUBDIRS))
    cfg = runtime_config(args.env)
    if args.model:
        cfg.model = args.model
    if args.base_url:
        cfg.base_url = args.base_url
    cloud = build_cloud_llm(args.env)
    print(f"local model: {cfg.model} @ {cfg.base_url}")
    print("cloud model:", "configured" if cloud else "not configured (ask_cloud disabled)")
    agent = Agent(ws, cfg, cloud_llm=cloud)
    print(f"会话 {_short(agent.active_session_id())} 已就绪。输入任务；:help 看会话命令；exit 退出。\n")

    while True:
        try:
            text = input(f"you[{_short(agent.active_session_id())}]> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nbye")
            break

        if text.lower() in ("exit", "quit", "q"):
            break
        if not text:
            continue

        if text.startswith(":"):
            parts = text[1:].split(maxsplit=1)
            cmd = parts[0].lower() if parts else ""
            arg = parts[1].strip() if len(parts) > 1 else ""

            if cmd == "help":
                _print_help()
            elif cmd in ("quit", "exit", "q"):
                break
            elif cmd == "sessions":
                _print_sessions(agent)
            elif cmd == "new":
                meta = agent.new_session(arg or None)
                print(f"已新建并切换到会话 {_short(meta['id'])}：{meta['title']}")
            elif cmd == "switch":
                target = next((s["id"] for s in agent.list_sessions()
                               if s["id"] == arg or s["id"].endswith(arg)), None)
                if not target:
                    print("找不到该会话，用 :sessions 查看。")
                else:
                    agent.switch_session(target)
                    print(f"已切换到会话 {_short(target)}（{len(agent.history)} 条消息）")
            elif cmd == "delete":
                target = next((s["id"] for s in agent.list_sessions()
                               if s["id"] == arg or s["id"].endswith(arg)), None)
                if not target:
                    print("找不到该会话，用 :sessions 查看。")
                else:
                    ok = agent.delete_session(target)
                    print(f"删除 {'成功' if ok else '失败'}；历史已归档到 audit/session_trash/")
            elif cmd == "clear":
                agent.clear_history()
                print("当前会话消息已清空（旧消息归档）。")
            elif cmd == "log":
                try:
                    n = max(1, min(500, int(arg))) if arg else 20
                except ValueError:
                    n = 20
                for e in agent.audit_events(n):
                    data = json.dumps(e.get("data", {}), ensure_ascii=False)
                    if len(data) > 300:
                        data = data[:300] + "…"
                    print(f"[{e.get('seq','?')}] {e.get('ts_local','')} "
                          f"{e.get('event','?')} sid={_short(e.get('session_id'))} {data}")
            elif cmd == "verify":
                v = agent.verify_audit()
                print(f"审计链: {'OK' if v.get('ok') else 'FAILED'} "
                      f"events={v.get('count', 0)} {v.get('error','')}")
            else:
                print("未知命令，输入 :help 查看。")
            continue

        def prog(s):
            print(s, end="", flush=True)

        ans = agent.chat(text, on_progress=prog)
        print(f"\nagent> {ans}\n")


if __name__ == "__main__":
    main()
