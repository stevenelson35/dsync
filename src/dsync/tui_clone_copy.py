"""Preview and journal copying a browser file into a clone member."""

import json
import os
import sqlite3
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static
from textual.worker import get_current_worker

from . import clone_copy, clone_directory, clone_queue
from .clone_compare import _fingerprint, _member_path
from .clones import CloneError, CloneRegistry
from .tui_files import DirectoryAnchor, RenameAnchor, directory_anchor, rename_anchor
from .tui_local_copy import _validate_directory_to_clone, copy_directory_local


@dataclass(frozen=True)
class CloneCopyPreview:
    member_number: int
    member_key: tuple[str, str]
    members: tuple[tuple[str, str, str | None], ...]
    path: str
    source: Path
    info: os.stat_result = field(compare=False)
    description: str
    directory: bool = False


def _preview(registry: CloneRegistry, set_name: str, source: RenameAnchor,
             destination: DirectoryAnchor) -> CloneCopyPreview:
    if directory_anchor(source.directory.root) != source.directory:
        raise CloneError("The source directory changed since the selection.")
    if directory_anchor(destination.root) != destination:
        raise CloneError("The destination directory changed since the selection.")
    members = registry.members(set_name)
    if stat.S_ISDIR(source.mode):
        _validate_directory_to_clone(registry, source, destination)
        matches = []
        for number, member in enumerate(members, 1):
            try:
                root = _member_path(member)
            except CloneError:
                continue
            if destination.root.is_relative_to(root):
                relative = destination.root.relative_to(root) / source.name
                matches.append((number, member, root, relative.as_posix()))
        if len(matches) != 1:
            raise CloneError("Open a directory in exactly one accessible member of the selected clone set.")
        number, member, root, relative = matches[0]
        source_path = source.directory.root / source.name
        source_inside_clone = False
        for member_row in members:
            try:
                member_root = _member_path(member_row)
            except CloneError:
                continue
            if source_path.is_relative_to(member_root):
                source_inside_clone = True
                break
        if source_inside_clone:
            raise CloneError("A directory already inside a clone set must use Queue tree.")
        manifest, digest, info = clone_directory._manifest(source.directory.root, clone_directory._relative(source.name))
        records = [json.loads(line) for line in manifest.splitlines() if line]
        file_count = sum(record[0] == "file" for record in records)
        files = [PurePosixPath(record[1]) for record in records if record[0] == "file"]
        directories = [PurePosixPath(record[1]) for record in records if record[0] == "dir"]
        ancestors = {parent for file in files for parent in file.parents}
        if not files or any(directory not in ancestors for directory in directories):
            raise CloneError(
                "Directory propagation through file jobs cannot preserve empty directories; "
                "nothing was copied."
            )
        targets = [
            f"  {m['drive_name']} [{m['drive_id'][:8]}]: {m['root'] or '(not mapped)'} / {m['relative_path']}"
            for m in members if (m["drive_id"], m["relative_path"]) != (member["drive_id"], member["relative_path"])
        ]
        description = (
            f"Clone set: {set_name}\nFrom: {source_path}\nTo: {destination.root / source.name}\n"
            f"{file_count:,} regular file(s); tree SHA-256: {digest}\n\n"
            "Queue these members for later confirmation:\n" + "\n".join(targets) +
            "\n\nThe original remains in place. The destination is copied without overwriting existing files "
            "and separate file jobs queue propagation for regular files."
        )
        return CloneCopyPreview(
            number, (member["drive_id"], member["relative_path"]),
            tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members),
            relative, source_path, info, description, True,
        )
    matches = []
    for number, member in enumerate(members, 1):
        try:
            root = _member_path(member)
        except CloneError:
            continue
        if destination.root.is_relative_to(root):
            relative = destination.root.relative_to(root) / source.name
            matches.append((number, member, relative.as_posix()))
    if len(matches) != 1:
        raise CloneError("Open a directory in exactly one accessible member of the selected clone set.")
    number, member, relative = matches[0]
    selected, root, source_path, info = clone_copy.inspect_copy(
        registry, set_name, number, source.directory.root / source.name, relative
    )
    if (member["drive_id"], member["relative_path"]) != (selected["drive_id"], selected["relative_path"]):
        raise CloneError("Clone membership changed; review again.")
    if root / Path(relative).parent != destination.root:
        raise CloneError("The destination drive mapping changed; review again.")
    expected = (source.device, source.inode, source.mode, source.size, source.mtime_ns, source.ctime_ns)
    current = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if current != expected or source_path != source.directory.root / source.name:
        raise CloneError("The selected source file changed since selection.")
    targets = [
        f"  {m['drive_name']} [{m['drive_id'][:8]}]: {m['root'] or '(not mapped)'} / {m['relative_path']}"
        for m in members if (m["drive_id"], m["relative_path"]) != (member["drive_id"], member["relative_path"])
    ]
    description = (
        f"Clone set: {set_name}\nFrom: {source_path}\nTo: {destination.root / source.name}\n"
        f"Size: {info.st_size:,} bytes\n\nQueue these members for later confirmation:\n" + "\n".join(targets) +
        "\n\nThe original remains in place. Different destination files are never overwritten."
    )
    return CloneCopyPreview(
        number, (selected["drive_id"], selected["relative_path"]),
        tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members),
        relative, source_path, info, description,
    )


