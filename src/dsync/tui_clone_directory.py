"""Preview, apply, and recover journaled clone-directory moves."""

import json
import os
import sqlite3
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Literal

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Header, Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from . import clone_directory, clone_queue
from .clone_compare import _fingerprint, _member_path
from .clones import CloneError, CloneRegistry
from .tui_files import RenameAnchor, directory_anchor


@dataclass(frozen=True)
class DirectoryMovePreview:
    member_number: int
    member_key: tuple[str, str]
    members: tuple[tuple[str, str, str | None], ...]
    old_path: str
    new_path: str
    info: os.stat_result = field(compare=False)
    description: str
    result: Path


def _source_member(registry: CloneRegistry, set_name: str, anchor: RenameAnchor
                   ) -> tuple[int, sqlite3.Row, str]:
    if not stat.S_ISDIR(anchor.mode):
        raise CloneError("Select a directory for a clone-directory move.")
    if directory_anchor(anchor.directory.root) != anchor.directory:
        raise CloneError("The browser directory changed since the selection.")
    source = anchor.directory.root / anchor.name
    members = registry.members(set_name)
    matches = []
    for number, member in enumerate(members, 1):
        try:
            root = _member_path(member)
        except CloneError:
            continue
        if source.is_relative_to(root) and source != root:
            matches.append((number, member, source.relative_to(root).as_posix()))
    if len(matches) != 1:
        raise CloneError("Select a directory in exactly one accessible member of the selected clone set.")
    return matches[0]


def _preview(registry: CloneRegistry, set_name: str, anchor: RenameAnchor,
             destination: str) -> DirectoryMovePreview:
    number, member, old_path = _source_member(registry, set_name, anchor)
    source = anchor.directory.root / anchor.name
    members = registry.members(set_name)
    selected, root, info = clone_directory.inspect_directory_change(
        registry, set_name, number, old_path, destination
    )
    if (member["drive_id"], member["relative_path"]) != (selected["drive_id"], selected["relative_path"]):
        raise CloneError("Clone membership changed; preview again.")
    if root / old_path != source:
        raise CloneError("The source drive mapping changed; preview again.")
    expected = (anchor.device, anchor.inode, anchor.mode, anchor.size, anchor.mtime_ns, anchor.ctime_ns)
    current = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if current != expected:
        raise CloneError("The selected directory changed since it was selected.")
    targets = [
        f"  {item['drive_name']} [{item['drive_id'][:8]}]: "
        f"{item['root'] or '(not mapped)'} / {item['relative_path']}"
        for item in members if (item["drive_id"], item["relative_path"]) !=
        (member["drive_id"], member["relative_path"])
    ]
    description = (
        f"Clone set: {set_name}\nFrom: {root / old_path}\nTo: {root / destination}\n"
        "The selected tree is verified and journaled before it is renamed. Other members are checked "
        "and moved only after separate confirmation. Destination parents must already exist on each "
        "member; existing destinations are never overwritten.\nOther members:\n" + "\n".join(targets)
    )
    snapshot = tuple((item["drive_id"], item["relative_path"], item["root"]) for item in members)
    return DirectoryMovePreview(
        number, (selected["drive_id"], selected["relative_path"]), snapshot,
        old_path, destination, info, description, root / destination,
    )


@dataclass(frozen=True)
class TreePropagationPreview:
    member_number: int
    member_key: tuple[str, str]
    members: tuple[tuple[str, str, str | None], ...]
    path: str
    manifest: str
    digest: str
    files: tuple[str, ...]
    directories: tuple[str, ...]
    description: str


class TreeQueuePaused(Exception):
    pass


