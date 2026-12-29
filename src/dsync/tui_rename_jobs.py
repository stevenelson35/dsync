"""Review and confirm journaled clone-file renames and moves."""

import os
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Header, Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from . import clone_delete, clone_queue, clone_rename
from .clone_compare import _fingerprint, _member_path
from .clones import CloneError, CloneRegistry
from .tui_clone_quarantine import original_name


@dataclass(frozen=True)
class RenameTarget:
    drive_id: str
    name: str
    member_path: str
    root: str | None
    status: str


@dataclass(frozen=True)
class RenamePreview:
    id: str
    set_name: str
    old: str
    new: str
    size: int
    digest: str
    status: str
    source_drive: str
    source_name: str
    source_member: str
    source_root: str | None
    targets: tuple[RenameTarget, ...]


@dataclass(frozen=True)
class RenameDeletionPreview:
    rename: RenamePreview
    ordinary: bool
    member_number: int
    member_key: tuple[str, str]
    expected_stat: os.stat_result
    expected_digest: str
    members: tuple[tuple[str, str, str | None], ...]


def _preview(registry: CloneRegistry, rename_id: str) -> RenamePreview:
    row = clone_rename.describe_rename(registry, rename_id)
    clone_rename.validate_rename_members(registry, row["id"])
    targets = tuple(
        RenameTarget(t["drive_id"], t["drive_name"], t["member_path"], t["root"], t["status"])
        for t in clone_rename.targets(registry, row["id"])
    )
    return RenamePreview(
        row["id"], row["name"], row["old_path"], row["new_path"], row["size"], row["digest"],
        row["status"], row["source_drive"], row["source_name"], row["source_member"], row["source_root"], targets,
    )


def _inspect_rename_deletion(registry: CloneRegistry, set_name: str, rename_id: str,
                             progress: Callable[[], None] | None = None
                             ) -> RenameDeletionPreview | None:
    rename = _preview(registry, rename_id)
    if rename.set_name != set_name or rename.status != "queued" or any(
        target.status != "completed" for target in rename.targets
    ):
        raise CloneError("Only fully applied rename or move jobs can be queued for deletion.")
    members = registry.members(set_name)
    member_key = (rename.source_drive, rename.source_member)
    member_number = next(
        (index for index, member in enumerate(members, start=1)
         if (member["drive_id"], member["relative_path"]) == member_key),
        None,
    )
    if member_number is None:
        raise CloneError("The source member for this rename is no longer in the clone set.")
    path = clone_rename._relative(rename.new)
    member = members[member_number - 1]
    root = _member_path(member)
    try:
        with clone_rename._parent(root, path.parts[:-1]) as fd:
            if clone_rename._stat_at(fd, path.name) is None:
                return None
    except FileNotFoundError:
        return None
    ordinary = original_name(path.name) is None
    inspected_member, inspected_root, info = clone_delete.inspect_deletion(
        registry, set_name, member_number, rename.new, ordinary=ordinary
    )
    if ((inspected_member["drive_id"], inspected_member["relative_path"]) != member_key
            or inspected_root != root):
        raise CloneError("The source member changed while preparing deletion; review again.")
    with clone_rename._parent(root, path.parts[:-1]) as fd:
        verified, digest = clone_rename._hash_at(fd, path.name, progress)
        clone_rename._check_parent(root, path.parts[:-1], fd)
    if (_fingerprint(verified) != _fingerprint(info) or verified.st_size != rename.size
            or digest != rename.digest):
        raise CloneError(f"The file no longer matches its completed rename job: {rename.new}")
    snapshot = tuple((item["drive_id"], item["relative_path"], item["root"]) for item in members)
    return RenameDeletionPreview(
        rename, ordinary, member_number, member_key, info, digest, snapshot
    )


