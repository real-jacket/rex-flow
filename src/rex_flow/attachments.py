"""Private, read-only task inputs. Never interpret a filename as a shell command."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import stat
import tempfile

MAX_FILES = 12
MAX_BYTES = 64 * 1024 * 1024


def printable_path(value):
    # macOS screenshot names can contain a narrow no-break space before AM/PM.
    # Only normalize for validation. Keep the actual file name byte-for-byte.
    return value.replace("\u202f", " ").replace("\u00a0", " ").isprintable()


def _copy_or_check(path, remaining, target=None):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"仅支持普通文件，不能使用目录或符号链接 · {path.name}")
    if info.st_size > remaining:
        raise ValueError("附件总大小不能超过 64 MiB")
    sha = hashlib.sha256()
    size = 0
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        opened = os.fstat(src.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
            raise ValueError("附件在打开时发生变化")
        while chunk := src.read(256 * 1024):
            size += len(chunk)
            if size > remaining:
                raise ValueError("附件总大小不能超过 64 MiB")
            sha.update(chunk)
            if target is not None:
                target.write(chunk)
        if size != info.st_size or os.fstat(src.fileno()).st_mtime_ns != info.st_mtime_ns:
            raise ValueError("读取时附件已变化，请重试")
    return size, sha.hexdigest()


@contextmanager
def snapshots(directory, paths):
    """Clean up this submission only, including when the SQLite transaction fails."""
    if not paths:
        yield []
        return
    if len(paths) > MAX_FILES:
        raise ValueError(f"一次最多添加 {MAX_FILES} 个附件")
    root = directory / "briefs"
    if root.is_symlink():
        raise ValueError("简报目录不可重定向")
    folder = Path(tempfile.mkdtemp(prefix="files-", dir=root))
    try:
        result = []
        remaining = MAX_BYTES
        for i, source in enumerate(paths):
            path = Path(source).expanduser()
            if not printable_path(str(path)) or not path.name:
                raise ValueError("附件路径含有无效字符")
            dest = folder / str(i) / path.name
            dest.parent.mkdir(mode=0o700)
            with dest.open("xb") as out:
                size, sha = _copy_or_check(path, remaining, out)
                out.flush()
                os.fsync(out.fileno())
                os.fchmod(out.fileno(), 0o400)
            remaining -= size
            result.append(dict(name=path.name, path=str(dest), size=size, sha256=sha))
        yield result
    except BaseException:
        shutil.rmtree(folder)
        raise


def verify(directory, task):
    root = directory / "briefs"
    for item in task.get("attachments", ()):
        path = Path(item["path"])
        if (path.parent.parent.parent != root or not path.parent.parent.name.startswith("files-")
                or path.resolve(strict=True) != path or path.name != item["name"]
                or _copy_or_check(path, MAX_BYTES) != (item["size"], item["sha256"])):
            raise ValueError(f"任务附件已变更 · {item['name']}")
