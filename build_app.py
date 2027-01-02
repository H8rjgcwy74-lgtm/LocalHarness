#!/usr/bin/env python3
"""
build_app.py — 把 Local Harness 打包成【完全自包含】的 macOS .app

与 make_app.py 的区别：
  * make_app.py 只生成一个"外壳"，运行时仍依赖本文件夹的 .venv + Python
    → 在受 TCC 保护的目录（桌面等）双击会被系统拦，因为 app 要读外部文件
  * build_app.py 用 PyInstaller 把 Python 解释器 + 全部依赖 + 资源封进 app
    → 双击时零外部依赖，不读程序文件夹任何东西，彻底避开 TCC 问题

打包后：
  * 资源（logo / seed_skills）随 bundle 走
  * 数据（.env / 会话 / 审计 / 上传）写到用户数据目录
    ~/Library/Application Support/Local Harness/（可用 LOCAL_HARNESS_HOME 覆盖）

用法：
    macOS 双击 build_app.command       # 一键构建并安装（推荐）
    .venv/bin/python build_app.py            # 生成 dist/Local Harness.app
    .venv/bin/python build_app.py --install  # 顺便装到 ~/Applications（旧版自动备份）

前提：先在 .venv 装好 pyinstaller 和 requirements.txt 的全部依赖。
"""
from __future__ import annotations

import json
import os
import sys
import shutil
import subprocess
import time
from pathlib import Path

import app_meta

ROOT = Path(__file__).resolve().parent
APP_NAME = "Local Harness"
BUILD = ROOT / "build"
DIST = ROOT / "dist"
SPEC = ROOT / "LocalHarness.spec"
ASSETS = ROOT / "assets"
SEED = ROOT / "seed_skills"

# PyInstaller 入口：splash 先画启动画面，再加载 harness_gui
ENTRY = ROOT / "splash.py"

# 需要一起打进 bundle 的纯资源
DATA_SPECS = [
    (ASSETS, "assets"),
    (SEED, "seed_skills"),
    (ROOT / "dsh_host", "dsh_host"),
]

# 动态/隐式导入，PyInstaller 静态分析可能漏掉
HIDDEN_IMPORTS = [
    "tkinter", "tkinter.ttk", "tkinter.scrolledtext", "tkinter.filedialog",
    "langchain", "langchain_core", "langchain_openai",
    "langchain.agents", "langchain.agents.middleware",
    "langgraph", "langgraph.checkpoint", "langgraph.prebuilt",
    "openai", "httpx", "httpx2", "pydantic", "dotenv",
    "markitdown", "magika", "onnxruntime",
    "pdfminer", "pdfplumber", "pypdfium2", "mammoth", "markdownify",
    "docx", "pptx", "openpyxl", "reportlab",
    "PIL", "numpy", "imageio_ffmpeg", "lxml",
    "matplotlib", "matplotlib.mathtext", "matplotlib.backends.backend_agg",
    "minicpm_compat", "skills_catalog", "audit_log", "audit_integrity", "session_store",
    "config_store", "file_bridge", "vision_bridge", "frame_sampler",
    "i18n", "skill_manager", "app_paths", "harness_core", "harness_gui",
    "session_portability",
    "md_render", "rich_render", "math_render", "theme", "tkinterdnd2", "task_runner", "memory_store",
    "cache_cleanup", "session_files", "mcp_client", "mcp_manager",
    "backends", "backend_guide", "single_instance", "dsh_plugin_manager",
    "poison_guard", "hooks", "app_meta", "app_cleanup", "updater",
    "media_gen", "ui_prefs", "tts", "websockets",
]


def check_env():
    try:
        import PyInstaller  # noqa: F401
    except Exception:
        print("❌ 缺少 PyInstaller。请先运行：.venv/bin/pip install pyinstaller")
        raise SystemExit(1)
    py = ROOT / ".venv" / "bin" / "python"
    if not py.exists():
        print("❌ 缺少 .venv。请先运行 bootstrap.py 安装依赖。")
        raise SystemExit(1)
    try:
        in_venv = Path(sys.prefix).resolve() == (ROOT / ".venv").resolve()
    except OSError:
        in_venv = False
    if not in_venv:
        print(f"❌ 请用项目 .venv 的 Python 运行 build_app.py（当前解释器: {sys.executable}）")
        raise SystemExit(1)
    if sys.platform != "darwin":
        print("⚠️ 本脚本生成 macOS .app，当前不是 macOS。")
    for src, _ in DATA_SPECS:
        if not src.exists():
            print(f"⚠️ 资源目录不存在：{src}")