def _preview_tree(registry: CloneRegistry, set_name: str, anchor: RenameAnchor,
                  progress: Callable[[], None] | None = None) -> TreePropagationPreview:
    number, member, path = _source_member(registry, set_name, anchor)
    members = registry.members(set_name)
    snapshot = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members)
    selected, root, manifest, digest, info = clone_directory.inspect_tree_propagation(
        registry, set_name, number, path, progress
    )
    expected = (anchor.device, anchor.inode, anchor.mode, anchor.size, anchor.mtime_ns, anchor.ctime_ns)
    actual = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    key = (member["drive_id"], member["relative_path"])
    if key != (selected["drive_id"], selected["relative_path"]) or root / path != anchor.directory.root / anchor.name:
        raise CloneError("Clone membership or mappings changed; review again.")
    if expected != actual:
        raise CloneError("The selected directory changed since selection.")
    if snapshot != tuple((m["drive_id"], m["relative_path"], m["root"]) for m in registry.members(set_name)):
        raise CloneError("Clone membership or mappings changed during verification; review again.")
    files = tuple(
        (PurePosixPath(path) / record[1]).as_posix()
        for record in (json.loads(line) for line in manifest.splitlines() if line)
        if record[0] == "file"
    )
    directory_paths = clone_directory._tree_directories(
        PurePosixPath(path),
        (
            record[1]
            for record in (json.loads(line) for line in manifest.splitlines() if line)
            if record[0] == "dir"
        ),
    )
    directories = tuple(item.as_posix() for item in directory_paths)
    targets = [
        f"  {m['drive_name']} [{m['drive_id'][:8]}]: {m['root'] or '(not mapped)'} / {m['relative_path']}"
        for m in members if (m["drive_id"], m["relative_path"]) != key
    ]
    description = (
        f"Source tree: {root / path}\n{len(files):,} files, {len(directories):,} directories; "
        f"tree SHA-256: {digest}\n\n"
        "Directories to queue:\n" + "\n".join(f"  {item}" for item in directories) +
        "\n\nFiles to queue:\n" + "\n".join(f"  {item}" for item in files) +
        "\n\nTargets for separate confirmation under Jobs:\n" + "\n".join(targets) +
        "\n\nQueueing changes no files. Target extras are left in place; different files are not overwritten. "
        "Directories and files are separately confirmed when their jobs are applied."
    )
    return TreePropagationPreview(number, key, snapshot, path, manifest, digest, files, directories, description)


class CloneDirectoryQueueScreen(ModalScreen[int]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CloneDirectoryQueueScreen { align: center middle; }
    CloneDirectoryQueueScreen #tree-queue-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    CloneDirectoryQueueScreen #tree-queue-scroll { height: 1fr; }
    CloneDirectoryQueueScreen #tree-queue-status { height: auto; max-height: 5; overflow-y: auto; }
    CloneDirectoryQueueScreen #tree-queue-actions { height: auto; }
    CloneDirectoryQueueScreen #tree-queue-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, anchor: RenameAnchor):
        super().__init__()
        self.registry_path, self.set_name, self.anchor = registry_path, set_name, anchor
        self.preview: TreePropagationPreview | None = None
        self.running = False
        self.pause_requested = threading.Event()

    def compose(self) -> ComposeResult:
        with Vertical(id="tree-queue-dialog"):
            yield Static("Review clone tree propagation")
            with VerticalScroll(id="tree-queue-scroll"):
                yield Static("Verifying the source tree...", id="tree-queue-details")
            yield Static("", id="tree-queue-status")
            with Horizontal(id="tree-queue-actions"):
                yield Button("Queue tree", id="tree-queue-confirm", variant="warning", compact=True, disabled=True)
                yield Button("Pause", id="tree-queue-pause", compact=True, disabled=True)
                yield Button("Cancel", id="tree-queue-cancel", compact=True)

    def on_mount(self) -> None:
        self._prepare()

    @work(thread=True, exclusive=True, group="tree-queue-preview", exit_on_error=False)
    def _prepare(self) -> None:
        worker = get_current_worker()

        def checkpoint() -> None:
            if worker.is_cancelled:
                raise DirectoryMoveCancelled()

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    preview = _preview_tree(registry, self.set_name, self.anchor, checkpoint)
            finally:
                registry.close()
        except DirectoryMoveCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._ready, preview)

    def _ready(self, preview: TreePropagationPreview) -> None:
        self.preview = preview
        self.query_one("#tree-queue-details", Static).update(Text(preview.description))
        self.query_one("#tree-queue-confirm", Button).disabled = False

    def _error(self, message: str) -> None:
        self.running = False
        self.preview = None
        self.query_one("#tree-queue-confirm", Button).disabled = True
        self.query_one("#tree-queue-pause", Button).disabled = True
        self.query_one("#tree-queue-cancel", Button).disabled = False
        self.query_one("#tree-queue-status", Static).update(Text(message))

    @on(Button.Pressed, "#tree-queue-confirm")
    def confirm(self) -> None:
        if self.running or self.preview is None:
            return
        self.running = True
        self.query_one("#tree-queue-confirm", Button).disabled = True
        self.query_one("#tree-queue-cancel", Button).disabled = True
        self.query_one("#tree-queue-pause", Button).disabled = False
        self.query_one("#tree-queue-status", Static).update("Rechecking the tree before queueing...")
        self._queue(self.preview)

    @work(thread=True, exclusive=True, group="tree-queue", exit_on_error=False)
    def _queue(self, preview: TreePropagationPreview) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def checkpoint() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise DirectoryMoveCancelled()
            if self.pause_requested.is_set():
                raise TreeQueuePaused()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(
                    self._queue_status,
                    "Still verifying the tree; no target files or directories have been changed..."
                )
                last_report = now

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    fresh = _preview_tree(registry, self.set_name, self.anchor, checkpoint)
                    if fresh != preview:
                        raise CloneError("The tree or clone members changed; review again.")
                    jobs = clone_directory.queue_tree_propagation(
                        registry, self.set_name, preview.member_number, preview.path, checkpoint,
                        expected_manifest=preview.manifest, expected_digest=preview.digest,
                        expected_member=preview.member_key, expected_members=preview.members,
                    )
            finally:
                registry.close()
        except DirectoryMoveCancelled:
            return
        except TreeQueuePaused:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, "Paused; no tree jobs were queued.")
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, len(jobs))

    def _queue_status(self, message: str) -> None:
        self.query_one("#tree-queue-status", Static).update(Text(message))

    @on(Button.Pressed, "#tree-queue-pause")
    def pause(self) -> None:
        if self.running and not self.query_one("#tree-queue-pause", Button).disabled:
            self.pause_requested.set()
            self.query_one("#tree-queue-pause", Button).disabled = True
            self._queue_status("Pause requested; stopping at a safe checkpoint...")

    @on(Button.Pressed, "#tree-queue-cancel")
    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(0)


