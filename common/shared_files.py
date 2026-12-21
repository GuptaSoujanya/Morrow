"""Short, cross-process transactions for files shared by parallel bot runs."""

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Union

from . import os_compat


@contextmanager
def locked_file(path: Union[str, Path]) -> Iterator[Path]:
    """Lock a stable sidecar, including across atomic replacements of the data file."""
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(str(target.with_name(".%s.lock" % target.name)),
                         os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os_compat.lock(descriptor)
        yield target
    finally:
        os.close(descriptor)


def atomic_write_text(path: Union[str, Path], text: str, *, newline: str | None = None) -> None:
    """Publish a complete UTF-8 file; callers lock around read/modify/write steps."""
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = os_compat.file_mode(target)
    except FileNotFoundError:
        mode = 0o600
    descriptor, temporary = tempfile.mkstemp(prefix=".%s-" % target.name, dir=str(target.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline=newline) as handle:
            os_compat.chmod(temporary, mode, fd=handle.fileno())
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os_compat.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
