"""Preview and journal marked clone-file moves."""

import sqlite3
import time
from pathlib import Path

from rich.text import Text
from textual import work
from textual.widgets import Static
from textual.worker import get_current_worker

from . import clone_queue, clone_rename
from .clone_compare import _fingerprint
from .clones import CloneError, CloneRegistry
from .tui_bulk_local_transfer import BulkLocalTransferScreen
from .tui_clone_move import CloneMoveCancelled, CloneMovePreview, _preview
from .tui_files import DirectoryAnchor, RenameAnchor


def _preview_all(registry: CloneRegistry, set_name: str, sources: tuple[RenameAnchor, ...],
                 destination: DirectoryAnchor) -> tuple[tuple[RenameAnchor, CloneMovePreview], ...]:
    if not sources or len({(source.directory, source.name) for source in sources}) != len(sources):
        raise CloneError("Choose distinct clone files to move.")
    if any(source.directory != sources[0].directory for source in sources):
        raise CloneError("Marked entries must come from the same directory.")
    if sources[0].directory.device != destination.device:
        raise CloneError("Clone moves across filesystems are not supported.")
    entries = []
    for source in sources:
        try:
            preview = _preview(registry, set_name, source, destination)
        except (CloneError, OSError) as exc:
            raise CloneError(f"{source.directory.root / source.name}: {exc}") from exc
        entries.append((source, preview))
    first = entries[0][1]
    if any(preview.member_key != first.member_key or preview.members != first.members for _, preview in entries):
        raise CloneError("All marked files must be in the same clone member with unchanged mappings.")
    return tuple(entries)


def _same_previews(left: tuple[tuple[RenameAnchor, CloneMovePreview], ...],
                   right: tuple[tuple[RenameAnchor, CloneMovePreview], ...]) -> bool:
    return len(left) == len(right) and all(
        old_source == new_source and old_preview == new_preview
        and _fingerprint(old_preview.info) == _fingerprint(new_preview.info)
        and (old_preview.destination_info.st_dev, old_preview.destination_info.st_ino)
        == (new_preview.destination_info.st_dev, new_preview.destination_info.st_ino)
        for (old_source, old_preview), (new_source, new_preview) in zip(left, right)
    )


class BulkCloneMoveScreen(BulkLocalTransferScreen):
    clone_mode = True
    DEFAULT_CSS = """
    BulkCloneMoveScreen { align: center middle; }
    BulkCloneMoveScreen .bulk-local-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    BulkCloneMoveScreen .bulk-local-details-scroll { height: 1fr; }
    BulkCloneMoveScreen .bulk-local-status { height: auto; max-height: 6; overflow-y: auto; }
    BulkCloneMoveScreen .bulk-local-actions { height: auto; }
    BulkCloneMoveScreen .bulk-local-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, sources: tuple[RenameAnchor, ...],
                 destination: DirectoryAnchor):
        super().__init__(registry_path, sources, destination)
        self.set_name = set_name
        self.previews: tuple[tuple[RenameAnchor, CloneMovePreview], ...] = ()
        self.current_job: str | None = None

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

    def _ready_clones(self, previews: tuple[tuple[RenameAnchor, CloneMovePreview], ...]) -> None:
        self.previews = previews
        details = Text()
        for source, _ in previews:
            details.append(f"From: {source.directory.root / source.name}\n"
                           f"To:   {self.destination.root / source.name}\n\n")
        details.append("Other members to queue:\n")
        for drive_id, member_path, root in previews[0][1].members:
            if (drive_id, member_path) != previews[0][1].member_key:
                details.append(f"  [{drive_id[:8]}] {root or '(not mapped)'} / {member_path}\n")
        self.query_one("#bulk-local-move-details", Static).update(details)
        self._ready()

    def _transfer(self) -> None:
        worker = get_current_worker()
        current: RenameAnchor | None = None
        last_report = time.monotonic()

        def checkpoint() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise CloneMoveCancelled()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying the current file...")
                last_report = now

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
                            self._status, f"Moving {len(self.completed) + 1}/{len(self.sources)}: {current.name}"
                        )
                        latest = _preview(registry, self.set_name, current, self.destination)
                        if not _same_previews(((current, preview),), ((current, latest),)):
                            raise CloneError("The selection or clone members changed; review again.")
                        self.current_job = clone_rename.start_file_move(
                            registry, self.set_name, preview.member_number, preview.source, preview.destination,
                            checkpoint, expected_member=preview.member_key, expected_stat=preview.info,
                            expected_members=preview.members, expected_destination=preview.destination_info,
                        )
                        clone_rename.finish_file_rename(
                            registry, self.current_job, progress=checkpoint,
                            expected_destination=(self.destination.device, self.destination.inode),
                        )
                        self.completed.append(current.name)
                        self.current_job = None
            finally:
                registry.close()
        except CloneMoveCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                location = f" at {current.name}" if current is not None else " before moving any entries"
                recovery = (f" Move {self.current_job} is journaled; review it under Renames."
                            if self.current_job else "")
                self.app.call_from_thread(
                    self._failed,
                    f"Moved {len(self.completed)}/{len(self.sources)}; stopped{location}: {exc}.{recovery}",
                )
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)
