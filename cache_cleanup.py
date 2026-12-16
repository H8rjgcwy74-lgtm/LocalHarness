"""cache_cleanup.py — 缓存清理（磁盘可重建缓存 + 旧缩略图临时目录）

只清理由本程序产生、可安全重建的缓存，绝不碰用户数据：
  * <workspace>/doc_cache/     —— 文档解析缓存(*.txt/*.meta.json)与视频抽帧 frames/
  * 系统临时目录 lh_thumb_*     —— 旧版 _thumb() 遗留的缩略图目录（新版已改用内存生成，不再新建）

GUI 内存缓存（PhotoImage）由 harness_gui 侧单独清空，本模块不管 Tk 对象。
所有删除操作都有 try/except，任何单项失败不影响其它项、不抛异常打断 UI。
"""
from __future__ import annotations
import error_log

import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class CleanResult:
    doc_files: int = 0        # doc_cache 下删掉的文件数
    doc_dirs: int = 0         # doc_cache 下删掉的目录数（含 frames 子目录）
    temp_dirs: int = 0        # 清掉的 lh_thumb_* 临时目录数
    bytes_freed: int = 0
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = []
        if self.doc_files or self.doc_dirs:
            parts.append(f"文档缓存 {self.doc_files} 文件/{self.doc_dirs} 目录")
        if self.temp_dirs:
            parts.append(f"缩略图临时目录 {self.temp_dirs} 个")
        kb = self.bytes_freed / 1024
        size = f"{kb:.0f} KB" if kb < 1024 else f"{kb / 1024:.1f} MB"
        parts.append(f"释放 {size}")
        if self.errors:
            parts.append(f"{len(self.errors)} 项失败")
        return "，".join(parts) if parts else "没有需要清理的缓存"


def _count_tree(path: Path) -> tuple[int, int, int]:
    """统计目录里 (文件数, 目录数, 字节数)，失败返回 (0,0,0)。"""
    files = dirs = size = 0
    try:
        for p in path.rglob("*"):
            if p.is_dir():
                dirs += 1
            elif p.is_file():
                files += 1
                try:
                    size += p.stat().st_size
                except OSError:
                    pass
    except Exception as e:
        error_log.swallow("cache_cleanup._count_tree", e)
    return files, dirs, size


def clean(ws: Path) -> CleanResult:
    """清理 workspace 的 doc_cache 与系统临时目录里的 lh_thumb_*。返回统计。"""
    res = CleanResult()
    ws = Path(ws).resolve()

    # 1) 文档缓存：整个 doc_cache 目录都是可重建的（read_document/frame_sampler 会按需重建）
    doc_cache = ws / "doc_cache"
    if doc_cache.is_dir():
        files, dirs, size = _count_tree(doc_cache)
        try:
            shutil.rmtree(doc_cache)
            res.doc_files += files
            res.doc_dirs += dirs + 1   # +1 为 doc_cache 根目录自身
            res.bytes_freed += size
        except Exception as e:
            res.errors.append(f"doc_cache: {type(e).__name__}")

    # 2) 旧版缩略图临时目录：只删 lh_thumb_ 前缀且确实是目录的项
    try:
        tmp_root = Path(tempfile.gettempdir())
        for d in tmp_root.glob("lh_thumb_*"):
            if not d.is_dir():
                continue
            files, dirs, size = _count_tree(d)
            try:
                shutil.rmtree(d)
                res.temp_dirs += 1
                res.bytes_freed += size
            except Exception as e:
                res.errors.append(f"{d.name}: {type(e).__name__}")
    except Exception as e:
        res.errors.append(f"temp scan: {type(e).__name__}")

    return res