class DirectoryMoveCancelled(Exception):
    pass


class DirectoryMovePaused(Exception):
    pass


class CloneDirectoryMoveScreen(ModalScreen[Path | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CloneDirectoryMoveScreen { align: center middle; }
    CloneDirectoryMoveScreen #clone-directory-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    CloneDirectoryMoveScreen #clone-directory-preview-scroll { height: 1fr; }
    CloneDirectoryMoveScreen #clone-directory-actions { height: auto; }
    CloneDirectoryMoveScreen #clone-directory-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, anchor: RenameAnchor, *,
                 quarantine_name: str | None = None, restoring: bool = False):
        super().__init__()
        self.registry_path, self.set_name, self.anchor = registry_path, set_name, anchor
        self.quarantine_name, self.restoring = quarantine_name, restoring
        self.fixed_destination: str | None = None
        self.preview: DirectoryMovePreview | None = None
        self.moving = False
        self.move_id: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="clone-directory-dialog"):
            action = ("restore" if self.restoring else "quarantine") if self.quarantine_name else "move"
            yield Static(Text(f"Clone-directory {action}: {self.anchor.directory.root / self.anchor.name}"))
            if self.quarantine_name:
                yield Static(
                    "This does not delete data or free space. Only the selected member changes now; "
                    "other members require separate confirmation under Directory moves."
                )
            yield Input(placeholder="Destination path relative to clone member",
                        id="clone-directory-destination", disabled=self.quarantine_name is not None)
            with VerticalScroll(id="clone-directory-preview-scroll"):
                yield Static(
                    "Preview the selected destination." if self.quarantine_name else
                    "Enter a destination path, then preview it.",
                    id="clone-directory-preview",
                )
            with Horizontal(id="clone-directory-actions"):
                yield Button("Preview", id="clone-directory-preview-button", compact=True)
                yield Button(
                    "Restore selected" if self.quarantine_name and self.restoring else
                    "Quarantine selected" if self.quarantine_name else "Move selected",
                    id="clone-directory-confirm", compact=True, disabled=True,
                )
                yield Button("Cancel", id="clone-directory-cancel", compact=True)

    def on_mount(self) -> None:
        if self.quarantine_name is None:
            return
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                _, _, source = _source_member(registry, self.set_name, self.anchor)
            finally:
                registry.close()
            destination = PurePosixPath(source).with_name(self.quarantine_name)
            self.fixed_destination = destination.as_posix()
            self.query_one("#clone-directory-destination", Input).value = self.fixed_destination
        except (CloneError, sqlite3.Error, OSError, ValueError) as exc:
            self.query_one("#clone-directory-preview-button", Button).disabled = True
            self.query_one("#clone-directory-preview", Static).update(Text(str(exc)))

    @on(Input.Changed, "#clone-directory-destination")
    def input_changed(self) -> None:
        self.preview = None
        self.query_one("#clone-directory-confirm", Button).disabled = True

    @on(Input.Submitted, "#clone-directory-destination")
    @on(Button.Pressed, "#clone-directory-preview-button")
    def preview_move(self) -> None:
        try:
            destination = self.query_one("#clone-directory-destination", Input).value
            if self.quarantine_name is not None and destination != self.fixed_destination:
                raise CloneError("The quarantine destination changed; cancel and review again.")
            registry = CloneRegistry(self.registry_path)
            try:
                preview = _preview(registry, self.set_name, self.anchor, destination)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.preview = None
            self.query_one("#clone-directory-confirm", Button).disabled = True
            self.query_one("#clone-directory-preview", Static).update(Text(str(exc)))
            return
        self.preview = preview
        self.query_one("#clone-directory-preview", Static).update(Text(preview.description))
        self.query_one("#clone-directory-confirm", Button).disabled = False

    @on(Button.Pressed, "#clone-directory-confirm")
    def confirm(self) -> None:
        preview = self.preview
        if preview is None or self.moving:
            return
        if self.query_one("#clone-directory-destination", Input).value != preview.new_path:
            self.preview = None
            self.query_one("#clone-directory-confirm", Button).disabled = True
            self.query_one("#clone-directory-preview", Static).update("The path changed; preview it again.")
            return
        self.moving = True
        for selector in ("#clone-directory-destination", "#clone-directory-preview-button",
                         "#clone-directory-confirm", "#clone-directory-cancel"):
            self.query_one(selector).disabled = True
        self.query_one("#clone-directory-preview", Static).update("Verifying the selected directory tree...")
        self.app.run_worker(lambda: self._move(preview), thread=True, exclusive=True,
                            group="clone-directory-move", exit_on_error=False)

    def _move(self, preview: DirectoryMovePreview) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def heartbeat() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise DirectoryMoveCancelled()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying the directory tree...")
                last_report = now

        try:
            heartbeat()
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    fresh = _preview(registry, self.set_name, self.anchor, preview.new_path)
                    if fresh != preview or _fingerprint(fresh.info) != _fingerprint(preview.info):
                        raise CloneError("The selection or clone members changed; preview again.")
                    move_id = clone_directory.start_directory_move(
                        registry, self.set_name, preview.member_number, preview.old_path, preview.new_path,
                        progress=heartbeat, expected_member=preview.member_key,
                        expected_members=preview.members, expected_stat=preview.info,
                    )
                    self.move_id = move_id
                    heartbeat()
                    self.app.call_from_thread(self._status, f"Journaled {move_id}; moving selected directory...")
                    clone_directory.finish_directory_move(registry, move_id, progress=heartbeat)
            finally:
                registry.close()
        except DirectoryMoveCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                detail = f" Review job {self.move_id} under Directory moves." if self.move_id else ""
                self.app.call_from_thread(self._failed, str(exc) + detail)
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, preview.result)

    def _status(self, message: str) -> None:
        self.query_one("#clone-directory-preview", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.moving = False
        self.preview = None
        for selector in ("#clone-directory-preview-button", "#clone-directory-cancel"):
            self.query_one(selector).disabled = False
        self.query_one("#clone-directory-destination", Input).disabled = self.quarantine_name is not None
        self._status(message)

    @on(Button.Pressed, "#clone-directory-cancel")
    def action_cancel(self) -> None:
        if not self.moving:
            self.dismiss(None)


@dataclass(frozen=True)
class DirectoryMoveJob:
    id: str
    set_name: str
    old: str
    new: str
    status: str
    pending: int
    digest: str
    targets: tuple[str, ...]


def _job_preview(registry: CloneRegistry, move_id: str) -> DirectoryMoveJob:
    row = clone_directory.describe_directory_rename(registry, move_id)
    clone_directory.validate_directory_move(registry, row["id"])
    targets = tuple(
        f"{target['drive_name'] or '(missing member)'} [{target['drive_id'][:8]}]: "
        f"{target['status']} - {target['root'] or '(not mapped)'} / {target['member_path']}"
        for target in clone_directory.directory_targets(registry, row["id"])
    )
    return DirectoryMoveJob(
        row["id"], row["name"], row["old_path"], row["new_path"], row["status"],
        sum(target["status"] == "pending" for target in clone_directory.directory_targets(registry, row["id"])),
        row["digest"], targets,
    )


def _describe_job(job: DirectoryMoveJob) -> Text:
    text = Text(
        f"Directory move {job.id}\n{job.set_name}: {job.old} -> {job.new}\n"
        f"Tree manifest SHA-256: {job.digest}\nStatus: {job.status}; {job.pending} target(s) pending\n\nTargets:\n"
    )
    for target in job.targets:
        text.append(f"  {target}\n")
    text.append(
        "\nMoves are no-overwrite and only accept trees matching the queued manifest. "
        "Missing or offline members remain pending."
    )
    return text


class ConfirmDirectoryMoveJobScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmDirectoryMoveJobScreen { align: center middle; }
    ConfirmDirectoryMoveJobScreen #directory-move-confirm-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    ConfirmDirectoryMoveJobScreen #directory-move-confirm-details { height: 1fr; }
    ConfirmDirectoryMoveJobScreen #directory-move-confirm-actions { height: auto; }
    ConfirmDirectoryMoveJobScreen #directory-move-confirm-actions Button { margin-right: 1; }
    """

    def __init__(self, job: DirectoryMoveJob):
        super().__init__()
        self.job = job

    def compose(self) -> ComposeResult:
        with Vertical(id="directory-move-confirm-dialog"):
            yield Static("Review this directory move before continuing")
            with VerticalScroll(id="directory-move-confirm-details"):
                yield Static(_describe_job(self.job))
                yield Static(
                    "Resume the selected member's journaled move?" if self.job.status == "local_pending" else
                    "Move matching directories on available targets? Existing destinations will not be overwritten."
                )
            with Horizontal(id="directory-move-confirm-actions"):
                yield Button("Confirm", id="directory-move-confirm", variant="warning")
                yield Button("Cancel", id="directory-move-cancel")

    @on(Button.Pressed, "#directory-move-confirm")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#directory-move-cancel")
    def action_cancel(self) -> None:
        self.dismiss(False)


class ConfirmBulkDirectoryMoveScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmBulkDirectoryMoveScreen { align: center middle; }
    ConfirmBulkDirectoryMoveScreen #bulk-directory-move-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    ConfirmBulkDirectoryMoveScreen #bulk-directory-move-details { height: 1fr; }
    ConfirmBulkDirectoryMoveScreen #bulk-directory-move-actions { height: auto; }
    ConfirmBulkDirectoryMoveScreen #bulk-directory-move-actions Button { margin-right: 1; }
    """

    def __init__(self, jobs: tuple[DirectoryMoveJob, ...], mode: Literal["sources", "targets"]):
        super().__init__()
        self.jobs, self.mode = jobs, mode

    def compose(self) -> ComposeResult:
        with Vertical(id="bulk-directory-move-dialog"):
            yield Static(Text(f"Review {len(self.jobs):,} directory move job(s)"))
            with VerticalScroll(id="bulk-directory-move-details"):
                yield Static(
                    "Only the displayed source moves will be resumed. Targets require separate confirmation. "
                    if self.mode == "sources" else
                    "Only pending targets of these queued moves will be applied; pending sources are excluded. "
                )
                yield Static(
                    "Existing destinations are never overwritten. Offline or missing targets remain pending. "
                    "The batch stops at the first error; earlier moves remain."
                )
                details = Text()
                for job in self.jobs:
                    details.append_text(_describe_job(job))
                    details.append("\n\n")
                yield Static(details)
            with Horizontal(id="bulk-directory-move-actions"):
                yield Button(
                    "Resume sources" if self.mode == "sources" else "Apply targets",
                    id="bulk-directory-move-confirm", variant="warning",
                )
                yield Button("Cancel", id="bulk-directory-move-cancel")

    @on(Button.Pressed, "#bulk-directory-move-confirm")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#bulk-directory-move-cancel")
    def action_cancel(self) -> None:
        self.dismiss(False)


class DirectoryMoveJobsScreen(Screen):
    BINDINGS = [("escape", "back", "Dashboard")]
    DEFAULT_CSS = """
    DirectoryMoveJobsScreen #directory-move-jobs-columns { height: 1fr; }
    DirectoryMoveJobsScreen #directory-move-jobs-list-column,
    DirectoryMoveJobsScreen #directory-move-jobs-detail-column {
        width: 1fr; border: solid $primary; padding: 0 1;
    }
    DirectoryMoveJobsScreen #directory-move-jobs-list,
    DirectoryMoveJobsScreen #directory-move-jobs-detail-scroll { height: 1fr; }
    DirectoryMoveJobsScreen #directory-move-jobs-status { height: auto; max-height: 6; overflow-y: auto; }
    DirectoryMoveJobsScreen #directory-move-jobs-actions { height: auto; }
    DirectoryMoveJobsScreen #directory-move-jobs-bulk-actions { height: auto; }
    DirectoryMoveJobsScreen #directory-move-jobs-pause-actions { height: auto; }
    DirectoryMoveJobsScreen #directory-move-jobs-actions Button,
    DirectoryMoveJobsScreen #directory-move-jobs-bulk-actions Button,
    DirectoryMoveJobsScreen #directory-move-jobs-pause-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str):
        super().__init__()
        self.registry_path, self.set_name = registry_path, set_name
        self.jobs: list[DirectoryMoveJob] = []
        self.preview: DirectoryMoveJob | None = None
        self.selected_id: str | None = None
        self.running = False
        self.pause_requested = threading.Event()

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(Text(f"Clone-directory moves: {self.set_name}"))
        with Horizontal(id="directory-move-jobs-columns"):
            with Vertical(id="directory-move-jobs-list-column"):
                yield Static("Select a directory move")
                yield OptionList(id="directory-move-jobs-list", markup=False)
            with Vertical(id="directory-move-jobs-detail-column"):
                with VerticalScroll(id="directory-move-jobs-detail-scroll"):
                    yield Static("", id="directory-move-jobs-details")
                yield Static("", id="directory-move-jobs-status")
                with Horizontal(id="directory-move-jobs-actions"):
                    yield Button("Continue", id="directory-move-jobs-apply", compact=True, disabled=True)
                    yield Button("Refresh", id="directory-move-jobs-refresh", compact=True)
                    yield Button("Back", id="directory-move-jobs-back", compact=True)
                with Horizontal(id="directory-move-jobs-bulk-actions"):
                    yield Button("Resume sources", id="directory-move-jobs-resume-sources", compact=True, disabled=True)
                    yield Button("Apply targets", id="directory-move-jobs-apply-targets", compact=True, disabled=True)
                with Horizontal(id="directory-move-jobs-pause-actions"):
                    yield Button("Pause", id="directory-move-jobs-pause", compact=True, disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        self.load_jobs()

    def load_jobs(self) -> None:
        self.preview = None
        self.jobs = []
        self.query_one("#directory-move-jobs-apply", Button).disabled = True
        self.query_one("#directory-move-jobs-resume-sources", Button).disabled = True
        self.query_one("#directory-move-jobs-apply-targets", Button).disabled = True
        self.query_one("#directory-move-jobs-list", OptionList).clear_options()
        self.query_one("#directory-move-jobs-details", Static).update("Loading directory moves...")
        self._load()

    @work(thread=True, exclusive=True, group="directory-move-jobs-load", exit_on_error=False)
    def _load(self) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                jobs = [
                    _job_preview(registry, row["id"])
                    for row in clone_directory.directory_renames(registry)
                    if row["name"] == self.set_name
                ]
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_jobs, jobs)

    def _show_jobs(self, jobs: list[DirectoryMoveJob]) -> None:
        self.jobs = jobs
        self.query_one("#directory-move-jobs-resume-sources", Button).disabled = not any(
            job.status == "local_pending" for job in jobs
        )
        self.query_one("#directory-move-jobs-apply-targets", Button).disabled = not any(
            job.status == "queued" and job.pending for job in jobs
        )
        options = self.query_one("#directory-move-jobs-list", OptionList)
        options.add_options([
            Option(Text(f"{job.old} ({job.status}, {job.pending} pending) [{job.id[:8]}]"))
            for job in jobs
        ])
        if jobs:
            index = next((i for i, job in enumerate(jobs) if job.id == self.selected_id), 0)
            options.highlighted = index
            self._show_job(jobs[index])
        else:
            self.selected_id = None
            self.query_one("#directory-move-jobs-details", Static).update("No directory moves in this clone set.")

    @on(OptionList.OptionHighlighted, "#directory-move-jobs-list")
    def select_job(self, event: OptionList.OptionHighlighted) -> None:
        if not self.running and event.option_index < len(self.jobs):
            self._show_job(self.jobs[event.option_index])

    def _show_job(self, job: DirectoryMoveJob) -> None:
        self.selected_id = job.id
        self.preview = job
        self.query_one("#directory-move-jobs-details", Static).update(_describe_job(job))
        button = self.query_one("#directory-move-jobs-apply", Button)
        button.label = "Resume source" if job.status == "local_pending" else "Apply targets"
        button.disabled = job.status != "local_pending" and job.pending == 0

    @on(Button.Pressed, "#directory-move-jobs-apply")
    def apply(self) -> None:
        job = self.preview
        if self.running or job is None:
            return

        def confirmed(accept: bool) -> None:
            if accept:
                self._start()
                self._status("Verifying...")
                self._apply(job)

        self.app.push_screen(ConfirmDirectoryMoveJobScreen(job), confirmed)

    def _start(self) -> None:
        self.running = True
        self.pause_requested.clear()
        for selector in ("#directory-move-jobs-list", "#directory-move-jobs-apply",
                         "#directory-move-jobs-refresh", "#directory-move-jobs-back",
                         "#directory-move-jobs-resume-sources", "#directory-move-jobs-apply-targets"):
            self.query_one(selector).disabled = True
        self.query_one("#directory-move-jobs-pause", Button).disabled = False

    @on(Button.Pressed, "#directory-move-jobs-pause")
    def pause(self) -> None:
        if self.running:
            self.pause_requested.set()
            self.query_one("#directory-move-jobs-pause", Button).disabled = True
            self._status("Pause requested; stopping at a safe checkpoint...")

    @on(Button.Pressed, "#directory-move-jobs-resume-sources")
    def resume_sources(self) -> None:
        self._confirm_batch("sources")

    @on(Button.Pressed, "#directory-move-jobs-apply-targets")
    def apply_targets(self) -> None:
        self._confirm_batch("targets")

    def _confirm_batch(self, mode: Literal["sources", "targets"]) -> None:
        if self.running:
            return
        selected = tuple(
            job for job in self.jobs
            if (job.status == "local_pending" if mode == "sources" else job.status == "queued" and job.pending > 0)
        )
        if not selected:
            return

        def confirmed(accept: bool) -> None:
            if accept:
                self._start()
                self._status("Rechecking directory move jobs...")
                self._apply_batch(selected, mode)

        self.app.push_screen(ConfirmBulkDirectoryMoveScreen(selected, mode), confirmed)

    @work(thread=True, exclusive=True, group="directory-move-jobs-apply", exit_on_error=False)
    def _apply_batch(self, jobs: tuple[DirectoryMoveJob, ...], mode: Literal["sources", "targets"]) -> None:
        worker = get_current_worker()
        completed = 0
        current: DirectoryMoveJob | None = None
        last_report = time.monotonic()

        def heartbeat() -> None:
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
                    rows = clone_directory.directory_renames(registry)
                    selected_ids = [
                        row["id"] for row in rows if row["name"] == self.set_name and
                        (row["status"] == "local_pending" if mode == "sources" else
                         row["status"] == "queued" and row["pending"] > 0)
                    ]
                    if selected_ids != [job.id for job in jobs]:
                        raise CloneError("The pending job list changed; refresh and review again.")
                    if tuple(_job_preview(registry, job.id) for job in jobs) != jobs:
                        raise CloneError("A directory move or mapping changed; refresh and review again.")
                    pending = 0
                    for current in jobs:
                        heartbeat()
                        if _job_preview(registry, current.id) != current:
                            raise CloneError("A directory move or mapping changed; refresh and review again.")
                        self.app.call_from_thread(
                            self._status, f"Processing {completed + 1}/{len(jobs)}: {current.old}"
                        )
                        if mode == "sources":
                            clone_directory.finish_directory_move(registry, current.id, progress=heartbeat)
                        else:
                            pending += clone_directory.apply_directory_move(
                                registry, current.id, heartbeat=heartbeat
                            )
                        completed += 1
                result = (
                    f"Resumed {completed} source move(s); targets require separate confirmation."
                    if mode == "sources" else
                    f"Processed {completed} move(s); {pending} target(s) remain pending."
                )
            finally:
                registry.close()
        except DirectoryMoveCancelled:
            return
        except DirectoryMovePaused:
            result = (
                f"Paused after {completed}/{len(jobs)} move(s); the current move may need recovery. "
                "Review both names before resuming."
            )
        except (CloneError, sqlite3.Error, OSError) as exc:
            location = f" at {current.old}" if current is not None else " before processing any jobs"
            result = f"Processed {completed}/{len(jobs)}; stopped{location}: {exc}. Review both names."
        if not worker.is_cancelled:
            self.app.call_from_thread(self._finished, result)

    @work(thread=True, exclusive=True, group="directory-move-jobs-apply", exit_on_error=False)
    def _apply(self, job: DirectoryMoveJob) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def heartbeat() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise DirectoryMoveCancelled()
            if self.pause_requested.is_set():
                raise DirectoryMovePaused()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying the directory tree...")
                last_report = now

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    current = _job_preview(registry, job.id)
                    if current != job:
                        raise CloneError("The directory move or mappings changed; refresh and review again.")
                    heartbeat()
                    if job.status == "local_pending":
                        clone_directory.finish_directory_move(registry, job.id, progress=heartbeat)
                        result = "Selected member moved; target members still need separate confirmation."
                    else:
                        remaining = clone_directory.apply_directory_move(
                            registry, job.id, progress=lambda message: self.app.call_from_thread(self._status, message),
                            heartbeat=heartbeat,
                        )
                        result = f"Move processed; {remaining} target(s) remain pending."
            finally:
                registry.close()
        except DirectoryMoveCancelled:
            return
        except DirectoryMovePaused:
            result = "Paused; the current move may need recovery. Review both names before resuming."
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                result = f"Stopped: {exc}. Review both source and destination names before retrying."
        if not worker.is_cancelled:
            self.app.call_from_thread(self._finished, result)

    def _status(self, message: str) -> None:
        self.query_one("#directory-move-jobs-status", Static).update(Text(message))

    def _finished(self, message: str) -> None:
        self.running = False
        self.query_one("#directory-move-jobs-pause", Button).disabled = True
        self._status(message)
        for selector in ("#directory-move-jobs-list", "#directory-move-jobs-apply",
                         "#directory-move-jobs-refresh", "#directory-move-jobs-back",
                         "#directory-move-jobs-resume-sources", "#directory-move-jobs-apply-targets"):
            self.query_one(selector).disabled = False
        self.load_jobs()

    def _error(self, message: str) -> None:
        self.query_one("#directory-move-jobs-details", Static).update(Text(message))

    @on(Button.Pressed, "#directory-move-jobs-refresh")
    def refresh_jobs(self) -> None:
        if not self.running:
            self.load_jobs()

    @on(Button.Pressed, "#directory-move-jobs-back")
    def action_back(self) -> None:
        if not self.running:
            self.app.pop_screen()
