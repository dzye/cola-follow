"""Fail-closed, cooperative process exclusion on a shared local filesystem."""

import fcntl
import json
import os
import tempfile
from pathlib import Path

ENV = "COLA2_WRITER_DIR"


class Fence:
    def __init__(self, path):
        self.root = Path(path)
        if (
            not self.root.is_absolute()
            or self.root.resolve() != self.root
            or not self.root.is_dir()
            or self.root.stat().st_mode & 0o077
        ):
            raise ValueError("private writer directory required")
        self.file = self.root / "owner.json"
        self.fd = os.open(
            self.root / "writer.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
        )
        try:
            if os.fstat(self.fd).st_nlink != 1:
                raise ValueError("unsafe lock")
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.close()
            raise

    def check(self):
        if self.fd is None or not os.path.samestat(
            os.fstat(self.fd), (self.root / "writer.lock").lstat()
        ):
            raise ValueError("writer lock lost")

    def read(self):
        self.check()
        if self.file.is_symlink():
            raise ValueError("unsafe owner")
        return json.loads(self.file.read_text())

    def write(self, state):
        self.check()
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False, mode="w") as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, self.file)
        fd = os.open(self.root, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def legacy_exec(path, command):
    with Fence(path) as fence:
        if fence.read()["writer"] != "legacy" or not command:
            raise ValueError("legacy fenced")
        os.set_inheritable(fence.fd, True)
        os.execvp(command[0], command)


if __name__ == "__main__":
    import sys

    legacy_exec(os.environ[ENV], sys.argv[1:])
