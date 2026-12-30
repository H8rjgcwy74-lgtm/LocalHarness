"""
skill_manager.py — GUI 用的技能管理（导入 / 删除 / 可信切换 / 恢复作者技能）

安全约束：
  * skill 名字只保留 A-Za-z0-9_-，杜绝 ../ 和绝对路径逃逸
  * 导入时**绝不导入 .trusted**：社区 skill 不能靠导入自我提权
  * 删除/清空走归档到 audit/skill_trash/，可追溯可找回
  * 每次变更都写审计事件（只记名字和来源，不记正文）
"""

from __future__ import annotations
import error_log

import datetime
import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any

from atomic_write import atomic_write

from skills_catalog import discover_skills, parse_frontmatter

import app_paths

HERE = Path(__file__).resolve().parent
# 种子 skill 是只读资源，打包后从 bundle 读
SEED = app_paths.resource("seed_skills")


def _safe_name(name: str) -> str:
    n = re.sub(r"[^A-Za-z0-9_-]+", "-", str(name or "")).strip("-")
    return n[:60] or "skill"


def _log(audit: Any, event: str, data: dict):
    if audit is not None:
        try:
            audit.log(event, actor="user", data=data)
        except Exception as e:
            error_log.swallow("skill_manager._log", e)


def _stamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S")


