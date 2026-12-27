"""Safe rsync orchestration."""

import codecs
import locale
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .compare import Differences
from .inventory import marker


class SyncError(Exception):
    pass


@dataclass
class SyncResult:
    command: list[str]
    returncode: int
    output: str


def _device(path: Path) -> int:
    return os.stat(path).st_dev


def _filesystem(path: Path) -> tuple[str, str]:
    completed = subprocess.run(
        ["findmnt", "--target", str(path), "--noheadings", "--output", "FSTYPE,SOURCE"],
        text=True,
        capture_output=True,
    )
    fields = completed.stdout.strip().split(maxsplit=1)
    return (fields + ["", ""])[:2] if completed.returncode == 0 else ("", "")


def _rsync_command(source: Path, target: Path, *, apply: bool, checksum: bool,
                   delete: bool, verify: bool) -> list[str]:
    if not shutil.which("rsync"):
        raise SyncError("rsync is not installed.")
    marker(source)
    marker(target)
    if source.resolve() == target.resolve():
        raise SyncError("Source and target resolve to the same directory.")
    if _device(source) == _device(target):
        raise SyncError("Source and target are currently on the same filesystem; mount separate drives.")
    if marker(source)["id"] == marker(target)["id"]:
        raise SyncError("Refusing to synchronize roots with the same dsync drive marker.")
    source_arg = str(source.resolve()).rstrip("/") + "/"
    target_arg = str(target.resolve()).rstrip("/") + "/"
    target_type, target_fs_path = _filesystem(target)
    drvfs = target_type == "9p" and (
        ":" in target_fs_path or target_fs_path.startswith("\\\\")
    )
    archive_flags = "-r" if drvfs else "-rt"
    command = ["rsync", archive_flags, "--itemize-changes", "--human-readable",
               "--protect-args", "--exclude=/.dsync/"]
    if not apply:
        command.extend(["--dry-run", "--verbose"])
    if checksum or drvfs:
        command.append("--checksum")
    command.append("--modify-window=2")
    if verify:
        command.append("--partial")
    if delete:
        command.append("--delete")
    command.extend([source_arg, target_arg])
    return command


def run(source: Path, target: Path, *, apply: bool = False, checksum: bool = False,
        delete: bool = False, progress: Callable[[str], None] | None = None) -> SyncResult:
    command = _rsync_command(source, target, apply=apply, checksum=checksum, delete=delete,
                             verify=apply)
    if progress:
        command[1:1] = ["--info=progress2", "--outbuf=L"]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
            assert process.stdout is not None
            decoder = codecs.getincrementaldecoder(locale.getpreferredencoding(False))(errors="replace")
            pending = ""
            while chunk := process.stdout.read1(8192):
                pending += decoder.decode(chunk)
                while match := re.search(r"[\r\n]", pending):
                    line, pending = pending[:match.start()], pending[match.end():]
                    if line:
                        progress(line + "\n")
            pending += decoder.decode(b"", final=True)
            if pending:
                progress(pending + "\n")
            returncode = process.wait()
        if returncode:
            raise SyncError(f"rsync failed with status {returncode}; see the output above.")
        return SyncResult(command, returncode, "")
    completed = subprocess.run(command, text=True, capture_output=True)
    output = completed.stdout + completed.stderr
    if completed.returncode:
        raise SyncError(f"rsync failed with status {completed.returncode}:\n{output}")
    return SyncResult(command, completed.returncode, output)


def assert_synced(differences: Differences, *, delete: bool) -> None:
    unresolved = differences.only_source + differences.different
    if delete:
        unresolved += differences.only_target
    if unresolved:
        raise SyncError(
            f"Post-sync verification found {len(unresolved)} unresolved file(s). "
            "Run a full scan and compare before treating the mirror as complete."
        )
