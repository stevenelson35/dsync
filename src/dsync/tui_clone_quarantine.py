"""Reversibly quarantine a clone file by renaming it locally."""

import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Callable

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static
from textual.worker import get_current_worker

from . import clone_queue, clone_rename
from .clone_compare import _fingerprint, _member_path
from .clones import CloneError, CloneRegistry
from .safe_fs import rename_noreplace
from .tui_clone_rename import CloneRenamePreview, _preview
from .tui_files import RenameAnchor, _check_registry_path, directory_parts


_NAME = re.compile(r"\.dsync-quarantine-[0-9a-f]{32}--(.+)", re.DOTALL)


def original_name(name: str) -> str | None:
    match = _NAME.fullmatch(name)
    if match is None:
        return None
    try:
        parts = directory_parts(match.group(1))
    except CloneError:
        return None
    return parts[0] if len(parts) == 1 else None


def quarantine_name(anchor: RenameAnchor) -> str:
    if original_name(anchor.name) is not None:
        raise CloneError("This file is already quarantined; restore it instead.")
    name = f".dsync-quarantine-{uuid.uuid4().hex}--{anchor.name}"
    try:
        limit = os.pathconf(anchor.directory.root, "PC_NAME_MAX")
    except (OSError, ValueError) as exc:
        raise CloneError(f"Cannot determine the directory's filename limit: {exc}") from exc
    if limit >= 0 and len(os.fsencode(name)) > limit:
        raise CloneError("The filename is too long to quarantine while preserving its original name.")
    return name


class QuarantineCancelled(Exception):
    pass


