#!/usr/bin/env python3
"""
install_skills.py — 把随 harness 分发的作者补强 skill 安装到目标 workspace。

用法:
    python install_skills.py <workspace>          # 安装/更新全部作者 skill
    python install_skills.py <workspace> --list   # 只列出可用 skill

行为:
  * 从本脚本旁的 seed_skills/ 复制到 <workspace>/skills/
  * 每个装过去的 skill 目录写入 .trusted 标记（agent 对 skills/ 只读，无法伪造）
  * 同名 skill 会被覆盖更新（想保留自定义版本请改名，不要占用这些名字）
  * 不碰 skills/ 里其他社区 skill

安全说明:
  .trusted 只能由本脚本（harness 之外）写入。agent 的工具对 skills/ 无写权限，
  因此社区 skill 无法给自己打上 trusted 标记提权。
"""
from __future__ import annotations

import sys
import shutil
from pathlib import Path

import app_paths

HERE = Path(__file__).resolve().parent
SEED = app_paths.resource("seed_skills")


def list_skills() -> list[Path]:
    return sorted(p.parent for p in SEED.rglob("SKILL.md"))


def install(ws: Path) -> None:
    ws = ws.resolve()
    skills_dir = ws / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    dirs = list_skills()
    if not dirs:
        print("no seed skills found")
        return
    for src in dirs:
        name = src.name
        dst = skills_dir / name
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
        (dst / ".trusted").write_text("trusted\n", encoding="utf-8")
        print(f"  installed: {name}")
    try:
        import skill_manager
        skill_manager.record_seed_installed(ws)
    except Exception as e:
        print(f"  warning: baseline state not recorded: {e}")
    print(f"\n{len(dirs)} author skill(s) installed to {skills_dir}")


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    listing = "--list" in sys.argv
    if listing:
        for d in list_skills():
            print(d.name)
        return
    if not args:
        # 默认装到本脚本同级的 data/（自包含工作区）
        install(HERE / "data")
        return
    install(Path(args[0]))


if __name__ == "__main__":
    main()
