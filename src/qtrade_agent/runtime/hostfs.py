from __future__ import annotations
import contextlib
import json
import os
import shutil
import tempfile
from typing import Any, Protocol

# ---------------------------------------------------------------------- 宿主文件系统(可注入假实现,开发容器里不碰真目录)
class Fs(Protocol):
    def purge_dir_contents(self, path: str) -> int: ...          # 清空目录内容(目录本身保留),返回释放字节;不存在 → 0
    def purge_prefixed(self, dir: str, prefix: str) -> int: ...   # 删 dir 下以 prefix 开头的文件
    def ensure_dir(self, path: str) -> None: ...
    def read_json(self, path: str) -> dict[str, Any]: ...
    def write_json(self, path: str, value: dict[str, Any]) -> None: ...


class RealFs:
    def read_json(self, path: str) -> dict[str, Any]:
        try:
            with open(path, "rb") as stream:
                raw = stream.read(1024 * 1024 + 1)
        except FileNotFoundError:
            return {}
        if len(raw) > 1024 * 1024:
            raise ValueError("NapCat configuration too large")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("Invalid NapCat configuration")
        return result

    def write_json(self, path: str, value: dict[str, Any]) -> None:
        # 原配置内可能含 NapCat 自有 token；原目录内原子替换，不另留凭据副本。
        parent = os.path.dirname(path)
        os.makedirs(parent, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".qtrade-config-", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def purge_dir_contents(self, path: str) -> int:
        if not os.path.isdir(path):
            return 0
        freed = 0
        for name in os.listdir(path):
            p = os.path.join(path, name)
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    for root, _dirs, files in os.walk(p):
                        for f in files:
                            with contextlib.suppress(OSError):
                                freed += os.path.getsize(os.path.join(root, f))
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    with contextlib.suppress(OSError):
                        freed += os.path.getsize(p)
                    os.remove(p)
            except OSError:
                pass
        return freed

    def purge_prefixed(self, dir: str, prefix: str) -> int:
        if not os.path.isdir(dir):
            return 0
        freed = 0
        for name in os.listdir(dir):
            if name.startswith(prefix):
                p = os.path.join(dir, name)
                with contextlib.suppress(OSError):
                    freed += os.path.getsize(p)
                    os.remove(p)
        return freed

    def ensure_dir(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)


class FakeFs:
    """内存文件系统:``files[path] = size``。"""

    def __init__(self):
        self.files: dict[str, int] = {}
        self.dirs: set[str] = set()
        self.json_files: dict[str, dict[str, Any]] = {}

    def read_json(self, path: str) -> dict[str, Any]:
        return json.loads(json.dumps(self.json_files.get(path, {})))

    def write_json(self, path: str, value: dict[str, Any]) -> None:
        payload = json.dumps(value)
        self.json_files[path] = json.loads(payload)
        self.files[path] = len(payload)

    def put(self, path: str, size: int = 1024) -> None:
        self.files[path] = size

    def purge_dir_contents(self, path: str) -> int:
        return sum(self.files.pop(p) for p in list(self.files) if p.startswith(path.rstrip("/") + "/"))

    def purge_prefixed(self, dir: str, prefix: str) -> int:
        return sum(self.files.pop(p) for p in list(self.files)
                   if os.path.dirname(p) == dir.rstrip("/") and os.path.basename(p).startswith(prefix))

    def ensure_dir(self, path: str) -> None:
        self.dirs.add(path)