def _rename_local_clone(registry: CloneRegistry, set_name: str, anchor: RenameAnchor,
                        preview: CloneRenamePreview, progress: Callable[[], None]) -> Path:
    """Rename exactly the selected copy without creating propagation jobs."""
    renamed = False
    try:
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            members = registry.members(set_name)
            snapshot = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members)
            if snapshot != preview.members:
                raise CloneError("Clone membership or mappings changed since preview; review again.")
            member = members[preview.member_number - 1]
            if (member["drive_id"], member["relative_path"]) != preview.member_key:
                raise CloneError("Clone membership changed since preview; review again.")
            root = _member_path(member)
            root_info = root.stat()
            old = clone_rename._relative(preview.path)
            new = clone_rename._new_path(old, preview.new_name)
            _check_registry_path(registry, root / old, False)
            _check_registry_path(registry, root / new, False)
            set_id = registry.get_set(set_name)["id"]
            clone_rename._check_other_sets(registry, set_id, members, old, new)
            clone_rename._check_pending(registry, set_id, members, old, new)
            with clone_rename._parent(root, old.parts[:-1]) as fd:
                directory_info = os.fstat(fd)
                if (directory_info.st_dev, directory_info.st_ino) != (
                    anchor.directory.device, anchor.directory.inode
                ):
                    raise CloneError("The source directory changed since preview.")
                if clone_rename._stat_at(fd, new.name) is not None:
                    raise CloneError("Destination already exists; nothing was overwritten.")
                before, digest = clone_rename._hash_at(fd, old.name, progress)
                expected = (anchor.device, anchor.inode, anchor.mode, anchor.size, anchor.mtime_ns, anchor.ctime_ns)
                actual = (before.st_dev, before.st_ino, before.st_mode, before.st_size,
                          before.st_mtime_ns, before.st_ctime_ns)
                if actual != expected:
                    raise CloneError("The selected file changed since preview.")
                clone_rename._check_parent(root, old.parts[:-1], fd)
                current = clone_rename._stat_at(fd, old.name)
                if current is None or _fingerprint(current) != _fingerprint(before):
                    raise CloneError("The selected file changed before renaming.")
                rename_noreplace(fd, old.name, new.name)
                renamed = True
                after, actual_digest = clone_rename._hash_at(fd, new.name, progress)
                if ((after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
                        or after.st_size != before.st_size or actual_digest != digest):
                    raise CloneError("The renamed file changed during verification.")
                os.fsync(fd)
                clone_rename._check_parent(root, old.parts[:-1], fd)
            current_root = _member_path(member)
            current_info = current_root.stat()
            if current_root != root or (current_info.st_dev, current_info.st_ino) != (
                root_info.st_dev, root_info.st_ino
            ):
                raise CloneError("The clone directory changed during the operation.")
        return root / new
    except (CloneError, sqlite3.Error, OSError) as exc:
        outcome = ("The rename may have completed; check both names." if renamed
                   else "No rename was performed.")
        raise CloneError(f"Cannot quarantine or restore: {exc} {outcome}") from exc


class CloneQuarantineScreen(ModalScreen[Path | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CloneQuarantineScreen { align: center middle; }
    CloneQuarantineScreen #quarantine-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    CloneQuarantineScreen #quarantine-details-scroll { height: 1fr; }
    CloneQuarantineScreen #quarantine-status { height: auto; max-height: 6; overflow-y: auto; }
    CloneQuarantineScreen #quarantine-actions { height: auto; }
    CloneQuarantineScreen #quarantine-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, anchor: RenameAnchor):
        super().__init__()
        self.registry_path, self.set_name, self.anchor = registry_path, set_name, anchor
        restored = original_name(anchor.name)
        self.restoring = restored is not None
        self.new_name = restored if restored is not None else quarantine_name(anchor)
        self.preview: CloneRenamePreview | None = None
        self.running = False

    def compose(self) -> ComposeResult:
        with Vertical(id="quarantine-dialog"):
            yield Static("Review local restore" if self.restoring else "Review local quarantine")
            with VerticalScroll(id="quarantine-details-scroll"):
                yield Static(
                    "This only renames the selected copy in the same directory. It does not delete data, "
                    "free space, change other clone members, or create a propagation job. "
                    "Quarantined files remain visible to dsync comparisons.",
                    id="quarantine-warning",
                )
                yield Static("Loading preview...", id="quarantine-details")
            yield Static("", id="quarantine-status")
            with Horizontal(id="quarantine-actions"):
                yield Button("Restore" if self.restoring else "Quarantine", id="quarantine-confirm",
                             variant="warning", compact=True, disabled=True)
                yield Button("Cancel", id="quarantine-cancel", compact=True)

    def on_mount(self) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                self.preview = _preview(registry, self.set_name, self.anchor, self.new_name)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#quarantine-details", Static).update(Text(str(exc)))
            return
        self.query_one("#quarantine-details", Static).update(Text(
            f"From: {self.anchor.directory.root / self.anchor.name}\n"
            f"To: {self.anchor.directory.root / self.new_name}\n"
            f"Selected member only; {self.preview.info.st_size:,} bytes. Existing names are never overwritten."
        ))
        self.query_one("#quarantine-confirm", Button).disabled = False

    @on(Button.Pressed, "#quarantine-confirm")
    def confirm(self) -> None:
        if self.running or self.preview is None:
            return
        self.running = True
        self.query_one("#quarantine-confirm", Button).disabled = True
        self.query_one("#quarantine-cancel", Button).disabled = True
        self._status("Verifying source...")
        self._run(self.preview)

    @work(thread=True, exclusive=True, group="clone-quarantine", exit_on_error=False)
    def _run(self, preview: CloneRenamePreview) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def progress() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise QuarantineCancelled()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying the file...")
                last_report = now

        try:
            progress()
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    fresh = _preview(registry, self.set_name, self.anchor, self.new_name)
                    if fresh != preview or _fingerprint(fresh.info) != _fingerprint(preview.info):
                        raise CloneError("The selection or clone members changed; review again.")
                    path = _rename_local_clone(registry, self.set_name, self.anchor, preview, progress)
            finally:
                registry.close()
        except QuarantineCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, path)

    def _status(self, message: str) -> None:
        self.query_one("#quarantine-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = False
        self.preview = None
        self.query_one("#quarantine-cancel", Button).disabled = False
        self._status(message)

    @on(Button.Pressed, "#quarantine-cancel")
    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(None)
