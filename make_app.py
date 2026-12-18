#!/usr/bin/env python3
"""
make_app.py — 把 Local Harness 变成"像一个应用"的启动器（跨平台）

    python3 make_app.py             # 生成本平台的启动器
    python3 make_app.py --install   # 生成后尝试安装到用户级应用目录

产物：
  macOS   Local Harness.app        双击启动，Dock 图标 = Logo，名称 = Local Harness
  Windows Local Harness.lnk        双击启动，桌面/开始菜单图标 = Logo
  Linux   Local Harness.desktop    应用菜单/停靠栏图标 = Logo

原理：不做重型打包，生成一个原生外壳，指向本文件夹里的 .venv + harness_gui.py。
      这样代码/数据/skill 仍然随文件夹走，换机器只需 bootstrap 重建 .venv。
"""

from __future__ import annotations

import base64
import os
import sys
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
APP_NAME = "Local Harness"
HI = ASSETS / "logo_hi.png"

# Windows 控制台可能是 cp1252/GBK；路径含中文时 print 不能因编码错误中断。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, OSError, ValueError):
        continue


def _need_pillow():
    try:
        from PIL import Image  # noqa: F401
    except Exception:
        print("❌ 缺少 Pillow。请先运行 bootstrap.py 安装依赖。")
        raise SystemExit(1)




