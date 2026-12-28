"""Preview and journal marked file copies into a clone member."""

import sqlite3
import stat
import time
from pathlib import Path

from rich.text import Text
from textual import work
from textual.widgets import Button, Static
from textual.worker import get_current_worker

from . import clone_copy, clone_directory, clone_queue
from .clone_compare import _fingerprint
from .clones import CloneError, CloneRegistry
from .tui_bulk_local_transfer import BulkLocalTransferScreen, BulkTransferPaused, BulkTransferStopped
from .tui_clone_copy import CloneCopyPreview, _preview
from .tui_clone_directory import _preview_tree
from .tui_files import DirectoryAnchor, RenameAnchor, rename_anchor
from .tui_local_copy import copy_directory_local


def _preview_all(registry: CloneRegistry, set_name: str, sources: tuple[RenameAnchor, ...],
                 destination: DirectoryAnchor) -> tuple[tuple[RenameAnchor, CloneCopyPreview], ...]:
    if not sources or len({(source.directory, source.name) for source in sources}) != len(sources):
        raise CloneError("Choose distinct entries to copy.")
    if any(source.directory != sources[0].directory for source in sources):
        raise CloneError("Marked entries must come from the same directory.")
    kinds = {stat.S_ISDIR(source.mode) for source in sources}
    if len(kinds) != 1:
        raise CloneError("Copy clone marks must contain only files or only directories.")
    entries = []
    for source in sources:
        try:
            preview = _preview(registry, set_name, source, destination)
        except (CloneError, OSError) as exc:
            raise CloneError(f"{source.directory.root / source.name}: {exc}") from exc
        entries.append((source, preview))
    if len({preview.path for _, preview in entries}) != len(entries):
        raise CloneError("The destination paths must be distinct.")
    first = entries[0][1]
    if any(preview.member_key != first.member_key or preview.members != first.members for _, preview in entries):
        raise CloneError("All copies must target the same clone member with unchanged mappings.")
    return tuple(entries)


def _same_previews(left: tuple[tuple[RenameAnchor, CloneCopyPreview], ...],
                   right: tuple[tuple[RenameAnchor, CloneCopyPreview], ...]) -> bool:
    return len(left) == len(right) and all(
        old_source == new_source and old_preview == new_preview
        and _fingerprint(old_preview.info) == _fingerprint(new_preview.info)
        for (old_source, old_preview), (new_source, new_preview) in zip(left, right)
    )


class BulkCloneCopyScreen(BulkLocalTransferScreen):
    operation = "copy"
    clone_mode = True
    DEFAULT_CSS = """
    BulkCloneCopyScreen { align: center middle; }
    BulkCloneCopyScreen .bulk-local-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    BulkCloneCopyScreen .bulk-local-details-scroll { height: 1fr; }
    BulkCloneCopyScreen .bulk-local-status { height: auto; max-height: 6; overflow-y: auto; }
    BulkCloneCopyScreen .bulk-local-actions { height: auto; }
    BulkCloneCopyScreen .bulk-local-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, sources: tuple[RenameAnchor, ...],
                 destination: DirectoryAnchor):
        super().__init__(registry_path, sources, destination)
        self.set_name = set_name
        self.previews: tuple[tuple[RenameAnchor, CloneCopyPreview], ...] = ()

    @work(thread=True, exclusive=True, group="bulk-local-transfer-preview", exit_on_error=False)
    def _prepare(self) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    previews = _preview_all(registry, self.set_name, self.sources, self.destination)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._preview_error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._ready_clones, previews)

    def _ready_clones(self, previews: tuple[tuple[RenameAnchor, CloneCopyPreview], ...]) -> None:
        self.previews = previews
        details = Text()
        for _, preview in previews:
            details.append_text(Text(preview.description))
            details.append("\n\n")
        self.query_one("#bulk-local-copy-details", Static).update(details)
        self._ready()

    def confirm(self) -> None:
        super().confirm()
        if self.running:
            self.query_one("#bulk-local-copy-pause", Button).disabled = False

    def _transfer(self) -> None:
        worker = get_current_worker()
        current: RenameAnchor | None = None
        last_report = time.monotonic()

        def checkpoint() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise BulkTransferStopped()
            if self.pause_requested.is_set():
                raise BulkTransferPaused()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying the current file...")
                last_report = now

        def report(message: str) -> None:
            checkpoint()
            self.app.call_from_thread(self._status, message)

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    fresh = _preview_all(registry, self.set_name, self.sources, self.destination)
                    if not _same_previews(self.previews, fresh):
                        raise CloneError("The selection or clone members changed; review again.")
                    for current, preview in self.previews:
                        checkpoint()
                        self.app.call_from_thread(
                            self._status, f"Copying {len(self.completed) + 1}/{len(self.sources)}: {current.name}"
                        )
                        latest = _preview(registry, self.set_name, current, self.destination)
                        if not _same_previews(((current, preview),), ((current, latest),)):
                            raise CloneError("The selection or clone members changed; review again.")
                        if preview.directory:
                            def report_directory(done: int, total: int) -> None:
                                checkpoint()
                                self.app.call_from_thread(
                                    self._status,
                                    f"Copying {current.name}: {done:,} / {total:,} entries checked",
                                )

                            copied = copy_directory_local(
                                self.registry_path, current, self.destination, report_directory,
                                allow_clone_destination=True, registry=registry,
                            )
                            copied_anchor = rename_anchor(copied.parent, copied.name)
                            fresh_tree = _preview_tree(
                                registry, self.set_name, copied_anchor, checkpoint
                            )
                            clone_directory.queue_tree_propagation(
                                registry, self.set_name, fresh_tree.member_number, fresh_tree.path,
                                checkpoint,
                                expected_manifest=fresh_tree.manifest,
                                expected_digest=fresh_tree.digest,
                                expected_member=fresh_tree.member_key,
                                expected_members=fresh_tree.members,
                            )
                            self.completed.append(current.name)
                            continue
                        self.current_job = clone_copy.start_copy(
                            registry, self.set_name, preview.member_number, preview.source, preview.path,
                            progress=checkpoint, expected_member=preview.member_key, expected_stat=preview.info,
                            expected_members=preview.members,
                        )
                        try:
                            clone_copy.finish_copy(
                                registry, self.current_job, progress=report, expected_members=preview.members,
                                expected_directory=(self.destination.device, self.destination.inode),
                            )
                        except BulkTransferPaused:
                            if clone_copy.describe_copy(registry, self.current_job)["status"] == "queued":
                                self.completed.append(current.name)
                                self.current_job = None
                            raise
                        self.completed.append(current.name)
                        self.current_job = None
            finally:
                registry.close()
        except BulkTransferStopped:
            return
        except BulkTransferPaused:
            if not worker.is_cancelled:
                recovery = (f" Copy {self.current_job} is journaled; review it under Copies."
                            if self.current_job else "")
                self.app.call_from_thread(
                    self._failed, f"Paused after {len(self.completed)}/{len(self.sources)} copies.{recovery}"
                )
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                location = f" at {current.name}" if current is not None else " before copying any files"
                recovery = (f" Copy {self.current_job} is journaled; review it under Copies."
                            if self.current_job else "")
                self.app.call_from_thread(
                    self._failed, f"Copied {len(self.completed)}/{len(self.sources)}; stopped{location}: {exc}.{recovery}"
                )
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)
