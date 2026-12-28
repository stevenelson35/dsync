"""Preview and journal moves for marked clone directories."""

import os
import sqlite3
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static
from textual.worker import get_current_worker

from . import clone_directory, clone_queue
from .clone_compare import _fingerprint, _member_path
from .clones import CloneError, CloneRegistry
from .tui_clone_directory import DirectoryMoveCancelled, DirectoryMovePaused
from .tui_files import DirectoryAnchor, RenameAnchor, directory_anchor


@dataclass(frozen=True)
class DirectoryMoveItem:
    member_number: int
    member_key: tuple[str, str]
    members: tuple[tuple[str, str, str | None], ...]
    old_path: str
    new_path: str
    info: os.stat_result = field(compare=False)


def _preview_all(registry: CloneRegistry, set_name: str, sources: tuple[RenameAnchor, ...],
                 destination: DirectoryAnchor) -> tuple[DirectoryMoveItem, ...]:
    if not sources or len({(source.directory, source.name) for source in sources}) != len(sources):
        raise CloneError("Choose distinct clone directories to move.")
    if any(source.directory != sources[0].directory for source in sources):
        raise CloneError("Marked entries must come from the same directory.")
    if any(not stat.S_ISDIR(source.mode) for source in sources):
        raise CloneError("Bulk clone-directory moves require only directories; do not mix files and directories.")
    if directory_anchor(destination.root) != destination:
        raise CloneError("The destination directory changed since selection.")

    members = registry.members(set_name)
    member_snapshot = tuple((member["drive_id"], member["relative_path"], member["root"]) for member in members)
    items = []
    for source in sources:
        if directory_anchor(source.directory.root) != source.directory:
            raise CloneError("A marked source directory changed since selection.")
        source_path = source.directory.root / source.name
        matches = []
        for number, member in enumerate(members, 1):
            try:
                root = _member_path(member)
            except CloneError:
                continue
            if source_path.is_relative_to(root) and source_path != root and destination.root.is_relative_to(root):
                matches.append((number, member, root))
        if len(matches) != 1:
            raise CloneError(f"Select {source.name!r} and a destination inside the same accessible clone member.")
        number, member, root = matches[0]
        old = source_path.relative_to(root).as_posix()
        new = (destination.root.relative_to(root) / source.name).as_posix()
        selected, selected_root, info = clone_directory.inspect_directory_change(
            registry, set_name, number, old, new
        )
        if ((member["drive_id"], member["relative_path"]) !=
                (selected["drive_id"], selected["relative_path"]) or selected_root != root):
            raise CloneError("Clone membership or drive mappings changed; review again.")
        expected = (source.device, source.inode, source.mode, source.size, source.mtime_ns, source.ctime_ns)
        current = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if current != expected:
            raise CloneError(f"The selected directory changed since selection: {source.name}")
        if info.st_dev != destination.device:
            raise CloneError("Clone-directory moves must stay on the clone member's filesystem.")
        items.append(DirectoryMoveItem(
            number, (selected["drive_id"], selected["relative_path"]), member_snapshot, old, new, info
        ))
    if len({item.new_path for item in items}) != len(items):
        raise CloneError("The marked directories have colliding destination paths.")
    first = items[0]
    if any(item.member_key != first.member_key or item.members != first.members for item in items):
        raise CloneError("All marked directories must be in the same clone member with unchanged mappings.")
    return tuple(items)


def _same_previews(left: tuple[tuple[RenameAnchor, DirectoryMoveItem], ...],
                   right: tuple[tuple[RenameAnchor, DirectoryMoveItem], ...]) -> bool:
    return len(left) == len(right) and all(
        old_source == new_source and old_item == new_item
        and _fingerprint(old_item.info) == _fingerprint(new_item.info)
        for (old_source, old_item), (new_source, new_item) in zip(left, right)
    )


class BulkCloneDirectoryMoveScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    BulkCloneDirectoryMoveScreen { align: center middle; }
    BulkCloneDirectoryMoveScreen #bulk-clone-directory-dialog {
        width: 90%; max-width: 100; height: 85%; max-height: 32;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    BulkCloneDirectoryMoveScreen #bulk-clone-directory-details { height: 1fr; }
    BulkCloneDirectoryMoveScreen #bulk-clone-directory-status { height: auto; max-height: 6; overflow-y: auto; }
    BulkCloneDirectoryMoveScreen #bulk-clone-directory-actions { height: auto; }
    BulkCloneDirectoryMoveScreen #bulk-clone-directory-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, sources: tuple[RenameAnchor, ...],
                 destination: DirectoryAnchor):
        super().__init__()
        self.registry_path, self.set_name = registry_path, set_name
        self.sources, self.destination = sources, destination
        self.previews: tuple[tuple[RenameAnchor, DirectoryMoveItem], ...] = ()
        self.completed: list[str] = []
        self.current_job: str | None = None
        self.running = False
        self.started = False
        self.pause_requested = threading.Event()

    def compose(self) -> ComposeResult:
        with Vertical(id="bulk-clone-directory-dialog"):
            yield Static(Text(f"Review {len(self.sources):,} marked clone directories"))
            with VerticalScroll(id="bulk-clone-directory-details"):
                yield Static(
                    "Each selected directory is tree-verified and journaled before it moves. "
                    "Only the selected member moves initially; target members require separate confirmation "
                    "under Directory moves. Existing destinations are never overwritten, and the batch stops "
                    "at the first error without undoing earlier moves."
                )
                yield Static("", id="bulk-clone-directory-list")
            yield Static("Checking all marked directories...", id="bulk-clone-directory-status")
            with Horizontal(id="bulk-clone-directory-actions"):
                yield Button("Move marked", id="bulk-clone-directory-confirm", variant="warning",
                             compact=True, disabled=True)
                yield Button("Pause", id="bulk-clone-directory-pause", compact=True, disabled=True)
                yield Button("Cancel", id="bulk-clone-directory-cancel", compact=True)

    def on_mount(self) -> None:
        self._prepare()

    @work(thread=True, exclusive=True, group="bulk-clone-directory-preview", exit_on_error=False)
    def _prepare(self) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    items = _preview_all(registry, self.set_name, self.sources, self.destination)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._preview_error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._ready, items)

    def _ready(self, items: tuple[DirectoryMoveItem, ...]) -> None:
        self.previews = tuple(zip(self.sources, items))
        details = Text()
        for source, item in self.previews:
            details.append(f"From: {source.directory.root / source.name}\n")
            details.append(f"To:   {self.destination.root / source.name}\n\n")
        details.append("Other members to queue:\n")
        for drive_id, member_path, root in items[0].members:
            if (drive_id, member_path) != items[0].member_key:
                details.append(f"  [{drive_id[:8]}] {root or '(not mapped)'} / {member_path}\n")
        self.query_one("#bulk-clone-directory-list", Static).update(details)
        self.query_one("#bulk-clone-directory-status", Static).update(
            "Ready to move; confirmation is required."
        )
        self.query_one("#bulk-clone-directory-confirm", Button).disabled = False

    def _preview_error(self, message: str) -> None:
        self.query_one("#bulk-clone-directory-status", Static).update(Text(f"Cannot prepare moves: {message}"))

    @on(Button.Pressed, "#bulk-clone-directory-confirm")
    def confirm(self) -> None:
        if not self.previews or self.running:
            return
        self.running = self.started = True
        for selector in ("#bulk-clone-directory-confirm", "#bulk-clone-directory-cancel"):
            self.query_one(selector).disabled = True
        self.query_one("#bulk-clone-directory-pause", Button).disabled = False
        self.query_one("#bulk-clone-directory-status", Static).update("Rechecking all marked directories...")
        self._move(self.previews)

    @work(thread=True, exclusive=True, group="bulk-clone-directory-move", exit_on_error=False)
    def _move(self, previews: tuple[tuple[RenameAnchor, DirectoryMoveItem], ...]) -> None:
        worker = get_current_worker()
        current: RenameAnchor | None = None
        last_report = time.monotonic()

        def checkpoint() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise DirectoryMoveCancelled()
            if self.pause_requested.is_set():
                raise DirectoryMovePaused()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying the current directory tree...")
                last_report = now

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    fresh_items = _preview_all(registry, self.set_name, self.sources, self.destination)
                    fresh = tuple(zip(self.sources, fresh_items))
                    if not _same_previews(previews, fresh):
                        raise CloneError("The selection or clone members changed; review again.")
                    for current, item in previews:
                        checkpoint()
                        self.app.call_from_thread(
                            self._status,
                            f"Moving {len(self.completed) + 1}/{len(self.sources)}: {current.name}",
                        )
                        latest = _preview_all(registry, self.set_name, (current,), self.destination)[0]
                        if not _same_previews(((current, item),), ((current, latest),)):
                            raise CloneError("The selection or clone members changed; review again.")
                        self.current_job = clone_directory.start_directory_move(
                            registry, self.set_name, item.member_number, item.old_path, item.new_path,
                            progress=checkpoint, expected_member=item.member_key,
                            expected_members=item.members, expected_stat=item.info,
                        )
                        clone_directory.finish_directory_move(registry, self.current_job, progress=checkpoint)
                        self.completed.append(current.name)
                        self.current_job = None
            finally:
                registry.close()
        except DirectoryMoveCancelled:
            return
        except DirectoryMovePaused:
            if not worker.is_cancelled:
                recovery = (
                    f" Job {self.current_job} is journaled; review it under Directory moves."
                    if self.current_job else ""
                )
                self.app.call_from_thread(
                    self._failed, f"Paused after {len(self.completed)}/{len(self.sources)} moves.{recovery}"
                )
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                location = f" at {current.name}" if current is not None else " before moving any directories"
                recovery = (
                    f" Job {self.current_job} is journaled; review it under Directory moves."
                    if self.current_job else ""
                )
                self.app.call_from_thread(
                    self._failed,
                    f"Moved {len(self.completed)}/{len(self.sources)}; stopped{location}: {exc}.{recovery}",
                )
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one("#bulk-clone-directory-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = False
        self.previews = ()
        self.query_one("#bulk-clone-directory-pause", Button).disabled = True
        self.query_one("#bulk-clone-directory-cancel", Button).disabled = False
        self._status(message)

    @on(Button.Pressed, "#bulk-clone-directory-pause")
    def pause(self) -> None:
        if self.running and not self.query_one("#bulk-clone-directory-pause", Button).disabled:
            self.pause_requested.set()
            self.query_one("#bulk-clone-directory-pause", Button).disabled = True
            self._status("Pause requested; stopping at a safe checkpoint...")

    @on(Button.Pressed, "#bulk-clone-directory-cancel")
    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(False)