def _desktop_tile(size: int = 1024):
    """Windows/Linux 桌面图标：仿 macOS 的浅灰圆角底 + 透明 logo。

    macOS 26 会自己合成这个底色，所以 macOS 仍用透明 logo.icns；
    Windows/Linux 不会，这里把同一观感烘焙进 ICO / Linux PNG。
    """
    from PIL import Image, ImageDraw, ImageFilter
    S = 1024
    margin, radius = 44, 210
    box = (margin, margin, S - margin, S - margin)
    # 自上而下的浅灰渐变，接近 macOS 自动底色
    grad = Image.new("RGBA", (S, S))
    g = ImageDraw.Draw(grad)
    c0, c1 = (246, 246, 246), (214, 214, 214)
    for y in range(S):
        t = y / (S - 1)
        c = tuple(round(c0[i] * (1 - t) + c1[i] * t) for i in range(3))
        g.line([(0, y), (S, y)], fill=c + (255,))
    # 左上柔和高光
    hl = Image.new("L", (S, S), 0)
    dh = ImageDraw.Draw(hl)
    dh.ellipse((-260, -340, 760, 520), fill=70)
    hl = hl.filter(ImageFilter.GaussianBlur(120))
    white = Image.new("RGBA", (S, S), (255, 255, 255, 0))
    white.putalpha(hl)
    grad = Image.alpha_composite(grad, Image.composite(
        white, Image.new("RGBA", (S, S), (0, 0, 0, 0)), hl.point(lambda v: 255 if v else 0)))
    # 细边
    border = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(border).rounded_rectangle(
        box, radius=radius, outline=(255, 255, 255, 90), width=3)
    grad = Image.alpha_composite(grad, border)
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, radius=radius, fill=255)
    grad.putalpha(mask)
    hi = Image.open(HI).convert("RGBA")
    target = int((S - 2 * margin) * 0.62)
    logo = hi.resize((target, target), Image.LANCZOS)
    grad.alpha_composite(logo, ((S - target) // 2, (S - target) // 2))
    return grad.resize((size, size), Image.LANCZOS) if size != S else grad


def make_png_assets():
    """从高分辨率透明源生成各平台需要的 PNG。"""
    _need_pillow()
    from PIL import Image
    if not HI.exists():
        print(f"❌ 找不到 {HI}")
        raise SystemExit(1)
    hi = Image.open(HI).convert("RGBA")
    hi.resize((180, 180), Image.LANCZOS).save(ASSETS / "logo.png")
    hi.resize((64, 64), Image.LANCZOS).save(ASSETS / "logo_icon.png")
    _desktop_tile(512).save(ASSETS / "logo_linux.png")
    print("  PNG 资源已更新")


def make_ico():
    """Windows 快捷方式用的多尺寸 ICO（带仿 macOS 浅灰底）。"""
    _need_pillow()
    tile = _desktop_tile(1024)
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    tile.save(ASSETS / "logo.ico", format="ICO", sizes=sizes)
    print(f"  {ASSETS / 'logo.ico'}")


def make_icns():
    """macOS 应用图标：iconset -> iconutil。"""
    if sys.platform != "darwin":
        print("  ICNS 只在 macOS 上生成（本平台跳过）")
        return
    iconutil = shutil.which("iconutil")
    if not iconutil:
        print("  ⚠️ 找不到 iconutil，跳过 ICNS")
        return
    _need_pillow()
    from PIL import Image
    hi = Image.open(HI).convert("RGBA")
    with tempfile.TemporaryDirectory(prefix="harness_iconset_") as td:
        iconset = Path(td) / "AppIcon.iconset"
        iconset.mkdir()
        pairs = [(16, 1), (16, 2), (32, 1), (32, 2),
                 (128, 1), (128, 2), (256, 1), (256, 2), (512, 1), (512, 2)]
        for base, scale in pairs:
            size = base * scale
            name = f"icon_{base}x{base}" + ("@2x" if scale == 2 else "") + ".png"
            hi.resize((size, size), Image.LANCZOS).save(iconset / name)
        out = ASSETS / "logo.icns"
        try:
            subprocess.check_call([iconutil, "-c", "icns", str(iconset), "-o", str(out)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            print(f"  {out}")
        except Exception as e:
            print(f"  ⚠️ ICNS 生成失败: {e}")


PLIST = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Local Harness</string>
  <key>CFBundleDisplayName</key><string>Local Harness</string>
  <key>CFBundleIdentifier</key><string>local.harness.desktop</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>Local Harness</string>
  <key>CFBundleIconFile</key><string>logo.icns</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
'''

MAC_LAUNCHER = '''#!/bin/bash
# Local Harness.app 启动器：指向本文件夹里的 .venv + harness_gui.py
HERE="$(cd "$(dirname "$0")" && pwd)"
RESOURCES="$(cd "$HERE/../Resources" && pwd)"
ROOT_REL="$(cat "$RESOURCES/root.path" 2>/dev/null)"
ROOT=""
case "$ROOT_REL" in
    /*) ROOT="$ROOT_REL" ;;
    "") ;;
    *) ROOT="$(cd "$HERE/$ROOT_REL" 2>/dev/null && pwd)" ;;
esac
if [ ! -f "$ROOT/harness_gui.py" ]; then
    ROOT="$(cd "$HERE/../../.." && pwd)"
fi

LOG="$ROOT/launcher_error.log"
# 日志目录可能因系统权限(TCC)不可写；回退到 /tmp，避免重定向失败拖垮整个启动
: > "$LOG" 2>/dev/null || LOG="/tmp/local_harness_launcher_error.log"
: > "$LOG" 2>/dev/null || LOG="/dev/null"
alert() {
    /usr/bin/osascript -e 'on run argv' -e 'display dialog (item 1 of argv) buttons {"好"} default button 1 with icon caution' -e 'end run' "$1" >/dev/null 2>&1
}
die() {
    printf '%s\n' "$1" >> "$LOG" 2>/dev/null
    alert "Local Harness 启动失败：$1 —— 详情见 launcher_error.log"
    exit 1
}

if [ ! -f "$ROOT/harness_gui.py" ]; then
    die "找不到 Local Harness 程序目录。请把整个文件夹一起移动，不要单独移动应用。"
fi
cd "$ROOT" || die "无法进入程序目录：$ROOT"

PY="$ROOT/.venv/bin/python"

# 快路径：.venv 已就绪就直接启动，完全不 source 外部脚本。
# 这样即使 Finder 双击的 app 受系统权限(TCC)限制、读不了目录里的 .sh，
# 只要依赖已装好（例如用 start.command 装过）就能正常打开前端。
if [ -x "$PY" ] && "$PY" -c "import langchain, langchain_core" >/dev/null 2>&1; then
    exec "$PY" splash.py "$@"
fi

# 慢路径：需要创建/修复环境。这里才 source ensure_python.sh 探测 Python。
# 从 Finder 双击无终端，任何失败都弹窗显示原因（细节写日志）。
source "$ROOT/ensure_python.sh" >>"$LOG" 2>&1 || die "Python 检测失败（多为联网下载失败，详见日志）"
[ -n "$PY_BOOT" ] || die "未找到 Python 3.13.15，且自动下载失败。请检查网络后重试。"

if [ ! -x "$PY" ]; then
    osascript -e 'display notification "首次启动正在安装依赖，可能需要几分钟，请稍候。" with title "Local Harness"' >/dev/null 2>&1 || true
    "$PY_BOOT" "$ROOT/bootstrap.py" >>"$LOG" 2>&1 || die "依赖安装失败（通常是网络问题）"
fi
[ -x "$PY" ] || die "虚拟环境创建失败"

if ! "$PY" -c "import langchain, langchain_core" >/dev/null 2>&1; then
    "$PY_BOOT" "$ROOT/bootstrap.py" --force >>"$LOG" 2>&1 || die "依赖修复失败"
fi
touch "$ROOT/.venv/.deps_ok" 2>/dev/null || true

exec "$PY" splash.py "$@"
'''


def make_mac_app(install: bool = False):
    if sys.platform != "darwin":
        print("  macOS .app 只在 macOS 上生成（本平台跳过）")
        return

    def build(app):
        macos = app / "Contents" / "MacOS"
        resources = app / "Contents" / "Resources"
        macos.mkdir(parents=True, exist_ok=True)
        resources.mkdir(parents=True, exist_ok=True)

        (app / "Contents" / "Info.plist").write_text(PLIST, encoding="utf-8")
        # 存相对路径：整个文件夹搬走后 .app 仍能找到程序；旧版绝对路径也兼容
        (resources / "root.path").write_text(
            os.path.relpath(ROOT, start=macos) + "\n", encoding="utf-8")
        icns = ASSETS / "logo.icns"
        if icns.exists():
            shutil.copy2(icns, resources / "logo.icns")
        launcher = macos / APP_NAME
        launcher.write_text(MAC_LAUNCHER, encoding="utf-8")
        launcher.chmod(0o755)
        print(f"  {app}")
        return app

    # 主 app：尝试删旧再建（新 bundle / 新 inode，避免 LaunchServices 缓存旧 launcher）。
    # 删不掉（如受 TCC 保护的目录）才退而就地覆盖写文件。
    app = ROOT / f"{APP_NAME}.app"
    try:
        if app.exists():
            shutil.rmtree(app)
        built = build(app)
    except Exception:
        built = build(app)  # 就地覆盖（mkdir exist_ok + write 截断）
    if install:
        dst = Path.home() / "Applications" / built.name
        if dst.parent.exists():
            try:
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(built, dst)
                print(f"  已安装到 {dst}")
            except Exception as e:
                print(f"  ⚠️ 安装到 {dst} 失败: {e}")
        else:
            print("  ⚠️ ~/Applications 不存在，跳过安装")
    return built


DESKTOP = '''[Desktop Entry]
Version=1.0
Type=Application
Name=Local Harness
GenericName=Local Agent Harness
Comment=本地优先的私密 agent 工作区
Exec={exec_path}
Path={root}
Icon={icon}
Terminal=false
Categories=Utility;Development;
StartupNotify=true
'''


def make_linux_desktop(install: bool = False):
    if sys.platform not in ("linux", "linux2"):
        print("  Linux .desktop 只在 Linux 上生成（本平台可先看模板）")
    entry = ROOT / f"{APP_NAME}.desktop"
    entry.write_text(DESKTOP.format(
        exec_path=str(ROOT / "start.sh"), root=str(ROOT),
        icon=str(ASSETS / "logo_linux.png")), encoding="utf-8")
    entry.chmod(0o755)
    print(f"  {entry}")
    if install and sys.platform.startswith("linux"):
        dst_dir = Path.home() / ".local" / "share" / "applications"
        if not dst_dir.exists():
            dst_dir.mkdir(parents=True)
        shutil.copy2(entry, dst_dir / entry.name)
        print(f"  已安装到 {dst_dir / entry.name}")


PS_CREATE_LINK = '''$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut({link})
$sc.TargetPath = {target}
$sc.WorkingDirectory = {root}
$sc.Arguments = {arguments}
$sc.IconLocation = {icon}
$sc.Description = "Local Harness - local-first private agent"
$sc.WindowStyle = {window_style}
$sc.Save()
'''


def _ps_lit(value) -> str:
    """PowerShell 单引号字符串；路径里有单引号也能正确处理。"""
    return "'" + str(value).replace("'", "''") + "'"


def win_shortcut_spec(root: Path | None = None) -> tuple[Path, str, int]:
    """返回 (目标, 参数, 窗口样式)。

    依赖装好后直接指向 pythonw.exe：双击不再出现控制台。
    还没准备环境时退回 start.bat，让首次安装过程可见。
    """
    root = root or ROOT
    pyw = root / ".venv" / "Scripts" / "pythonw.exe"
    ready = pyw.exists() and (root / ".venv" / ".deps_ok").exists()
    if ready:
        return pyw, f'"{root / "splash.py"}"', 1
    return root / "start.bat", "", 1


def _shortcut_link_path(link: Path) -> tuple[Path, Path | None]:
    """中文/非 ASCII 最终路径先写到 ASCII 临时 .lnk，再移动过去。

    某些 Windows + PowerShell 5.1 组合下 WScript.Shell.Save() 对非 ASCII
    目标路径会失败；先把 COM 的落点放在纯 ASCII 临时目录，最后用 Python
    移动，目标快捷方式内容仍由 PowerShell 正常生成。
    """
    if str(link).isascii():
        return link, None
    fd, name = tempfile.mkstemp(prefix="lh_link_", suffix=".lnk")
    os.close(fd)
    tmp = Path(name)
    tmp.unlink(missing_ok=True)
    return tmp, tmp


def _encode_shortcut_ps(ps: str) -> str:
    """把 PowerShell 脚本编码成 -EncodedCommand 参数。

    比临时 .ps1 更稳：PowerShell 5.1 对无 BOM UTF-8 按系统 ANSI（GBK）
    解码，中文路径会乱码；-EncodedCommand 固定按 UTF-16LE 传输，不受
    控制台代码页和 BOM 影响。
    """
    return base64.b64encode(ps.encode("utf-16-le")).decode("ascii")


def make_win_shortcut(install: bool = False):
    if sys.platform != "win32":
        print("  Windows .lnk 只在 Windows 上生成（本平台跳过）")
        return
    link = ROOT / f"{APP_NAME}.lnk"
    target, arguments, window_style = win_shortcut_spec()

    link_to_create, move_from = _shortcut_link_path(link)
    ps = PS_CREATE_LINK.format(
        link=_ps_lit(link_to_create), target=_ps_lit(target), root=_ps_lit(ROOT),
        arguments=_ps_lit(arguments), icon=_ps_lit(f"{ASSETS / 'logo.ico'},0"),
        window_style=window_style)
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-EncodedCommand", _encode_shortcut_ps(ps)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or "unknown PowerShell error").strip()
            raise RuntimeError(detail[:300])
        if not link_to_create.is_file():
            raise RuntimeError(f"PowerShell returned success but shortcut is missing: {link_to_create}")
        if move_from is not None:
            shutil.move(str(link_to_create), str(link))
        if not link.is_file():
            raise RuntimeError(f"shortcut move failed: {link}")
        print(f"  {link}")
    except Exception as e:
        if move_from is not None:
            try:
                link_to_create.unlink(missing_ok=True)
            except OSError:
                pass
        print(f"  ⚠️ 快捷方式生成失败: {e}")
    if install:
        desktop = Path.home() / "Desktop"
        if desktop.exists():
            shutil.copy2(link, desktop / link.name)
            print(f"  已放到桌面 {desktop / link.name}")


def main():
    print(f"== 生成 {APP_NAME} 应用启动器 ==")
    print(f"文件夹: {ROOT}")
    shortcut_only = "--shortcut-only" in sys.argv
    if not shortcut_only:
        if not ASSETS.exists():
            ASSETS.mkdir(parents=True)
        make_png_assets()
        make_ico()
        make_icns()
    if sys.platform == "darwin":
        if not shortcut_only:
            make_mac_app("--install" in sys.argv)
    elif sys.platform == "win32":
        make_win_shortcut("--install" in sys.argv)
    else:
        if not shortcut_only:
            make_linux_desktop("--install" in sys.argv)
    print("\n完成。Mac 双击 Local Harness.app；Windows 双击 Local Harness.lnk；"
          "Linux 右键 Local Harness.desktop 设为可执行后拖到停靠栏。")
    print("注意：应用外壳指向本文件夹里的程序，别把 .app/.lnk 单独搬走；"
          "换机器后先让启动器自动 bootstrap，或重新运行 make_app.py。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
