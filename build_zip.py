#!/usr/bin/env python3
"""build_zip.py — 从当前 git HEAD 生成可复现的发布源码 zip。

要点：
  * 只打包 git 跟踪文件（排除 assets/readme/）；
  * 根 README.md / README_EN.md 使用 packaging/README_light.md / README_EN_light.md 的内容；
  * 按 .gitattributes 的 eol 规则转换文本换行（*.bat/*.cmd/*.ps1/*.vbs 必须 CRLF），
    避免 Windows 批处理因 LF 换行出现标签/括号/for 解析异常；
  * 附带无本机路径的 build_info.json；
  * 固定 zip 时间戳与 build_info.built_at（取 commit 时间 UTC），便于核对哈希。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import time
import zipfile
from pathlib import Path

import app_meta

ROOT = Path(__file__).resolve().parent


def _git(*args: str, binary: bool = False):
    r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode("utf-8", "replace").strip())
    return r.stdout if binary else r.stdout.decode("utf-8")


def _eol_for(path: str) -> str:
    out = _git("check-attr", "eol", "--", path).strip()
    # 形如 "<path>: eol: crlf"；未指定时最后一段可能是 unspecified
    val = out.rsplit(": ", 1)[-1].strip().lower() if out else ""
    return val if val in ("crlf", "lf") else ""


_BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".icns", ".tif", ".tiff",
    ".pdf", ".zip", ".gz", ".tar", ".bz2", ".xz", ".7z", ".rar",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".mp4", ".m4a", ".wav", ".ogg", ".webm", ".mov", ".avi",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".class", ".jar", ".pyc", ".pyo",
    ".sqlite", ".db", ".psd", ".sketch",
}


def _is_binary(path: str, data: bytes) -> bool:
    if Path(path).suffix.lower() in _BINARY_EXTS:
        return True
    # NUL 字节是可靠的二进制信号；也保护 UTF-16 等含 NUL 的文本不被换行改写。
    return b"\x00" in data


def normalize_eol(data: bytes, eol: str, path: str = "") -> bytes:
    """按 gitattributes eol 规则转换文本换行（仅用于文本文件）。

    注意：`* text=auto eol=lf` 会让 `git check-attr eol` 对 PNG/ICO/ICNS 也返回 lf；
    因此必须跳过二进制（否则会把图标数据里的 0x0D 字节改成 0x0A，破坏文件）。
    """
    if eol not in ("crlf", "lf"):
        return data
    if _is_binary(path, data):
        return data
    text = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if eol == "crlf":
        return text.replace(b"\n", b"\r\n")
    return text


def build(output: Path | None = None) -> Path:
    commit = _git("rev-parse", "HEAD").strip()
    tree = _git("rev-parse", "HEAD^{tree}").strip()
    ts = int(_git("log", "-1", "--format=%ct").strip())
    built_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
    info = {
        "app_name": app_meta.APP_NAME,
        "version": app_meta.APP_VERSION,
        "channel": app_meta.APP_CHANNEL,
        "commit": commit,
        "tree": tree,
        "commit_ts": ts,
        "built_at": built_at,
    }
    info_bytes = (json.dumps(info, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    entries = []
    for line in _git("ls-tree", "-r", "HEAD").splitlines():
        if not line.strip():
            continue
        meta, path = line.split("\t", 1)
        mode_s = meta.split()[0]
        if path.startswith("assets/readme/"):
            continue
        if path == "README.md":
            blob = _git("show", "HEAD:packaging/README_light.md", binary=True)
        elif path == "README_EN.md":
            blob = _git("show", "HEAD:packaging/README_EN_light.md", binary=True)
        else:
            blob = _git("show", f"HEAD:{path}", binary=True)
        blob = normalize_eol(blob, _eol_for(path), path)
        entries.append((path, mode_s, blob))
    entries.append(("build_info.json", "100644", info_bytes))
    entries.sort(key=lambda x: x[0])

    if output is None:
        output = ROOT.parent / f"LocalHarnessv{app_meta.APP_VERSION}.zip"
    output = Path(output).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    # 用 UTC 拆 DOS 时间戳，避免同一 commit 在不同时区重建得到不同 zip 哈希。
    lt = time.gmtime(ts)
    date_time = (lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as z:
        for path, mode_s, blob in entries:
            zi = zipfile.ZipInfo(f"{app_meta.APP_NAME.replace(' ', '')}/" + path,
                                 date_time=date_time)
            zi.external_attr = (int(mode_s, 8) & 0xFFFF) << 16
            zi.create_system = 3
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, blob)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    print(f"zip: {output}")
    print(f"entries: {len(entries)}  bytes: {output.stat().st_size}")
    print(f"sha256: {digest}")
    return output


def main() -> int:
    ap = argparse.ArgumentParser(description="Build deterministic Local Harness release zip")
    ap.add_argument("--output", default="", help="output zip path")
    args = ap.parse_args()
    build(Path(args.output) if args.output else None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
