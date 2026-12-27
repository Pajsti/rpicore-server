"""Small files that must survive a power cut."""
from __future__ import annotations

import os
import shutil
from pathlib import Path


def write_atomic(path: Path, text: str, mode: int | None = None, sync: bool = True) -> None:
    """Replace *path* in one step: after a crash there is the old or the new content, never half of it.

    *mode* sets the permissions, otherwise an existing file keeps its own. *sync* waits until the data is
    really on the card; leave it out for writes that happen often and may get lost.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        if mode is not None:
            os.chmod(tmp, mode)
        elif path.exists():
            shutil.copymode(path, tmp)
        f.write(text)
        f.flush()
        if sync:
            os.fsync(f.fileno())
    os.replace(tmp, path)