def build_spec() -> str:
    datas = ",\n        ".join(
        f"(r'{src}', '{dst}')" for src, dst in DATA_SPECS if src.exists()
    )
    hidden = ",\n        ".join(f"'{m}'" for m in HIDDEN_IMPORTS)
    icns = ASSETS / "logo.icns"
    icon_line = ("icon=r'" + str(icns) + "',") if icns.exists() else "icon=None,"
    return f"""# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

block_cipher = None

datas = [
        {datas},
    ]
datas += collect_data_files('markitdown')
datas += collect_data_files('magika')
datas += collect_data_files('imageio_ffmpeg')
# tkdnd 原生库（拖放文件支持）：PyInstaller hook 不总生效，显式打包
datas += collect_data_files('tkinterdnd2')

hiddenimports = [
        {hidden},
    ]
hiddenimports += collect_submodules('langchain')
hiddenimports += collect_submodules('langchain_core')
hiddenimports += collect_submodules('langgraph')

a = Analysis(
    [r'{ENTRY}'],
    pathex=[r'{ROOT}'],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={{}},
    runtime_hooks=[],
    excludes=['torch', 'tensorflow'],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='Local Harness',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='Local Harness',
)
# 注意：不在这里用 BUNDLE()。BUNDLE 会让 bootloader 按 Contents/Frameworks 布局找 dylib，
# 我们改用纯 onedir（EXE+COLLECT），再在 build_app.py 里手动组装成 .app，
# 保持可执行文件与 _internal 同级，避免路径错乱。
"""


PLIST_APP = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Local Harness</string>
  <key>CFBundleDisplayName</key><string>Local Harness</string>
  <key>CFBundleIdentifier</key><string>local.harness.desktop</string>
  <key>CFBundleVersion</key><string>2.0</string>
  <key>CFBundleShortVersionString</key><string>2.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>Local Harness</string>
  <key>CFBundleIconFile</key><string>logo.icns</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
