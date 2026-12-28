"""Review and confirm journaled clone-file renames and moves."""

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Header, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from . import clone_queue, clone_rename
from .clones import CloneError, CloneRegistry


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
    RenameJobsScreen #rename-jobs-actions { height: auto; }
    RenameJobsScreen #rename-jobs-actions Button { min-width: 1; margin-right: 1; }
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
        yield Footer()

    def on_mount(self) -> None:
        self.load_jobs()

    def load_jobs(self) -> None:
        self.preview = None
        self.query_one("#rename-jobs-apply", Button).disabled = True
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
                for selector in ("#rename-jobs-list", "#rename-jobs-apply", "#rename-jobs-refresh", "#rename-jobs-back"):
                    self.query_one(selector).disabled = True
                self._status("Verifying...")
                self._apply(preview)

        self.app.push_screen(ConfirmRenameJobScreen(preview), confirmed)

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
