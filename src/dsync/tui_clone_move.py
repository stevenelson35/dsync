"""Preview and journal moving a browser file within a clone member."""

import os
import sqlite3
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

from . import clone_queue, clone_rename
from .clone_compare import _fingerprint, _member_path
from .clones import CloneError, CloneRegistry
from .tui_files import DirectoryAnchor, RenameAnchor, directory_anchor


@dataclass(frozen=True)
class CloneMovePreview:
    member_number: int
    member_key: tuple[str, str]
    members: tuple[tuple[str, str, str | None], ...]
    source: str
    destination: str
    info: os.stat_result = field(compare=False)
    destination_info: os.stat_result = field(compare=False)
    description: str


def _preview(registry: CloneRegistry, set_name: str, source: RenameAnchor,
             destination: DirectoryAnchor) -> CloneMovePreview:
    if directory_anchor(source.directory.root) != source.directory:
        raise CloneError("The source directory changed since the selection.")
    if directory_anchor(destination.root) != destination:
        raise CloneError("The destination directory changed since the selection.")
    source_path = source.directory.root / source.name
    members = registry.members(set_name)
    matches = []
    for number, member in enumerate(members, 1):
        try:
            root = _member_path(member)
        except CloneError:
            continue
        if source_path.is_relative_to(root) and destination.root.is_relative_to(root):
            matches.append((number, member, root))
    if len(matches) != 1:
        raise CloneError("Select a file and destination inside the same accessible clone member.")
    number, member, root = matches[0]
    old = source_path.relative_to(root).as_posix()
    new = (destination.root.relative_to(root) / source.name).as_posix()
    selected, selected_root, info, destination_info = clone_rename.inspect_file_move(
        registry, set_name, number, old, new
    )
    if ((member["drive_id"], member["relative_path"]) != (selected["drive_id"], selected["relative_path"])
            or selected_root != root):
        raise CloneError("Clone membership or the drive mapping changed; review again.")
    expected = (source.device, source.inode, source.mode, source.size, source.mtime_ns, source.ctime_ns)
    current = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if current != expected:
        raise CloneError("The selected source file changed since selection.")
    if (destination_info.st_dev, destination_info.st_ino) != (destination.device, destination.inode):
        raise CloneError("The destination directory changed since the selection.")
    targets = [
        f"  {m['drive_name']} [{m['drive_id'][:8]}]: {m['root'] or '(not mapped)'} / {m['relative_path']}"
        for m in members if (m["drive_id"], m["relative_path"]) != (member["drive_id"], member["relative_path"])
    ]
    description = (
        f"Clone set: {set_name}\nFrom: {source_path}\nTo: {destination.root / source.name}\n"
        f"Size: {info.st_size:,} bytes\n\nQueue these members for later confirmation:\n" + "\n".join(targets) +
        "\n\nThe selected file will be moved, not copied. Existing destinations are never overwritten."
    )
    return CloneMovePreview(
        number, (selected["drive_id"], selected["relative_path"]),
        tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members),
        old, new, info, destination_info, description,
    )


class CloneMoveCancelled(Exception):
    pass


class CloneMoveScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CloneMoveScreen { align: center middle; }
    CloneMoveScreen #clone-move-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    CloneMoveScreen #clone-move-details-scroll { height: 1fr; }
    CloneMoveScreen #clone-move-status { height: auto; max-height: 6; overflow-y: auto; }
    CloneMoveScreen #clone-move-actions { height: auto; }
    CloneMoveScreen #clone-move-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, source: RenameAnchor, destination: DirectoryAnchor):
        super().__init__()
        self.registry_path, self.set_name = registry_path, set_name
        self.source, self.destination = source, destination
        self.preview: CloneMovePreview | None = None
        self.move_id: str | None = None
        self.moving = False

    def compose(self) -> ComposeResult:
        with Vertical(id="clone-move-dialog"):
            yield Static("Review move within clone")
            with VerticalScroll(id="clone-move-details-scroll"):
                yield Static("Loading preview...", id="clone-move-details")
            yield Static("", id="clone-move-status")
            with Horizontal(id="clone-move-actions"):
                yield Button("Move and queue", id="clone-move-confirm", variant="warning", disabled=True)
                yield Button("Cancel", id="clone-move-cancel")

    def on_mount(self) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                self.preview = _preview(registry, self.set_name, self.source, self.destination)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#clone-move-details", Static).update(Text(str(exc)))
            return
        self.query_one("#clone-move-details", Static).update(Text(self.preview.description))
        self.query_one("#clone-move-confirm", Button).disabled = False

    @on(Button.Pressed, "#clone-move-confirm")
    def confirm(self) -> None:
        if self.preview is None or self.moving:
            return
        self.moving = True
        self.query_one("#clone-move-confirm", Button).disabled = True
        self.query_one("#clone-move-cancel", Button).disabled = True
        self._status("Verifying source...")
        self._move(self.preview)

    @work(thread=True, exclusive=True, group="clone-move", exit_on_error=False)
    def _move(self, preview: CloneMovePreview) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def heartbeat() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise CloneMoveCancelled()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying the source file...")
                last_report = now

        try:
            heartbeat()
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    fresh = _preview(registry, self.set_name, self.source, self.destination)
                    if fresh != preview or _fingerprint(fresh.info) != _fingerprint(preview.info):
                        raise CloneError("The selection or clone members changed; review again.")
                    move_id = clone_rename.start_file_move(
                        registry, self.set_name, preview.member_number, preview.source, preview.destination,
                        progress=heartbeat, expected_member=preview.member_key, expected_stat=preview.info,
                        expected_members=preview.members, expected_destination=preview.destination_info,
                    )
                    self.move_id = move_id
                    if not worker.is_cancelled:
                        self.app.call_from_thread(self._status, f"Journaled {move_id}; moving source...")
                    heartbeat()
                    clone_rename.finish_file_rename(
                        registry, move_id, progress=heartbeat,
                        expected_destination=(self.destination.device, self.destination.inode),
                    )
            finally:
                registry.close()
        except CloneMoveCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one("#clone-move-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.moving = False
        self.preview = None
        self.query_one("#clone-move-cancel", Button).disabled = False
        detail = (f" Journaled move {self.move_id}; review it under Renames or use "
                  f"`dsync clones rename-resume {self.move_id}`.") if self.move_id else ""
        self._status(message + detail)

    @on(Button.Pressed, "#clone-move-cancel")
    def action_cancel(self) -> None:
        if not self.moving:
            self.dismiss(False)