def _bulk_deletion_previews(
    registry: CloneRegistry, set_name: str, progress: Callable[[], None] | None = None
) -> tuple[tuple[RenameDeletionPreview, ...], tuple[str, ...]]:
    rows = [
        row for row in clone_rename.renames(registry)
        if row["name"] == set_name and row["status"] == "queued" and not row["pending"]
    ]
    latest_by_path = {row["new_path"]: row["id"] for row in rows}
    candidates = [row for row in rows if latest_by_path[row["new_path"]] == row["id"]]
    previews: list[RenameDeletionPreview] = []
    skipped = [
        f"{row['new_path']} [{row['id'][:8]}]: superseded by a newer job for this destination"
        for row in rows if latest_by_path[row["new_path"]] != row["id"]
    ]
    for row in candidates:
        if progress:
            progress()
        preview = _inspect_rename_deletion(registry, set_name, row["id"], progress)
        if preview is None:
            skipped.append(f"{row['new_path']} [{row['id'][:8]}]: destination no longer exists")
        else:
            previews.append(preview)
    return tuple(previews), tuple(skipped)


def _describe(preview: RenamePreview) -> Text:
    result = Text(
        f"Rename {preview.id}\n{preview.set_name}: {preview.old} -> {preview.new}\n"
        f"{preview.size:,} bytes; SHA-256 {preview.digest}\n"
        f"Source: {preview.source_name} [{preview.source_drive[:8]}] ({preview.status})\n"
        f"  {preview.source_root or '(not mapped)'} / {preview.source_member}\n\nTargets:\n"
    )
    for target in preview.targets:
        result.append(f"  {target.name} [{target.drive_id[:8]}]: {target.status}\n"
                      f"    {target.root or '(not mapped)'} / {target.member_path}\n")
    return result


class ConfirmRenameJobScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmRenameJobScreen { align: center middle; }
    ConfirmRenameJobScreen #rename-job-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    ConfirmRenameJobScreen #rename-job-confirm-details { height: 1fr; }
    ConfirmRenameJobScreen #rename-job-confirm-actions { height: auto; }
    ConfirmRenameJobScreen #rename-job-confirm-actions Button { margin-right: 1; }
    """

    def __init__(self, preview: RenamePreview):
        super().__init__()
        self.preview = preview

    def compose(self) -> ComposeResult:
        with Vertical(id="rename-job-dialog"):
            yield Static("Review this rename or move before continuing")
            with VerticalScroll(id="rename-job-confirm-details"):
                yield Static(_describe(self.preview))
                yield Static(
                    "Resume the source rename or move?" if self.preview.status == "local_pending" else
                    "Rename or move matching files on available targets? Existing names will not be overwritten."
                )
            with Horizontal(id="rename-job-confirm-actions"):
                yield Button("Confirm", id="rename-job-confirm", variant="warning")
                yield Button("Cancel", id="rename-job-cancel")

    @on(Button.Pressed, "#rename-job-confirm")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#rename-job-cancel")
    def action_cancel(self) -> None:
        self.dismiss(False)


class ConfirmBulkRenameScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmBulkRenameScreen { align: center middle; }
    ConfirmBulkRenameScreen #bulk-rename-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    ConfirmBulkRenameScreen #bulk-rename-preview { height: 1fr; }
    ConfirmBulkRenameScreen #bulk-rename-actions { height: auto; }
    ConfirmBulkRenameScreen #bulk-rename-actions Button { margin-right: 1; }
    """

    def __init__(self, previews: tuple[RenamePreview, ...], mode: Literal["sources", "targets"] = "targets"):
        super().__init__()
        self.previews, self.mode = previews, mode

    def compose(self) -> ComposeResult:
        with Vertical(id="bulk-rename-dialog"):
            yield Static(Text(f"Review {len(self.previews):,} rename or move job(s)"))
            with VerticalScroll(id="bulk-rename-preview"):
                yield Static(
                    "Only the displayed source operations will be resumed. Targets remain pending for "
                    "separate confirmation. Existing names are never overwritten. The batch stops at "
                    "the first error; earlier changes remain." if self.mode == "sources" else
                    "Only pending targets of the jobs shown will be applied. Source renames awaiting "
                    "recovery are excluded. Existing names are never overwritten; offline or missing "
                    "targets remain pending. The batch stops at the first error; earlier changes remain."
                )
                details = Text()
                for preview in self.previews:
                    details.append_text(_describe(preview))
                    details.append("\n")
                yield Static(details, id="bulk-rename-details")
            with Horizontal(id="bulk-rename-actions"):
                yield Button("Resume sources" if self.mode == "sources" else "Apply targets",
                             id="confirm-bulk-rename", variant="warning")
                yield Button("Cancel", id="cancel-bulk-rename")

    @on(Button.Pressed, "#confirm-bulk-rename")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#cancel-bulk-rename")
    def action_cancel(self) -> None:
        self.dismiss(False)


class ConfirmBulkRenameDeletionScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmBulkRenameDeletionScreen { align: center middle; }
    ConfirmBulkRenameDeletionScreen #bulk-rename-deletion-dialog {
        width: 90%; max-width: 100; height: 85%; max-height: 32;
        background: $surface; border: solid $warning; padding: 1 2;
    }
    ConfirmBulkRenameDeletionScreen #bulk-rename-deletion-details { height: 1fr; }
    ConfirmBulkRenameDeletionScreen #bulk-rename-deletion-actions { height: auto; }
    ConfirmBulkRenameDeletionScreen #bulk-rename-deletion-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, previews: tuple[RenameDeletionPreview, ...], skipped: tuple[str, ...]):
        super().__init__()
        self.previews, self.skipped = previews, skipped

    def compose(self) -> ComposeResult:
        with Vertical(id="bulk-rename-deletion-dialog"):
            yield Static(Text(f"Review {len(self.previews):,} deletion job(s) from Renames"))
            with VerticalScroll(id="bulk-rename-deletion-details"):
                yield Static(
                    "Queueing makes no filesystem changes. Applying the queued jobs under Deletions "
                    "permanently deletes matching files and requires a separate DELETE confirmation. "
                    "The batch stops at the first error; earlier jobs remain queued."
                )
                details = Text()
                for preview in self.previews:
                    details.append(
                        f"\nRename {preview.rename.id[:8]}: {preview.rename.old} -> {preview.rename.new}\n"
                        f"File: {preview.rename.size:,} bytes; SHA-256 {preview.expected_digest}\n"
                        f"Type: {'ordinary' if preview.ordinary else 'quarantined'} deletion\n"
                        f"Source {preview.rename.source_name} [{preview.rename.source_drive[:8]}]: "
                        f"{preview.rename.source_root or '(not mapped)'} / {preview.rename.source_member}\n"
                        "Targets:\n"
                    )
                    for target in preview.rename.targets:
                        details.append(
                            f"  {target.name} [{target.drive_id[:8]}]: "
                            f"{target.root or '(not mapped)'} / {target.member_path}\n"
                        )
                if self.skipped:
                    details.append("\nExcluded destinations and superseded history entries:\n")
                    for path in self.skipped:
                        details.append(f"  {path}\n")
                yield Static(details, id="bulk-rename-deletion-review")
            yield Input(placeholder="Type QUEUE", id="bulk-rename-deletion-confirmation")
            with Horizontal(id="bulk-rename-deletion-actions"):
                yield Button("Queue reviewed jobs", id="confirm-bulk-rename-deletion",
                             variant="warning", compact=True, disabled=True)
                yield Button("Cancel", id="cancel-bulk-rename-deletion", compact=True)

    @on(Input.Changed, "#bulk-rename-deletion-confirmation")
    def changed(self) -> None:
        self.query_one("#confirm-bulk-rename-deletion", Button).disabled = (
            self.query_one("#bulk-rename-deletion-confirmation", Input).value != "QUEUE"
        )

    @on(Button.Pressed, "#confirm-bulk-rename-deletion")
    def confirm(self) -> None:
        if not self.query_one("#confirm-bulk-rename-deletion", Button).disabled:
            self.dismiss(True)

    @on(Button.Pressed, "#cancel-bulk-rename-deletion")
    def action_cancel(self) -> None:
        self.dismiss(False)


class RenameCancelled(Exception):
    pass


