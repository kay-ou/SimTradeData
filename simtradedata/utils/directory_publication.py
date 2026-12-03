"""Publish prepared directories with recovery after an interrupted rename."""

from contextlib import contextmanager
from pathlib import Path
import shutil


def recover_directory(target):
    """Call under the destination lock before preparing another export."""
    target = Path(target)
    previous = target.with_name("." + target.name + ".previous")
    if target.is_symlink() or previous.is_symlink():
        raise ValueError("Publication directories cannot be symbolic links")
    if previous.exists():
        if target.exists():
            shutil.rmtree(previous)
        else:
            previous.rename(target)


@contextmanager
def directory_publication(prepared, target):
    target = Path(target)
    recover_directory(target)
    previous = target.with_name("." + target.name + ".previous")
    had_previous = target.exists()
    if had_previous:
        target.rename(previous)
    promoted = False
    try:
        Path(prepared).rename(target)
        promoted = True
        yield
    except BaseException:
        if promoted:
            shutil.rmtree(target)
        if had_previous:
            previous.rename(target)
        raise
    else:
        if had_previous:
            shutil.rmtree(previous, ignore_errors=True)
