"""Filesystem operations that must not replace an existing entry."""

import ctypes
import errno
import os
import sys

from .clones import CloneError


def rename_noreplace(directory_fd: int, old_name: str, new_name: str, *,
                     destination_fd: int | None = None) -> None:
    if sys.platform != "linux":
        raise CloneError("Safe no-replace renaming requires Linux or WSL.")
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise CloneError("Safe no-replace renaming is unavailable on this system.")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    target_fd = directory_fd if destination_fd is None else destination_fd
    if renameat2(directory_fd, os.fsencode(old_name), target_fd, os.fsencode(new_name), 1) != 0:
        number = ctypes.get_errno()
        if number == errno.EEXIST:
            raise CloneError(f"Destination already exists; nothing was overwritten: {new_name}")
        raise OSError(number, os.strerror(number))