'''


LAUNCHER_SH = '''#!/bin/bash
# PyInstaller 的 bootloader 若发现自己位于 *.app/Contents/MacOS 会切换 bundle 模式，
# 转去 Contents/Frameworks 找 dylib 而失败。因此把真正的 onedir 放在 Resources 下，
# 这里只做一个薄转发，让 bootloader 看到的是普通路径。
DIR="$(cd "$(dirname "$0")" && pwd)"
exec "$DIR/../Resources/Local Harness/Local Harness" "$@"
'''


def _git_value(*args: str) -> str:
    if not (ROOT / ".git").exists():
        return ""
    try:
        r = subprocess.run(["git", "-C", str(ROOT), *args],
                           capture_output=True, timeout=5)
        from win_text import decode_output
        return decode_output(r.stdout).strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def build_info() -> dict:
    """写进 bundle 的构建元数据：让打包版知道自己来自哪个源码目录/提交，更新器才能重建。"""
    ts = _git_value("log", "-1", "--format=%ct")
    try:
        ts_int = int(ts) if ts else 0
    except ValueError:
        ts_int = 0
    commit = _git_value("rev-parse", "HEAD")
    tree = _git_value("rev-parse", "HEAD^{tree}")
    try:
        # 更新器应用新源码后会在源码根写 build_info.json（工作区相对 git 变脏），
        # 重新打包时要采用那份“已安装版本”的元数据，而不是旧 HEAD。
        import updater
        meta = updater.source_metadata(ROOT)
        commit = meta.get("commit") or commit
        tree = meta.get("tree") or tree
        ts_int = int(meta.get("commit_ts") or ts_int)
    except Exception as e:
        print(f"⚠️ 读取源码构建元数据失败（回退 git）: {type(e).__name__}: {e}")
    return {
        "app_name": app_meta.APP_NAME,
        "version": app_meta.APP_VERSION,
        "channel": app_meta.APP_CHANNEL,
        "commit": commit,
        "tree": tree,
        "commit_ts": ts_int,
        "source_root": str(ROOT.resolve()),
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


def write_build_info(onedir: Path) -> Path:
    """放到 PyInstaller 的 _MEIPASS 根（onedir 的 _internal，或旧版 onedir 根）。"""
    base = onedir / "_internal" if (onedir / "_internal").is_dir() else onedir
    target = base / "build_info.json"
    target.write_text(json.dumps(build_info(), ensure_ascii=False, indent=2),
                      encoding="utf-8")
    return target


def prune_unused_bundle_files(onedir: Path, platform_name: str | None = None,
                              arch: str | None = None) -> list[str]:
    """删掉 tkinterdnd2 里非本机平台的 tkdnd 目录。

    该包把每个平台的二进制都打进包；在 macOS 上保留 osx-x64 会让系统提示
    「包含与后续 macOS 不兼容的 Intel 组件」（哪怕 arm64 实际加载的是
    osx-arm64）。macOS arm64 只保留 osx-arm64 与 osx-arm64-tcl9。
    """
    tkdnd = Path(onedir) / "_internal" / "tkinterdnd2" / "tkdnd"
    if not tkdnd.is_dir():
        return []
    removed: list[str] = []
    plat = platform_name if platform_name is not None else sys.platform
    if plat == "darwin":
        import platform as _platform
        a = (arch if arch is not None else _platform.machine()).lower()
        keep = "osx-arm64" if a in ("arm64", "aarch64") else "osx-x64"
        allowed = {keep, keep + "-tcl9"}
        for d in sorted(tkdnd.iterdir()):
            if d.is_dir() and d.name not in allowed:
                shutil.rmtree(d, ignore_errors=True)
                removed.append(d.name)
    return removed


def assemble_app(onedir: Path, app: Path):
    """
    把 onedir 放进 Contents/Resources，Contents/MacOS 放薄转发脚本。
    避免 PyInstaller bootloader 的 .app 检测导致路径错乱。
    """
    macos = app / "Contents" / "MacOS"
    resources = app / "Contents" / "Resources"
    macos.mkdir(parents=True, exist_ok=True)
    resources.mkdir(parents=True, exist_ok=True)
    # onedir（exe + _internal 同级）整体放 Resources/Local Harness/
    shutil.copytree(onedir, resources / APP_NAME, dirs_exist_ok=True)
    # Contents/MacOS 放转发脚本（名字与 CFBundleExecutable 一致）
    launcher = macos / APP_NAME
    launcher.write_text(LAUNCHER_SH, encoding="utf-8")
    launcher.chmod(0o755)
    (app / "Contents" / "Info.plist").write_text(PLIST_APP, encoding="utf-8")
    icns = ASSETS / "logo.icns"
    if icns.exists():
        shutil.copy2(icns, resources / "logo.icns")
        # copy2 保留源文件的旧时间戳，Finder 会据此认为图标没变而继续用
        # 缓存的空白图标。touch 成当前时间，确保 Finder 重新读取图标。
        import os as _os
        import time as _time
        _now = _time.time()
        _os.utime(resources / "logo.icns", (_now, _now))
        _os.utime(app / "Contents" / "Info.plist", (_now, _now))
        _os.utime(app, (_now, _now))


def install_app(app: Path, dest_root: Path | None = None) -> tuple[Path, Path | None]:
    """把构建产物装成固定的 ~/Applications/Local Harness.app。

    已存在的旧版不静默跳过，也不直接删除：先改名为带时间戳的备份，再把
    新版本复制到临时目录后整体改名，避免复制中断留下半个 app。
    """
    dest_dir = dest_root or (Path.home() / "Applications")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dst = dest_dir / (APP_NAME + ".app")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    tmp = dest_dir / f".{APP_NAME}.installing-{stamp}.app"
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        # 先完整复制到临时目录，旧版在整个复制期间仍可用
        shutil.copytree(app, tmp, symlinks=True)

        backup: Path | None = None
        if dst.exists():
            backup = dest_dir / f"{APP_NAME} (backup {stamp}).app"
            n = 2
            while backup.exists():
                backup = dest_dir / f"{APP_NAME} (backup {stamp}-{n}).app"
                n += 1
            dst.rename(backup)
        try:
            tmp.rename(dst)
        except Exception:
            if backup and backup.exists() and not dst.exists():
                backup.rename(dst)
            raise
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return dst, backup


def main():
    check_env()
    print("== 打包自包含 Local Harness.app（PyInstaller onedir）==")
    print(f"入口: {ENTRY}")

    # 每次用一个全新的输出目录，避免 PyInstaller 删旧目录触发批量删除保护
    tag = time.strftime("%H%M%S")
    out_dir = DIST / f"build-{tag}"
    work_dir = BUILD / f"build-{tag}"
    onedir = out_dir / APP_NAME

    SPEC.write_text(build_spec(), encoding="utf-8")
    print(f"已生成 spec: {SPEC.name}")
    print(f"输出目录: {out_dir}")

    # PyInstaller 缓存重定向到工作区，避开 TCC 锁住的 ~/Library/Application Support
    cache = ROOT / ".pyi_cache"
    if not cache.exists():
        cache.mkdir(exist_ok=True)
    env = dict(os.environ)
    env["PYINSTALLER_CONFIG_DIR"] = str(cache)

    # 用当前解释器运行 PyInstaller，确保分析依赖的 Python 环境与 build_app.py 一致
    # （不受 .venv/bin/pyinstaller 脚本 shebang 指向其他路径的影响）。
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm",
           "--distpath", str(out_dir), "--workpath", str(work_dir), str(SPEC)]
    print("运行:", " ".join(cmd))
    ret = subprocess.call(cmd, cwd=str(ROOT), env=env)
    if ret != 0:
        print(f"❌ PyInstaller 失败（rc={ret}）")
        return ret
    if not onedir.exists():
        print(f"❌ 未生成 onedir: {onedir}")
        return 1

    pruned = prune_unused_bundle_files(onedir)
    if pruned:
        print(f"已清理非本机平台的 tkdnd 目录: {', '.join(pruned)}")

    info_path = write_build_info(onedir)
    print(f"已写入构建元数据: {info_path}")

    # 组装成 .app：默认输出到 dist 根目录；更新器用 --output-app 指定临时目标
    output_app = None
    if "--output-app" in sys.argv:
        i = sys.argv.index("--output-app")
        if i + 1 >= len(sys.argv):
            print("❌ --output-app 缺少路径参数")
            return 2
        output_app = Path(sys.argv[i + 1]).expanduser().resolve()
        if output_app.exists():
            print(f"❌ 输出路径已存在: {output_app}")
            return 1
        output_app.parent.mkdir(parents=True, exist_ok=True)
        app = output_app
    else:
        app = DIST / (APP_NAME + ".app")
        if app.exists():
            # 已存在则换名，避免删除保护
            app = DIST / f"{APP_NAME} {tag}.app"
    assemble_app(onedir, app)
    if output_app is not None:
        # 更新器的临时构建：.app 已组装完成，清掉本次 onedir/work 中间产物避免堆积
        shutil.rmtree(out_dir, ignore_errors=True)
        shutil.rmtree(work_dir, ignore_errors=True)

    print(f"\n✅ 打包完成: {app}")
    size = sum(f.stat().st_size for f in app.rglob("*") if f.is_file())
    print(f"   体积: {size / 1024 / 1024:.0f} MB")
    inner_py = list(app.rglob("libpython*"))
    print(f"   内含 Python 运行时: {'是' if inner_py else '否'}")

    installed: Path | None = None
    if "--install" in sys.argv and output_app is None:
        installed, backup = install_app(app)
        print(f"   已安装到 {installed}")
        if backup:
            print(f"   旧版本已备份为 {backup}")

    target = installed or app
    print(f"\n双击 {target} 即可，无需 .venv / 无需系统 Python。")
    print("数据写在 ~/Library/Application Support/Local Harness/。")
    if output_app is None:
        # 把最终 app 路径写到文件，便于脚本读取
        (DIST / "latest_app_path.txt").write_text(str(target), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
