"""アプリのデータディレクトリと起動中の排他制御。"""

from collections.abc import Iterator
from contextlib import contextmanager
import errno
import os
from pathlib import Path


def app_data_directory() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    if local:
        root = Path(local)
    elif os.name == "nt":
        raise OSError("LOCALAPPDATA is not set")
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return root / "CsvAutomation"


@contextmanager
def instance_lock() -> Iterator[bool]:
    """ロック取得の可否を返し、ハンドルを閉じるまで保持する。"""
    directory = app_data_directory()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "instance.lock").open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            yield False
        else:
            yield True
