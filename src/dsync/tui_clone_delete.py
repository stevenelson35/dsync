"""Review local or clone-wide deletion of a regular clone file."""

import os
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
from textual.widgets import Button, Input, Static
from textual.worker import get_current_worker

from . import clone_delete, clone_queue, clone_rename
from .clone_compare import _fingerprint, _member_path
from .clones import CloneError, CloneRegistry
from .tui_clone_quarantine import QuarantineCancelled, _rename_local_clone, original_name
from .tui_clone_rename import CloneRenamePreview, _preview
from .tui_files import RenameAnchor, _check_registry_path


def _check_original_conflicts(registry: CloneRegistry, set_name: str,
                              preview: CloneRenamePreview, original: str) -> None:
    members = registry.members(set_name)
    snapshot = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members)
    if snapshot != preview.members:
        raise CloneError("Clone membership or mappings changed since preview.")
    set_id = registry.get_set(set_name)["id"]
    old = clone_rename._relative(preview.path)
    original_path = clone_rename._new_path(old, original)
    clone_rename._check_other_sets(registry, set_id, members, old, original_path)
    clone_rename._check_pending(registry, set_id, members, old, original_path)


def _delete_local(registry: CloneRegistry, set_name: str, anchor: RenameAnchor,
                  preview: CloneRenamePreview, progress: Callable[[], None]) -> None:
    """Stage a quarantined file, then unlink only its verified local copy."""
    original = original_name(anchor.name)
    if original is None or original_name(preview.new_name) != original:
        raise CloneError("Only a quarantined regular file can be permanently deleted.")
    if os.unlink not in os.supports_dir_fd:
        raise CloneError("Safe deletion requires directory-relative unlink support.")
    source = anchor.directory.root / anchor.name
    staging = anchor.directory.root / preview.new_name
    attempted = False
    try:
        old = clone_rename._relative(preview.path)
        original_path = clone_rename._new_path(old, original)
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            _check_original_conflicts(registry, set_name, preview, original)
        with clone_rename._parent(anchor.directory.root, ()) as fd:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != (anchor.directory.device, anchor.directory.inode):
                raise CloneError("The source directory changed since preview.")
            before, digest = clone_rename._hash_at(fd, anchor.name, progress)
            expected = (anchor.device, anchor.inode, anchor.mode, anchor.size, anchor.mtime_ns, anchor.ctime_ns)
            actual = (before.st_dev, before.st_ino, before.st_mode, before.st_size,
                      before.st_mtime_ns, before.st_ctime_ns)
            if actual != expected:
                raise CloneError("The selected file changed since preview.")

        _rename_local_clone(registry, set_name, anchor, preview, progress)
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            members = registry.members(set_name)
            snapshot = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members)
            if snapshot != preview.members:
                raise CloneError("Clone membership or mappings changed since preview.")
            member = members[preview.member_number - 1]
            root = _member_path(member)
            root_info = root.stat()
            old = clone_rename._relative(preview.path)
            staged = clone_rename._new_path(old, preview.new_name)
            set_id = registry.get_set(set_name)["id"]
            clone_rename._check_other_sets(registry, set_id, members, old, staged)
            clone_rename._check_pending(registry, set_id, members, old, staged)
            clone_rename._check_pending(registry, set_id, members, old, original_path)
            _check_registry_path(registry, root / staged, False)
            with clone_rename._parent(root, staged.parts[:-1]) as fd:
                parent_info = os.fstat(fd)
                if (parent_info.st_dev, parent_info.st_ino) != (anchor.directory.device, anchor.directory.inode):
                    raise CloneError("The source directory changed during deletion.")
                verified, actual_digest = clone_rename._hash_at(fd, staged.name, progress)
                if ((verified.st_dev, verified.st_ino) != (anchor.device, anchor.inode)
                        or verified.st_size != anchor.size or actual_digest != digest):
                    raise CloneError("The staged file changed; it was not deleted.")
                clone_rename._check_parent(root, staged.parts[:-1], fd)
                current_root = _member_path(member)
                current_info = current_root.stat()
                if current_root != root or (current_info.st_dev, current_info.st_ino) != (
                    root_info.st_dev, root_info.st_ino
                ):
                    raise CloneError("The clone directory changed during deletion.")
                current = clone_rename._stat_at(fd, staged.name)
                if current is None or _fingerprint(current) != _fingerprint(verified):
                    raise CloneError("The staged file changed before deletion.")
                attempted = True
                os.unlink(staged.name, dir_fd=fd)
                os.fsync(fd)
                clone_rename._check_parent(root, staged.parts[:-1], fd)
                current_root = _member_path(member)
                current_info = current_root.stat()
                if current_root != root or (current_info.st_dev, current_info.st_ino) != (
                    root_info.st_dev, root_info.st_ino
                ):
                    raise CloneError("The clone directory changed during deletion.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        if attempted:
            outcome = "Deletion may have completed; check the staged name."
        else:
            outcome = "No deletion was attempted; check both quarantine names."
        raise CloneError(f"Cannot permanently delete: {exc} {outcome} Source: {source}; staging: {staging}") from exc


class CloneDeleteScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CloneDeleteScreen { align: center middle; }
    CloneDeleteScreen #delete-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $error; padding: 1 2;
    }
    CloneDeleteScreen #delete-details-scroll { height: 1fr; }
    CloneDeleteScreen #delete-status { height: auto; max-height: 5; overflow-y: auto; }
    CloneDeleteScreen #delete-actions { height: auto; }
    CloneDeleteScreen #delete-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, anchor: RenameAnchor):
        super().__init__()
        original = original_name(anchor.name)
        self.registry_path, self.set_name, self.anchor = registry_path, set_name, anchor
        self.ordinary = original is None
        self.staging_name = f".dsync-quarantine-{uuid.uuid4().hex}--{original or anchor.name}"
        self.preview: CloneRenamePreview | None = None
        self.running = False
        self.started = False
        self.queued_id: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="delete-dialog"):
            yield Static("Queue ordinary file deletion" if self.ordinary else "Delete or queue quarantined file")
            with VerticalScroll(id="delete-details-scroll"):
                yield Static(
                    "Queueing records a deletion for all clone members without changing files. Applying it under "
                    "Deletions permanently deletes exact-content copies and requires separate confirmation."
                    if self.ordinary else
                    "IRREVERSIBLE: Local deletion permanently deletes only the selected copy, without a recycle bin. "
                    "Alternatively, queue deletion for all clone members; queueing changes no files and applying "
                    "requires separate confirmation.",
                    id="delete-warning",
                )
                yield Static("Loading preview...", id="delete-details")
            yield Static(
                "Type QUEUE to queue all members:" if self.ordinary
                else "Type DELETE for local deletion, or QUEUE to queue all members:"
            )
            yield Input(
                placeholder="QUEUE" if self.ordinary else "DELETE or QUEUE",
                id="delete-confirmation",
            )
            yield Static("", id="delete-status")
            with Horizontal(id="delete-actions"):
                yield Button(
                    "Local delete unavailable" if self.ordinary else "Permanently delete",
                    id="delete-confirm", variant="error", compact=True,
                    disabled=True,
                )
                yield Button("Queue clones", id="delete-queue", variant="warning", compact=True, disabled=True)
                yield Button("Cancel", id="delete-cancel", compact=True)

    def on_mount(self) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                preview = _preview(registry, self.set_name, self.anchor, self.staging_name)
                original = original_name(self.anchor.name)
                if self.ordinary != (original is None):
                    raise CloneError("The selected file type changed; review again.")
                if self.ordinary:
                    clone_delete.inspect_deletion(
                        registry, self.set_name, preview.member_number, preview.path, ordinary=True
                    )
                else:
                    _check_original_conflicts(registry, self.set_name, preview, original)
                members = registry.members(self.set_name)
                self.preview = preview
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#delete-details", Static).update(Text(str(exc)))
            return
        self.query_one("#delete-details", Static).update(Text(
            f"Selected: {self.anchor.directory.root / self.anchor.name}\n"
            f"{'Temporary staging name' if self.ordinary else 'Temporary quarantine name'}: "
            f"{self.anchor.directory.root / self.staging_name}\n"
            f"Size: {self.preview.info.st_size:,} bytes. If interrupted, check both names.\n"
            "Queueing includes these members:\n" + "\n".join(
                f"  {member['drive_name']} [{member['drive_id'][:8]}]: "
                f"{member['root'] or '(not mapped)'} / {member['relative_path']}" for member in members
            )
        ))

    @on(Input.Changed, "#delete-confirmation")
    def confirmation_changed(self) -> None:
        self.query_one("#delete-confirm", Button).disabled = (
            self.ordinary or self.running or self.preview is None
            or self.query_one("#delete-confirmation", Input).value != "DELETE"
        )
        self.query_one("#delete-queue", Button).disabled = (
            self.running or self.preview is None or self.query_one("#delete-confirmation", Input).value != "QUEUE"
        )

    @on(Button.Pressed, "#delete-confirm")
    def confirm(self) -> None:
        if (self.ordinary or self.running or self.preview is None
                or self.query_one("#delete-confirmation", Input).value != "DELETE"):
            return
        self.running = True
        self.started = True
        for selector in ("#delete-confirmation", "#delete-confirm", "#delete-queue", "#delete-cancel"):
            self.query_one(selector).disabled = True
        self._status("Verifying file before deletion...")
        self._run(self.preview)

    @on(Button.Pressed, "#delete-queue")
    def queue(self) -> None:
        if (self.running or self.preview is None
                or self.query_one("#delete-confirmation", Input).value != "QUEUE"):
            return
        self.running = True
        self.started = True
        for selector in ("#delete-confirmation", "#delete-confirm", "#delete-queue", "#delete-cancel"):
            self.query_one(selector).disabled = True
        self._status("Verifying file before queueing...")
        self._queue(self.preview)

    @work(thread=True, exclusive=True, group="clone-delete", exit_on_error=False)
    def _queue(self, preview: CloneRenamePreview) -> None:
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
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    fresh = _preview(registry, self.set_name, self.anchor, self.staging_name)
                    if fresh != preview or _fingerprint(fresh.info) != _fingerprint(preview.info):
                        raise CloneError("The selection or clone members changed; review again.")
                    deletion_id = clone_delete.queue_deletion(
                        registry, self.set_name, preview.member_number, preview.path, progress,
                        expected_member=preview.member_key, expected_stat=preview.info,
                        expected_members=preview.members, ordinary=self.ordinary,
                    )
            finally:
                registry.close()
        except QuarantineCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, str(exc))
            return
        if not worker.is_cancelled:
            self.queued_id = deletion_id
            self.app.call_from_thread(self.dismiss, False)

    @work(thread=True, exclusive=True, group="clone-delete", exit_on_error=False)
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
                    fresh = _preview(registry, self.set_name, self.anchor, self.staging_name)
                    if fresh != preview or _fingerprint(fresh.info) != _fingerprint(preview.info):
                        raise CloneError("The selection or clone members changed; review again.")
                    _delete_local(registry, self.set_name, self.anchor, preview, progress)
            finally:
                registry.close()
        except QuarantineCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one("#delete-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = False
        self.preview = None
        self.query_one("#delete-queue", Button).disabled = True
        self.query_one("#delete-cancel", Button).disabled = False
        self._status(message)

    @on(Button.Pressed, "#delete-cancel")
    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(False)