def _infer_author(path: Path) -> str:
    """SKILL.md frontmatter 没写 author 时，从正文通用推断（不按名字硬编码）。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:3000]
    except Exception:
        text = ""
    # "derived from [Name]" / "by Name" / 作者署名行
    m = re.search(r"(?:derived from|based on|author[:\s]+|by)\s+\[?([A-Z][\w .'-]{2,40})\]?", text, re.I)
    if m:
        return m.group(1).strip()
    m = re.search(r"https?://(?:x\.com|twitter\.com)/([A-Za-z0-9_]{2,30})", text)
    if m:
        return "@" + m.group(1)
    return "未知作者"


def list_skills(ws: Path) -> list[dict]:
    """列出 skill，作者一律从 SKILL.md frontmatter 的 author 字段读取。"""
    skills = discover_skills(ws)   # 已解析 frontmatter（含 author）
    for s in skills:
        s["dir_name"] = Path(s["path"]).parent.name
        if not s.get("author"):
            s["author"] = _infer_author(ws / s["path"])
    return skills


def read_skill(ws: Path, name: str, limit: int = 40000) -> str | None:
    p = ws / "skills" / _safe_name(name) / "SKILL.md"
    if not p.is_file():
        return None
    return p.read_text(encoding="utf-8", errors="replace")[:limit]


def import_skill(ws: Path, source: Path, audit: Any = None) -> dict:
    """从本地目录（含 SKILL.md）或 .md 文件导入一个 skill。"""
    source = Path(source).resolve()
    if source.is_dir():
        md = source / "SKILL.md"
    elif source.is_file() and source.suffix.lower() in (".md", ".markdown"):
        md = source
    else:
        return {"ok": False, "error": "请选择 skill 目录或 .md 文件"}
    if not md.is_file():
        return {"ok": False, "error": "目录里没有 SKILL.md"}

    meta = parse_frontmatter(md)
    fallback = source.parent.name if source.is_dir() else source.stem
    name = _safe_name(meta.get("name") or fallback)
    dst = ws / "skills" / name
    if dst.exists():
        return {"ok": False, "error": f"同名 skill 已存在：{name}"}

    dst.mkdir(parents=True, exist_ok=True)
    try:
        if source.is_dir():
            for item in source.rglob("*"):
                if not item.is_file():
                    continue
                rel = item.relative_to(source)
                if ".trusted" in rel.parts:      # 不继承信任标记
                    continue
                target = dst / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
        else:
            shutil.copy2(md, dst / "SKILL.md")
    except Exception as e:
        shutil.rmtree(dst, ignore_errors=True)
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}

    _log(audit, "skill.import", {"name": name, "source": str(source)[:200],
                                 "trusted": False})
    return {"ok": True, "name": name, "path": str(dst)}


def remove_skill(ws: Path, name: str, audit: Any = None) -> dict:
    name = _safe_name(name)
    src = ws / "skills" / name
    if not src.is_dir():
        return {"ok": False, "error": "skill 不存在"}
    trash = ws / "audit" / "skill_trash"
    trash.mkdir(parents=True, exist_ok=True)
    target = trash / f"{name}_{_stamp()}"
    try:
        shutil.move(str(src), str(target))
    except Exception as e:
        return {"ok": False, "error": str(e)[:160]}
    _log(audit, "skill.delete", {"name": name, "archived_to": target.name})
    return {"ok": True, "name": name, "archived_to": str(target)}


def set_trusted(ws: Path, name: str, trusted: bool, audit: Any = None) -> dict:
    name = _safe_name(name)
    d = ws / "skills" / name
    if not d.is_dir():
        return {"ok": False, "error": "skill 不存在"}
    marker = d / ".trusted"
    if trusted:
        marker.write_text("user-granted via GUI\n", encoding="utf-8")
    else:
        marker.unlink(missing_ok=True)
    _log(audit, "skill.trust", {"name": name, "trusted": bool(trusted)})
    return {"ok": True, "name": name, "trusted": bool(trusted)}


SEED_STATE_NAME = ".seed_skills_state.json"


def fingerprint_skill(d: Path) -> str:
    """skill 目录内容指纹（不含 .trusted，信任开关不算内容修改）。"""
    h = hashlib.sha256()
    for f in sorted(Path(d).rglob("*")):
        if f.is_file() and f.name != ".trusted":
            h.update(str(f.relative_to(d)).encode())
            h.update(f.read_bytes())
    return h.hexdigest()


def _state_path(ws: Path) -> Path:
    return Path(ws) / SEED_STATE_NAME


def _load_state(ws: Path) -> dict:
    try:
        p = _state_path(ws)
        if not p.is_file():
            return {"version": 1, "skills": {}}
        obj = json.loads(p.read_text(encoding="utf-8") or "{}")
        if not isinstance(obj, dict) or not isinstance(obj.get("skills"), dict):
            return {"version": 1, "skills": {}}
        return {"version": 1, "skills": dict(obj["skills"])}
    except Exception as e:
        error_log.swallow("skill_manager._load_state", e)
        return {"version": 1, "skills": {}}


def _save_state(ws: Path, state: dict) -> None:
    try:
        atomic_write(_state_path(ws),
                     json.dumps(state, ensure_ascii=False, indent=2), mode=0o600)
    except Exception as e:
        error_log.swallow("skill_manager._save_state", e)


def record_seed_installed(ws: Path) -> None:
    """全量安装（install_skills.py）后，把随包内置 skill 的当前内容记为基线。"""
    state = _load_state(ws)
    for md in sorted(SEED.rglob("SKILL.md")):
        src = md.parent
        try:
            state["skills"][_safe_name(src.name)] = {"sha": fingerprint_skill(src)}
        except Exception as e:
            error_log.swallow("skill_manager.record_seed_installed", e)
    _save_state(ws, state)


def reinstall_seed(ws: Path, audit: Any = None) -> dict:
    """恢复/更新作者补强 skill（带 .trusted）。不碰其他 skill。"""
    skills_dir = Path(ws) / "skills"
    if not skills_dir.exists():
        skills_dir.mkdir(parents=True)
    names: list[str] = []
    changed: list[str] = []
    state = _load_state(ws)
    for md in sorted(SEED.rglob("SKILL.md")):
        src = md.parent
        name = _safe_name(src.name)
        dst = skills_dir / name
        before = fingerprint_skill(dst) if dst.is_dir() else ""
        try:
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
            (dst / ".trusted").write_text("trusted\n", encoding="utf-8")
        except Exception:
            continue
        names.append(name)
        state["skills"][name] = {"sha": fingerprint_skill(src)}
        if fingerprint_skill(dst) != before:
            changed.append(name)
    _save_state(ws, state)
    _log(audit, "skill.reinstall_seed", {
        "count": len(names), "restored": names, "changed": changed,
    })
    return {"ok": True, "count": len(names), "names": names, "changed": changed}


def sync_seed(ws: Path, audit: Any = None) -> dict:
    """启动时同步内置 skill（不覆盖用户改动，不复活用户删掉的）。

    - 新版新增且从未安装过（状态文件无记录、磁盘也没有）→ 自动装入并写 .trusted；
    - 已安装且内容与基线一致（用户没改过）、随包版本内容变了 → 更新内容并更新基线，
      保留原信任状态（用户取消过信任的仍不写 .trusted）；
    - 用户改过内容，或基线里有记录但磁盘上被删掉 → 不碰；
    - 历史遗留（没有基线记录）：内容与随包版本完全一致才补记基线，否则视作用户改过。
    """
    skills_dir = Path(ws) / "skills"
    try:
        if not skills_dir.exists():
            skills_dir.mkdir(parents=True)
    except Exception as e:
        error_log.swallow("skill_manager.sync_seed.mkdir", e)
        return {"ok": False, "total": 0, "added": [], "updated": [],
                "recorded": [], "skipped": 0}
    state = _load_state(ws)
    recs = state["skills"]
    added: list[str] = []
    updated: list[str] = []
    recorded: list[str] = []
    skipped = 0
    total = 0
    dirty = False
    for md in sorted(SEED.rglob("SKILL.md")):
        src = md.parent
        name = _safe_name(src.name)
        dst = skills_dir / name
        try:
            bundle_fp = fingerprint_skill(src)
        except Exception:
            continue
        total += 1
        rec = recs.get(name)
        base_sha = str(rec.get("sha") or "") if isinstance(rec, dict) else ""
        if not dst.is_dir():
            if rec is not None:
                skipped += 1          # 用户主动删过 → 尊重
                continue
            try:
                shutil.copytree(src, dst)
                (dst / ".trusted").write_text("trusted\n", encoding="utf-8")
            except Exception as e:
                error_log.swallow("skill_manager.sync_seed.add", e)
                skipped += 1
                continue
            recs[name] = {"sha": bundle_fp}
            added.append(name)
            dirty = True
            continue
        try:
            cur_fp = fingerprint_skill(dst)
        except Exception:
            skipped += 1
            continue
        if not base_sha:
            if cur_fp == bundle_fp:
                recs[name] = {"sha": bundle_fp}
                recorded.append(name)
                dirty = True
            else:
                skipped += 1          # 遗留工作区且与随包不一致 → 可能被改过，不动
            continue
        if cur_fp != base_sha:
            skipped += 1              # 用户改过 → 不覆盖
            continue
        if cur_fp == bundle_fp:
            continue
        had_trusted = (dst / ".trusted").is_file()
        try:
            shutil.rmtree(dst)
            shutil.copytree(src, dst)
            if had_trusted:
                (dst / ".trusted").write_text("trusted\n", encoding="utf-8")
        except Exception as e:
            error_log.swallow("skill_manager.sync_seed.update", e)
            skipped += 1
            continue
        recs[name] = {"sha": bundle_fp}
        updated.append(name)
        dirty = True
    if dirty:
        _save_state(ws, state)
    res = {"ok": True, "total": total, "added": added, "updated": updated,
           "recorded": recorded, "skipped": skipped, "names": sorted(recs)}
    _log(audit, "skill.sync_seed", {"total": total, "added": added,
                                    "updated": updated, "recorded": len(recorded),
                                    "skipped": skipped})
    return res