class RenameJobsScreen(Screen):
    BINDINGS = [("escape", "back", "Dashboard")]
    DEFAULT_CSS = """
    RenameJobsScreen #rename-jobs-columns { height: 1fr; }
    RenameJobsScreen #rename-jobs-list-column, RenameJobsScreen #rename-jobs-detail-column {
        width: 1fr; border: solid $primary; padding: 0 1;
    }
    RenameJobsScreen #rename-jobs-list, RenameJobsScreen #rename-jobs-detail-scroll { height: 1fr; }
    RenameJobsScreen #rename-jobs-status { height: auto; max-height: 7; overflow-y: auto; }
    RenameJobsScreen #rename-jobs-actions, RenameJobsScreen #rename-jobs-bulk-actions,
    RenameJobsScreen #rename-jobs-recovery-actions { height: auto; }
    RenameJobsScreen #rename-jobs-actions Button, RenameJobsScreen #rename-jobs-bulk-actions Button,
    RenameJobsScreen #rename-jobs-recovery-actions Button {
        min-width: 1; margin-right: 1;
    }
    """

    def __init__(self, registry_path: Path, set_name: str):
        super().__init__()
        self.registry_path, self.set_name = registry_path, set_name
        self.jobs: list[tuple[str, str, str, int]] = []
        self.preview: RenamePreview | None = None
        self.selected_id: str | None = None
        self.running = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(Text(f"Clone renames and moves: {self.set_name}"))
        with Horizontal(id="rename-jobs-columns"):
            with Vertical(id="rename-jobs-list-column"):
                yield Static("Select a rename")
                yield OptionList(id="rename-jobs-list", markup=False)
            with Vertical(id="rename-jobs-detail-column"):
                with VerticalScroll(id="rename-jobs-detail-scroll"):
                    yield Static("", id="rename-jobs-details")
                yield Static("", id="rename-jobs-status")
                with Horizontal(id="rename-jobs-actions"):
                    yield Button("Continue", id="rename-jobs-apply", compact=True, disabled=True)
                    yield Button("Refresh", id="rename-jobs-refresh", compact=True)
                    yield Button("Back", id="rename-jobs-back", compact=True)
                with Horizontal(id="rename-jobs-bulk-actions"):
                    yield Button("Apply queued targets", id="rename-jobs-apply-pending", compact=True, disabled=True)
                    yield Button("Queue deletions", id="rename-jobs-queue-deletions", compact=True, disabled=True)
                with Horizontal(id="rename-jobs-recovery-actions"):
                    yield Button("Resume pending sources", id="rename-jobs-resume-pending", compact=True, disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        self.load_jobs()

    def load_jobs(self) -> None:
        self.preview = None
        self.jobs = []
        self.query_one("#rename-jobs-apply", Button).disabled = True
        self.query_one("#rename-jobs-apply-pending", Button).disabled = True
        self.query_one("#rename-jobs-queue-deletions", Button).disabled = True
        self.query_one("#rename-jobs-resume-pending", Button).disabled = True
        self.query_one("#rename-jobs-list", OptionList).clear_options()
        self.query_one("#rename-jobs-details", Static).update("Loading renames...")
        self._load()

    @work(thread=True, exclusive=True, group="rename-jobs-load", exit_on_error=False)
    def _load(self) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                jobs = [(r["id"], r["old_path"], r["status"], r["pending"] or 0)
                        for r in clone_rename.renames(registry) if r["name"] == self.set_name]
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_jobs, jobs)

    def _show_jobs(self, jobs: list[tuple[str, str, str, int]]) -> None:
        self.jobs = jobs
        self.query_one("#rename-jobs-apply-pending", Button).disabled = not any(
            status == "queued" and pending for _, _, status, pending in jobs
        )
        self.query_one("#rename-jobs-resume-pending", Button).disabled = not any(
            status == "local_pending" for _, _, status, _ in jobs
        )
        self.query_one("#rename-jobs-queue-deletions", Button).disabled = not any(
            status == "queued" and pending == 0 for _, _, status, pending in jobs
        )
        options = self.query_one("#rename-jobs-list", OptionList)
        options.add_options([Option(Text(f"{path} ({status}, {pending} pending) [{job_id[:8]}]"))
                             for job_id, path, status, pending in jobs])
        if jobs:
            index = next((i for i, job in enumerate(jobs) if job[0] == self.selected_id), 0)
            options.highlighted = index
            self.load_preview(jobs[index][0])
        else:
            self.selected_id = None
            self.query_one("#rename-jobs-details", Static).update("No renames in this clone set.")

    @on(OptionList.OptionHighlighted, "#rename-jobs-list")
    def select_job(self, event: OptionList.OptionHighlighted) -> None:
        if not self.running and event.option_index < len(self.jobs):
            self.load_preview(self.jobs[event.option_index][0])

    def load_preview(self, rename_id: str) -> None:
        self.selected_id = rename_id
        self.preview = None
        self.query_one("#rename-jobs-apply", Button).disabled = True
        self.query_one("#rename-jobs-details", Static).update("Loading rename details...")
        self._read_preview(rename_id)

    @work(thread=True, exclusive=True, group="rename-jobs-preview", exit_on_error=False)
    def _read_preview(self, rename_id: str) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                preview = _preview(registry, rename_id)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_preview, preview)

    def _show_preview(self, preview: RenamePreview) -> None:
        if self.selected_id != preview.id or self.running:
            return
        self.preview = preview
        self.query_one("#rename-jobs-details", Static).update(_describe(preview))
        button = self.query_one("#rename-jobs-apply", Button)
        button.label = "Resume source" if preview.status == "local_pending" else "Apply targets"
        button.disabled = preview.status != "local_pending" and not any(t.status == "pending" for t in preview.targets)

    @on(Button.Pressed, "#rename-jobs-apply")
    def apply(self) -> None:
        preview = self.preview
        if self.running or preview is None:
            return

        def confirmed(accept: bool) -> None:
            if accept:
                self.running = True
                for selector in ("#rename-jobs-list", "#rename-jobs-apply", "#rename-jobs-apply-pending",
                                 "#rename-jobs-queue-deletions", "#rename-jobs-resume-pending",
                                 "#rename-jobs-refresh", "#rename-jobs-back"):
                    self.query_one(selector).disabled = True
                self._status("Verifying...")
                self._apply(preview)

        self.app.push_screen(ConfirmRenameJobScreen(preview), confirmed)

    @on(Button.Pressed, "#rename-jobs-apply-pending")
    def apply_pending(self) -> None:
        if self.running or not any(status == "queued" and pending for _, _, status, pending in self.jobs):
            return
        self._start_bulk("targets")

    @on(Button.Pressed, "#rename-jobs-resume-pending")
    def resume_pending(self) -> None:
        if self.running or not any(status == "local_pending" for _, _, status, _ in self.jobs):
            return
        self._start_bulk("sources")

    @on(Button.Pressed, "#rename-jobs-queue-deletions")
    def queue_deletions(self) -> None:
        if self.running or not any(
            status == "queued" and pending == 0 for _, _, status, pending in self.jobs
        ):
            return
        self.running = True
        for selector in ("#rename-jobs-list", "#rename-jobs-apply", "#rename-jobs-apply-pending",
                         "#rename-jobs-queue-deletions", "#rename-jobs-resume-pending",
                         "#rename-jobs-refresh", "#rename-jobs-back"):
            self.query_one(selector).disabled = True
        self._status("Preparing completed rename destinations for deletion review...")
        self._prepare_bulk_deletions()

    @work(thread=True, exclusive=True, group="rename-job-delete-preview", exit_on_error=False)
    def _prepare_bulk_deletions(self) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def checkpoint() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise RenameCancelled()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still checking completed rename destinations...")
                last_report = now

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    previews, skipped = _bulk_deletion_previews(registry, self.set_name, checkpoint)
            finally:
                registry.close()
        except RenameCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._finished, f"Could not prepare deletion jobs: {exc}")
            return
        if worker.is_cancelled:
            return
        if previews:
            self.app.call_from_thread(self._confirm_bulk_deletions, previews, skipped)
        else:
            skipped_text = f" Excluded: {'; '.join(skipped)}." if skipped else ""
            self.app.call_from_thread(
                self._finished, f"No current file destinations are eligible for deletion.{skipped_text}"
            )

    def _confirm_bulk_deletions(
        self, previews: tuple[RenameDeletionPreview, ...], skipped: tuple[str, ...]
    ) -> None:
        def confirmed(accept: bool) -> None:
            if accept:
                self._status("Rechecking reviewed rename destinations...")
                self._queue_bulk_deletions(previews)
            else:
                self._finished("No deletion jobs queued.")

        self.app.push_screen(ConfirmBulkRenameDeletionScreen(previews, skipped), confirmed)

    @work(thread=True, exclusive=True, group="rename-job-delete", exit_on_error=False)
    def _queue_bulk_deletions(self, previews: tuple[RenameDeletionPreview, ...]) -> None:
        worker = get_current_worker()
        current: RenameDeletionPreview | None = None
        queued = 0
        last_report = time.monotonic()

        def checkpoint() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise RenameCancelled()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying the current file...")
                last_report = now

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    for current in previews:
                        checkpoint()
                        fresh = _inspect_rename_deletion(
                            registry, self.set_name, current.rename.id, checkpoint
                        )
                        if (fresh is None or fresh.rename != current.rename or fresh.ordinary != current.ordinary
                                or fresh.member_number != current.member_number
                                or fresh.member_key != current.member_key or fresh.members != current.members
                                or fresh.expected_digest != current.expected_digest
                                or _fingerprint(fresh.expected_stat) != _fingerprint(current.expected_stat)):
                            raise CloneError("A rename or destination changed since review; refresh and review again.")
                    for current in previews:
                        checkpoint()
                        self.app.call_from_thread(
                            self._status,
                            f"Queueing deletion {queued + 1}/{len(previews)}: {current.rename.new}",
                        )
                        clone_delete.queue_deletion(
                            registry, self.set_name, current.member_number, current.rename.new, checkpoint,
                            expected_member=current.member_key, expected_stat=current.expected_stat,
                            expected_digest=current.expected_digest, expected_members=current.members,
                            ordinary=current.ordinary,
                        )
                        queued += 1
            finally:
                registry.close()
        except RenameCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                location = f" at {current.rename.new}" if current is not None else ""
                self.app.call_from_thread(
                    self._finished,
                    f"Queued {queued}/{len(previews)} deletion job(s); stopped{location}: {exc}. "
                    "No files were deleted; review any queued jobs under Deletions.",
                )
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(
                self._finished,
                f"Queued {queued} deletion job(s) from Renames; no files were deleted. Review under Deletions.",
            )

    def _start_bulk(self, mode: Literal["sources", "targets"]) -> None:
        self.running = True
        for selector in ("#rename-jobs-list", "#rename-jobs-apply", "#rename-jobs-apply-pending",
                         "#rename-jobs-queue-deletions", "#rename-jobs-resume-pending",
                         "#rename-jobs-refresh", "#rename-jobs-back"):
            self.query_one(selector).disabled = True
        self._status("Preparing pending sources for review..." if mode == "sources" else
                     "Preparing queued targets for review...")
        self._prepare_bulk(mode)

    @work(thread=True, exclusive=True, group="rename-job-apply", exit_on_error=False)
    def _prepare_bulk(self, mode: Literal["sources", "targets"]) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    previews = []
                    for job in clone_rename.renames(registry):
                        if worker.is_cancelled:
                            return
                        eligible = (job["status"] == "local_pending" if mode == "sources" else
                                    job["status"] == "queued" and bool(job["pending"]))
                        if job["name"] == self.set_name and eligible:
                            previews.append(_preview(registry, job["id"]))
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._finished, f"Could not prepare jobs: {exc}")
            return
        if not worker.is_cancelled:
            if previews:
                self.app.call_from_thread(self._confirm_bulk, tuple(previews), mode)
            else:
                self.app.call_from_thread(self._finished, "No pending sources." if mode == "sources" else
                                          "No queued targets.")

    def _confirm_bulk(self, previews: tuple[RenamePreview, ...], mode: Literal["sources", "targets"]) -> None:
        def confirmed(accept: bool) -> None:
            if accept:
                self._status("Preparing reviewed sources..." if mode == "sources" else "Preparing reviewed targets...")
                self._apply_bulk(previews, mode)
            else:
                self._finished("No jobs applied.")

        self.app.push_screen(ConfirmBulkRenameScreen(previews, mode), confirmed)

    @work(thread=True, exclusive=True, group="rename-job-apply", exit_on_error=False)
    def _apply_bulk(self, previews: tuple[RenamePreview, ...], mode: Literal["sources", "targets"]) -> None:
        worker = get_current_worker()
        messages: deque[str] = deque(maxlen=4)
        finished = pending_jobs = pending_targets = 0
        current: RenamePreview | None = None
        last_report = time.monotonic()

        def progress(message: str) -> None:
            if worker.is_cancelled:
                raise RenameCancelled()
            messages.append(message)
            self.app.call_from_thread(self._status, "\n".join(messages))

        def heartbeat() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise RenameCancelled()
            now = time.monotonic()
            if now - last_report >= 5:
                progress("Still verifying the source file...")
                last_report = now

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    for current in previews:
                        if worker.is_cancelled:
                            raise RenameCancelled()
                        if _preview(registry, current.id) != current:
                            raise CloneError("Rename or mappings changed since preview; refresh and review again.")
                    for current in previews:
                        if _preview(registry, current.id) != current:
                            raise CloneError("Rename or mappings changed since preview; refresh and review again.")
                        progress(f"Job {finished + 1}/{len(previews)}: {current.old} -> {current.new}")
                        if mode == "sources":
                            clone_rename.finish_file_rename(registry, current.id, progress=heartbeat)
                            remaining = 0
                        else:
                            remaining = clone_rename.apply_file_rename(registry, current.id, progress=progress)
                        finished += 1
                        pending_jobs += bool(remaining)
                        pending_targets += remaining
            finally:
                registry.close()
            result = (f"Resumed {finished}/{len(previews)} source job(s); targets need separate confirmation."
                      if mode == "sources" else
                      f"Processed {finished}/{len(previews)} job(s); "
                      f"{pending_jobs} job(s) have {pending_targets} pending target(s).")
        except RenameCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            job = f" at {current.old} [{current.id}]" if current is not None else ""
            if mode == "sources":
                result = (f"Stopped after {finished}/{len(previews)} job(s){job}: {exc}. "
                          "The current source may have moved; review both names before retrying. "
                          "Targets were not applied.")
            else:
                result = (f"Stopped after {finished}/{len(previews)} job(s){job}: {exc}. "
                          f"Earlier jobs have {pending_targets} pending target(s). "
                          "The current job may be partially applied; review remaining jobs.")
        if not worker.is_cancelled:
            self.app.call_from_thread(self._finished, "\n".join([*messages, result]))

    @work(thread=True, exclusive=True, group="rename-job-apply", exit_on_error=False)
    def _apply(self, preview: RenamePreview) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def report(message: str) -> None:
            if worker.is_cancelled:
                raise RenameCancelled()
            self.app.call_from_thread(self._status, message)

        def heartbeat() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise RenameCancelled()
            now = time.monotonic()
            if now - last_report >= 5:
                report("Still verifying the source file...")
                last_report = now

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    if _preview(registry, preview.id) != preview:
                        raise CloneError("Rename or mappings changed since preview; refresh and review again.")
                    if preview.status == "local_pending":
                        clone_rename.finish_file_rename(registry, preview.id, progress=heartbeat)
                        result = "Source rename complete; other members remain pending."
                    else:
                        remaining = clone_rename.apply_file_rename(registry, preview.id, progress=report)
                        result = (f"{remaining} target(s) remain pending; reconnect or remap and retry."
                                  if remaining else "All queued targets verified.")
            finally:
                registry.close()
        except RenameCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            result = f"Could not complete rename: {exc}"
        if not worker.is_cancelled:
            self.app.call_from_thread(self._finished, result)

    def _status(self, message: str) -> None:
        self.query_one("#rename-jobs-status", Static).update(Text(message))

    def _finished(self, message: str) -> None:
        self.running = False
        for selector in ("#rename-jobs-list", "#rename-jobs-refresh", "#rename-jobs-back"):
            self.query_one(selector).disabled = False
        self._status(message)
        self.load_jobs()

    def _error(self, message: str) -> None:
        self.preview = None
        self.query_one("#rename-jobs-apply", Button).disabled = True
        self.query_one("#rename-jobs-details", Static).update(Text(f"Cannot load rename: {message}"))

    @on(Button.Pressed, "#rename-jobs-refresh")
    def refresh_jobs(self) -> None:
        if not self.running:
            self.load_jobs()

    @on(Button.Pressed, "#rename-jobs-back")
    def action_back(self) -> None:
        if not self.running:
            self.dismiss(None)