class CloneCopyCancelled(Exception):
    pass


class CloneCopyPaused(Exception):
    pass


class CloneCopyScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CloneCopyScreen { align: center middle; }
    CloneCopyScreen #clone-copy-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    CloneCopyScreen #clone-copy-details-scroll { height: 1fr; }
    CloneCopyScreen #clone-copy-status { height: auto; max-height: 6; overflow-y: auto; }
    CloneCopyScreen #clone-copy-actions { height: auto; }
    CloneCopyScreen #clone-copy-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, source: RenameAnchor, destination: DirectoryAnchor):
        super().__init__()
        self.registry_path, self.set_name = registry_path, set_name
        self.source, self.destination = source, destination
        self.preview: CloneCopyPreview | None = None
        self.copy_id: str | None = None
        self.copying = False
        self.pause_requested = threading.Event()

    def compose(self) -> ComposeResult:
        with Vertical(id="clone-copy-dialog"):
            yield Static("Review copy into clone")
            with VerticalScroll(id="clone-copy-details-scroll"):
                yield Static("Loading preview...", id="clone-copy-details")
            yield Static("", id="clone-copy-status")
            with Horizontal(id="clone-copy-actions"):
                yield Button("Copy and queue", id="clone-copy-confirm", variant="warning", disabled=True)
                yield Button("Pause", id="clone-copy-pause", disabled=True)
                yield Button("Cancel", id="clone-copy-cancel")

    def on_mount(self) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                self.preview = _preview(registry, self.set_name, self.source, self.destination)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#clone-copy-details", Static).update(Text(str(exc)))
            return
        self.query_one("#clone-copy-details", Static).update(Text(self.preview.description))
        self.query_one("#clone-copy-confirm", Button).disabled = False

    @on(Button.Pressed, "#clone-copy-confirm")
    def confirm(self) -> None:
        if self.preview is None or self.copying:
            return
        self.copying = True
        self.query_one("#clone-copy-confirm", Button).disabled = True
        self.query_one("#clone-copy-cancel", Button).disabled = True
        self.query_one("#clone-copy-pause", Button).disabled = False
        self._status("Verifying source...")
        self._copy(self.preview)

    @work(thread=True, exclusive=True, group="clone-copy", exit_on_error=False)
    def _copy(self, preview: CloneCopyPreview) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def report(message: str) -> None:
            if worker.is_cancelled:
                raise CloneCopyCancelled()
            if self.pause_requested.is_set():
                raise CloneCopyPaused()
            self.app.call_from_thread(self._status, message)

        def heartbeat() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise CloneCopyCancelled()
            if self.pause_requested.is_set():
                raise CloneCopyPaused()
            now = time.monotonic()
            if now - last_report >= 5:
                report("Still verifying the source file...")
                last_report = now

        try:
            heartbeat()
            if preview.directory:
                def report_directory(done: int, total: int) -> None:
                    heartbeat()
                    if self.pause_requested.is_set():
                        raise CloneCopyPaused()
                    self.app.call_from_thread(
                        self._status,
                        f"Copying directory: {done:,} / {total:,} entries checked",
                    )

                copied = copy_directory_local(
                    self.registry_path, self.source, self.destination, report_directory,
                    allow_clone_destination=True,
                )
                if stat.S_ISDIR(preview.info.st_mode):
                    manifest = clone_directory._manifest(
                        copied.parent, clone_directory._relative(copied.name)
                    )[0]
                    has_files = any(
                        json.loads(line)[0] == "file"
                        for line in manifest.splitlines()
                        if line
                    )
                    if has_files:
                        from .tui_clone_directory import _preview_tree
                        copied_anchor = rename_anchor(copied.parent, copied.name)
                        registry = CloneRegistry(self.registry_path)
                        try:
                            with clone_queue.job_lock(registry):
                                fresh = _preview_tree(
                                    registry, self.set_name, copied_anchor, heartbeat
                                )
                                clone_directory.queue_tree_propagation(
                                    registry, self.set_name, fresh.member_number, fresh.path, heartbeat,
                                    expected_manifest=fresh.manifest,
                                    expected_digest=fresh.digest,
                                    expected_member=fresh.member_key,
                                    expected_members=fresh.members,
                                )
                        finally:
                            registry.close()
                if not worker.is_cancelled:
                    self.app.call_from_thread(self.dismiss, True)
                return
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    fresh = _preview(registry, self.set_name, self.source, self.destination)
                    if fresh != preview or _fingerprint(fresh.info) != _fingerprint(preview.info):
                        raise CloneError("The selection or clone members changed; review again.")
                    copy_id = clone_copy.start_copy(
                        registry, self.set_name, preview.member_number, preview.source, preview.path,
                        progress=heartbeat, expected_member=preview.member_key, expected_stat=preview.info,
                        expected_members=preview.members,
                    )
                    self.copy_id = copy_id
                    report(f"Journaled copy {copy_id}; copying source...")
                    clone_copy.finish_copy(
                        registry, copy_id, progress=report, expected_members=preview.members,
                        expected_directory=(self.destination.device, self.destination.inode),
                    )
            finally:
                registry.close()
        except CloneCopyCancelled:
            return
        except CloneCopyPaused:
            if not worker.is_cancelled:
                message = ("Paused; the copy may be partial, complete, or already queued."
                           if self.copy_id else "Paused before a copy job was recorded; no file was copied.")
                self.app.call_from_thread(self._failed, message)
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one("#clone-copy-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.copying = False
        self.preview = None
        self.query_one("#clone-copy-pause", Button).disabled = True
        self.query_one("#clone-copy-cancel", Button).disabled = False
        detail = (f" Journaled copy {self.copy_id}; review it under Copies and Jobs. If pending, "
                  f"resume under Copies or use `dsync clones copy-resume {self.copy_id}`.") if self.copy_id else ""
        self._status(message + detail)

    @on(Button.Pressed, "#clone-copy-pause")
    def pause(self) -> None:
        if self.copying and not self.query_one("#clone-copy-pause", Button).disabled:
            self.pause_requested.set()
            self.query_one("#clone-copy-pause", Button).disabled = True
            self._status("Pause requested; stopping at a safe checkpoint...")

    @on(Button.Pressed, "#clone-copy-cancel")
    def action_cancel(self) -> None:
        if not self.copying:
            self.dismiss(False)
