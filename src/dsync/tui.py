"""Clone-set dashboard, comparison results, and file browser."""

import asyncio
import os
import sqlite3
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen, Screen
from textual.suggester import Suggester
from textual.widgets import Button, Footer, Header, Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from . import clone_directory, clone_queue, clone_rename
from .clone_compare import Comparison, _member_path, compare_set
from .clones import CloneError, CloneRegistry
from .inventory import InventoryError, marker
from .tui_bulk_local_delete import BulkLocalDeleteScreen
from .tui_bulk_clone_rename import BulkCloneRenameScreen
from .tui_bulk_clone_move import BulkCloneMoveScreen
from .tui_bulk_clone_directory_move import BulkCloneDirectoryMoveScreen
from .tui_bulk_clone_copy import BulkCloneCopyScreen
from .tui_bulk_clone_delete import BulkCloneDeleteScreen
from .tui_bulk_local_rename import BulkLocalRenameScreen
from .tui_bulk_local_transfer import BulkLocalCopyScreen, BulkLocalMoveScreen
from .tui_clone_copy import CloneCopyScreen
from .tui_clone_directory import CloneDirectoryMoveScreen, CloneDirectoryQueueScreen, DirectoryMoveJobsScreen
from .tui_clone_delete import CloneDeleteScreen
from .tui_clone_directory_delete import CloneDirectoryDeleteScreen
from .tui_clone_move import CloneMoveScreen
from .tui_clone_quarantine import CloneQuarantineScreen, original_name, quarantine_name
from .tui_clone_rename import CloneRenameScreen
from .tui_copy_jobs import CopyJobsScreen
from .tui_delete_jobs import DeletionJobsScreen
from .tui_files import DirectoryAnchor, CreateDirectoryScreen, RenameAnchor, RenameScreen, directory_anchor, rename_anchor
from .tui_groups import GroupScreen
from .tui_jobs import JobsScreen
from .tui_local_copy import LocalCopyScreen
from .tui_local_delete import LocalDeleteScreen
from .tui_local_move import LocalMoveScreen
from .tui_local_move_jobs import LocalMoveJobsScreen
from .tui_members import RemoveMemberScreen
from .tui_picker import DirectoryPicker
from .tui_rename_jobs import RenameJobsScreen


class DirectoryPathSuggester(Suggester):
    def __init__(self, pane: "DirectoryPane"):
        super().__init__(use_cache=False, case_sensitive=True)
        self.pane = pane

    @staticmethod
    def _suggest(value: str) -> str | None:
        parent, fragment = os.path.split(value)
        prefix = value[:len(value) - len(fragment)] if fragment else value
        directory = os.path.expanduser(parent or ".")
        try:
            with os.scandir(directory) as entries:
                matches = []
                for entry in entries:
                    if (not entry.name.startswith(fragment)
                            or (entry.name.startswith(".") and not fragment.startswith("."))):
                        continue
                    try:
                        if entry.is_dir():
                            matches.append(entry.name)
                    except FileNotFoundError:
                        continue
        except (FileNotFoundError, NotADirectoryError):
            return None
        if not matches:
            return None
        name = fragment if fragment in matches else min(matches, key=lambda item: (item.casefold(), item))
        return f"{prefix}{name}/"

    async def get_suggestion(self, value: str) -> str | None:
        try:
            return await asyncio.to_thread(self._suggest, value)
        except (OSError, ValueError) as exc:
            if self.pane.is_mounted and self.pane.query_one(".directory-path", Input).value == value:
                self.pane.query_one(".directory-status", Static).update(Text(f"Cannot suggest directories: {exc}"))
            return None


class DirectoryPane(Vertical):
    PAGE_SIZE = 250

    class MoveMarkedToOther(Message):
        def __init__(self, pane: "DirectoryPane", sources: tuple[RenameAnchor, ...]):
            super().__init__()
            self.pane = pane
            self.sources = sources

    class CopyMarkedToOther(Message):
        def __init__(self, pane: "DirectoryPane", sources: tuple[RenameAnchor, ...]):
            super().__init__()
            self.pane = pane
            self.sources = sources

    class CopyMarkedClonesToOther(Message):
        def __init__(self, pane: "DirectoryPane", sources: tuple[RenameAnchor, ...]):
            super().__init__()
            self.pane = pane
            self.sources = sources

    class MoveMarkedClonesToOther(Message):
        def __init__(self, pane: "DirectoryPane", sources: tuple[RenameAnchor, ...]):
            super().__init__()
            self.pane = pane
            self.sources = sources

    class CopyToOther(Message):
        def __init__(self, pane: "DirectoryPane", source: RenameAnchor):
            super().__init__()
            self.pane = pane
            self.source = source

    class MoveToOther(Message):
        def __init__(self, pane: "DirectoryPane", source: RenameAnchor):
            super().__init__()
            self.pane = pane
            self.source = source

    class MoveLocal(Message):
        def __init__(self, pane: "DirectoryPane", source: RenameAnchor):
            super().__init__()
            self.pane = pane
            self.source = source

    class CopyLocal(Message):
        def __init__(self, pane: "DirectoryPane", source: RenameAnchor):
            super().__init__()
            self.pane = pane
            self.source = source

    def __init__(self, title: str, initial: Path, registry_path: Path, set_name: str | None):
        super().__init__(classes="directory-pane")
        self.title = title
        self.initial = initial
        self.registry_path = registry_path
        self.set_name = set_name
        self.current: Path | None = None
        self.entries: list[tuple[str, bool, bool]] = []
        self.page = 0
        self.selected_entry: str | None = None
        self.marked: dict[str, RenameAnchor] = {}

    def compose(self) -> ComposeResult:
        yield Static(f"{self.title} (Right arrow: complete path)", classes="pane-title")
        yield Input(str(self.initial), placeholder="Directory path", classes="directory-path",
                    suggester=DirectoryPathSuggester(self))
        with Horizontal(classes="pane-controls"):
            yield Button("Open", classes="open", compact=True)
            yield Button("Up", classes="up", compact=True)
            yield Button("Previous", classes="previous", compact=True)
            yield Button("Next", classes="next", compact=True)
        with Horizontal(classes="pane-controls"):
            yield Button("New dir", classes="new-directory", compact=True)
            yield Button("Rename", classes="rename-entry", compact=True, disabled=True)
            yield Button("Clone rename", classes="clone-rename-entry", compact=True, disabled=True)
        with Horizontal(classes="pane-controls"):
            yield Button("Copy to other pane", classes="copy-to-other", compact=True, disabled=True)
            yield Button("Delete...", classes="delete-entry", compact=True, disabled=True)
        with Horizontal(classes="pane-controls"):
            yield Button("Move to other pane", classes="move-to-other", compact=True, disabled=True)
            yield Button("Quarantine", classes="quarantine-entry", compact=True, disabled=True)
        with Horizontal(classes="pane-controls"):
            yield Button("Local move >", classes="move-local", compact=True, disabled=True)
            yield Button("Move clone marks", classes="move-marked-clones", compact=True, disabled=True)
        with Horizontal(classes="pane-controls"):
            yield Button("Local copy >", classes="copy-local", compact=True, disabled=True)
            yield Button("Queue clone deletes", classes="delete-marked-clones", compact=True, disabled=True)
        with Horizontal(classes="pane-controls"):
            yield Button("Local delete...", classes="delete-local", compact=True, disabled=True)
            yield Button("Delete marked", classes="delete-marked", compact=True, disabled=True)
        with Horizontal(classes="pane-controls"):
            yield Button("Mark", classes="mark-entry", compact=True, disabled=True)
            yield Button("Move marked", classes="move-marked", compact=True, disabled=True)
            yield Button("Copy marked", classes="copy-marked", compact=True, disabled=True)
        with Horizontal(classes="pane-controls"):
            yield Button("Clear marks", classes="clear-marks", compact=True, disabled=True)
            yield Button("Quarantine clones", classes="quarantine-clones", compact=True, disabled=True)
        with Horizontal(classes="pane-controls"):
            yield Button("Rename marked", classes="rename-marked", compact=True, disabled=True)
            yield Button("Rename clone marks", classes="rename-marked-clones", compact=True, disabled=True)
        with Horizontal(classes="pane-controls"):
            yield Button("Copy clone marks", classes="copy-marked-clones", compact=True, disabled=True)
            yield Button("Queue tree", classes="queue-clone-tree", compact=True, disabled=True)
            yield Button("Delete clone tree...", classes="delete-clone-tree", compact=True, disabled=True)
        yield Static("Loading...", classes="directory-status")
        yield OptionList(classes="directory-entries", markup=False)

    def on_mount(self) -> None:
        self.load_directory(self.initial)

    def load_directory(self, path: Path) -> None:
        self.query_one(".directory-status", Static).update(f"Loading {path}...")
        self._scan(path)

    @work(thread=True, exclusive=True, group="directory", exit_on_error=False)
    def _scan(self, path: Path) -> None:
        worker = get_current_worker()
        try:
            path = path.expanduser().resolve(strict=True)
            entries = []
            with os.scandir(path) as iterator:
                for entry in iterator:
                    if worker.is_cancelled:
                        return
                    is_link = entry.is_symlink()
                    entries.append((entry.name, entry.is_dir(follow_symlinks=False), is_link))
            entries.sort(key=lambda item: (not item[1], item[0].casefold(), item[0]))
        except OSError as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._show_error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_directory, path, entries)

    def _show_error(self, message: str) -> None:
        if self.current is not None:
            self.query_one(Input).value = str(self.current)
        self.query_one(".directory-status", Static).update(Text(f"Cannot open directory: {message}"))

    def _show_directory(self, path: Path, entries: list[tuple[str, bool, bool]]) -> None:
        if self.current != path and self.marked:
            count = len(self.marked)
            self.marked.clear()
            self.notify(f"Cleared {count:,} mark(s) after changing directories.")
        self.current, self.entries, self.page = path, entries, 0
        self.query_one(Input).value = str(path)
        self._show_page()

    def _show_page(self) -> None:
        options = self.query_one(OptionList)
        options.clear_options()
        self.selected_entry = None
        self.query_one(".rename-entry", Button).disabled = True
        self.query_one(".clone-rename-entry", Button).disabled = True
        self.query_one(".copy-to-other", Button).disabled = True
        self.query_one(".move-to-other", Button).disabled = True
        self.query_one(".quarantine-entry", Button).disabled = True
        self.query_one(".delete-entry", Button).disabled = True
        self.query_one(".move-local", Button).disabled = True
        self.query_one(".copy-local", Button).disabled = True
        self.query_one(".delete-local", Button).disabled = True
        self.query_one(".quarantine-clones", Button).disabled = True
        self.query_one(".queue-clone-tree", Button).disabled = True
        self.query_one(".delete-clone-tree", Button).disabled = True
        start = self.page * self.PAGE_SIZE
        visible = self.entries[start:start + self.PAGE_SIZE]
        options.add_options([
            Option(self._entry_label(name, directory, link), id=str(start + index))
            for index, (name, directory, link) in enumerate(visible)
        ])
        if visible:
            options.highlighted = 0
        total = len(self.entries)
        end = min(start + len(visible), total)
        self.query_one(".directory-status", Static).update(
            f"{start + 1 if total else 0:,}-{end:,} of {total:,} entries; {len(self.marked):,} marked."
        )
        self.query_one(".previous", Button).disabled = self.page == 0
        self.query_one(".next", Button).disabled = end >= total
        self._mark_controls()

    def _entry_label(self, name: str, directory: bool, link: bool) -> Text:
        kind = "[D]" if directory else "[L]" if link else "[F]"
        return Text(f"{'[✓]' if name in self.marked else '[ ]'} {kind} {name}")

    def _mark_controls(self) -> None:
        mark = self.query_one(".mark-entry", Button)
        mark.disabled = self.selected_entry is None
        mark.label = "Unmark" if self.selected_entry in self.marked else "Mark"
        self.query_one(".move-marked", Button).disabled = not self.marked
        self.query_one(".copy-marked", Button).disabled = not self.marked
        self.query_one(".delete-marked", Button).disabled = not self.marked
        self.query_one(".rename-marked", Button).disabled = not self.marked
        self.query_one(".rename-marked-clones", Button).disabled = not self.marked or self.set_name is None
        self.query_one(".move-marked-clones", Button).disabled = not self.marked or self.set_name is None
        self.query_one(".copy-marked-clones", Button).disabled = not self.marked or self.set_name is None
        self.query_one(".delete-marked-clones", Button).disabled = not self.marked or self.set_name is None
        self.query_one(".clear-marks", Button).disabled = not self.marked

    def _update_marks(self) -> None:
        options = self.query_one(OptionList)
        start = self.page * self.PAGE_SIZE
        visible = self.entries[start:start + self.PAGE_SIZE]
        for index, (name, directory, link) in enumerate(visible):
            options.replace_option_prompt_at_index(index, self._entry_label(name, directory, link))
        total = len(self.entries)
        end = min(start + len(visible), total)
        self.query_one(".directory-status", Static).update(
            f"{start + 1 if total else 0:,}-{end:,} of {total:,} entries; {len(self.marked):,} marked."
        )
        self._mark_controls()

    @on(Button.Pressed, ".mark-entry")
    def mark_entry(self) -> None:
        if self.current is None or self.selected_entry is None:
            return
        name = self.selected_entry
        if name in self.marked:
            del self.marked[name]
        else:
            try:
                self.marked[name] = rename_anchor(self.current, name)
            except CloneError as exc:
                self.query_one(".directory-status", Static).update(Text(str(exc)))
                return
        self._update_marks()

    @on(Button.Pressed, ".clear-marks")
    def clear_marks(self) -> None:
        self.marked.clear()
        self._update_marks()

    @on(Button.Pressed, ".move-marked")
    def move_marked(self) -> None:
        if self.marked:
            self.post_message(self.MoveMarkedToOther(self, tuple(self.marked.values())))

    @on(Button.Pressed, ".move-marked-clones")
    def move_marked_clones(self) -> None:
        if self.marked and self.set_name is not None:
            self.post_message(self.MoveMarkedClonesToOther(self, tuple(self.marked.values())))

    @on(Button.Pressed, ".copy-marked")
    def copy_marked(self) -> None:
        if self.marked:
            self.post_message(self.CopyMarkedToOther(self, tuple(self.marked.values())))

    @on(Button.Pressed, ".copy-marked-clones")
    def copy_marked_clones(self) -> None:
        if self.marked and self.set_name is not None:
            self.post_message(self.CopyMarkedClonesToOther(self, tuple(self.marked.values())))

    @on(Button.Pressed, ".delete-marked")
    def delete_marked(self) -> None:
        if not self.marked:
            return
        screen = BulkLocalDeleteScreen(self.registry_path, tuple(self.marked.values()))

        def deleted(success: bool | None) -> None:
            for name in screen.completed:
                self.marked.pop(name, None)
            if success:
                self.notify(f"Deleted {len(screen.completed):,} entries locally; no clone job was created.")
            if screen.started:
                self.load_directory(screen.entries[0][0].directory.root)

        self.app.push_screen(screen, deleted)

    @on(Button.Pressed, ".delete-marked-clones")
    def delete_marked_clones(self) -> None:
        if not self.marked or self.set_name is None:
            return
        screen = BulkCloneDeleteScreen(self.registry_path, self.set_name, tuple(self.marked.values()))

        def queued(success: bool | None) -> None:
            for name in screen.completed:
                self.marked.pop(name, None)
            if success:
                self.notify(f"Queued {len(screen.completed):,} deletion(s); review them under Deletions.")
            if screen.started:
                self.load_directory(screen.entries[0][0].directory.root)

        self.app.push_screen(screen, queued)

    @on(Button.Pressed, ".rename-marked")
    def rename_marked(self) -> None:
        if not self.marked:
            return
        screen = BulkLocalRenameScreen(self.registry_path, tuple(self.marked.values()))

        def renamed(success: bool | None) -> None:
            for name in screen.completed:
                self.marked.pop(name, None)
            if success:
                self.notify(f"Renamed {len(screen.completed):,} entries locally; no clone job was created.")
            if screen.started:
                self.load_directory(screen.sources[0].directory.root)

        self.app.push_screen(screen, renamed)

    @on(Button.Pressed, ".rename-marked-clones")
    def rename_marked_clones(self) -> None:
        if not self.marked or self.set_name is None:
            return
        screen = BulkCloneRenameScreen(self.registry_path, self.set_name, tuple(self.marked.values()))

        def renamed(success: bool | None) -> None:
            for name in screen.completed:
                self.marked.pop(name, None)
            if success:
                label = "directories" if screen.clone_directory_mode else "files"
                section = "Directory moves" if screen.clone_directory_mode else "Renames"
                self.notify(f"Renamed {len(screen.completed):,} {label}; review queued targets under {section}.")
            if screen.started:
                self.load_directory(screen.sources[0].directory.root)

        self.app.push_screen(screen, renamed)

    @on(Input.Submitted)
    def submitted(self, event: Input.Submitted) -> None:
        self.load_directory(Path(event.value))

    @on(Button.Pressed, ".open")
    def open_path(self) -> None:
        self.load_directory(Path(self.query_one(Input).value))

    @on(Button.Pressed, ".up")
    def up(self) -> None:
        if self.current is not None:
            self.load_directory(self.current.parent)

    @on(Button.Pressed, ".previous")
    def previous(self) -> None:
        if self.page:
            self.page -= 1
            self._show_page()

    @on(Button.Pressed, ".next")
    def next(self) -> None:
        if (self.page + 1) * self.PAGE_SIZE < len(self.entries):
            self.page += 1
            self._show_page()

    @on(Button.Pressed, ".new-directory")
    def new_directory(self) -> None:
        if self.current is None:
            self.query_one(".directory-status", Static).update("Open a directory first.")
            return
        try:
            anchor = directory_anchor(self.current)
        except CloneError as exc:
            self.query_one(".directory-status", Static).update(Text(str(exc)))
            return

        def created(path: Path | None) -> None:
            if path is not None:
                self.notify(f"Created {path}")
                self.load_directory(anchor.root)

        self.app.push_screen(CreateDirectoryScreen(anchor), created)

    @on(OptionList.OptionHighlighted)
    def highlight_entry(self, event: OptionList.OptionHighlighted) -> None:
        if event.option.id is None:
            return
        index = int(event.option.id)
        if index >= len(self.entries):
            return
        name, directory, link = self.entries[index]
        self.selected_entry = None if link else name
        self.query_one(".rename-entry", Button).disabled = link
        clone_rename_button = self.query_one(".clone-rename-entry", Button)
        clone_rename_button.label = "Clone dir move" if directory else "Clone rename"
        clone_rename_button.disabled = link or self.set_name is None
        self.query_one(".copy-to-other", Button).disabled = link or self.set_name is None
        self.query_one(".move-to-other", Button).disabled = link or directory or self.set_name is None
        self.query_one(".move-local", Button).disabled = link
        self.query_one(".copy-local", Button).disabled = link
        self.query_one(".delete-local", Button).disabled = link
        self._mark_controls()
        quarantine = self.query_one(".quarantine-entry", Button)
        quarantine.label = "Restore" if original_name(name) is not None else "Quarantine"
        quarantine.disabled = link or directory or self.set_name is None
        quarantine_clones = self.query_one(".quarantine-clones", Button)
        quarantine_clones.label = "Restore clones" if original_name(name) is not None else "Quarantine clones"
        quarantine_clones.disabled = link or self.set_name is None
        self.query_one(".delete-entry", Button).disabled = (
            link or directory or self.set_name is None
        )
        self.query_one(".queue-clone-tree", Button).disabled = link or not directory or self.set_name is None
        self.query_one(".delete-clone-tree", Button).disabled = (
            link or not directory or self.set_name is None or original_name(name) is None
        )

    @on(Button.Pressed, ".queue-clone-tree")
    def queue_clone_tree(self) -> None:
        if self.current is None or self.selected_entry is None or self.set_name is None:
            return
        try:
            anchor = rename_anchor(self.current, self.selected_entry)
        except CloneError as exc:
            self.query_one(".directory-status", Static).update(Text(str(exc)))
            return

        def queued(count: int | None) -> None:
            if count:
                self.notify(f"Queued {count:,} files; review targets under Jobs.")

        self.app.push_screen(CloneDirectoryQueueScreen(self.registry_path, self.set_name, anchor), queued)

    @on(Button.Pressed, ".delete-clone-tree")
    def delete_clone_tree(self) -> None:
        if self.current is None or self.selected_entry is None or self.set_name is None:
            return
        try:
            anchor = rename_anchor(self.current, self.selected_entry)
            screen = CloneDirectoryDeleteScreen(self.registry_path, self.set_name, anchor)
        except CloneError as exc:
            self.query_one(".directory-status", Static).update(Text(str(exc)))
            return

        def queued(deletion_id: str | None) -> None:
            if deletion_id:
                self.notify(f"Queued directory deletion {deletion_id[:8]}; review it under Deletions.")

        self.app.push_screen(screen, queued)

    @on(Button.Pressed, ".rename-entry")
    def rename_entry(self) -> None:
        if self.current is None or self.selected_entry is None:
            return
        try:
            anchor = rename_anchor(self.current, self.selected_entry)
        except CloneError as exc:
            self.query_one(".directory-status", Static).update(Text(str(exc)))
            return

        def renamed(path: Path | None) -> None:
            if path is not None:
                self.notify(f"Renamed to {path}")
                self.load_directory(anchor.directory.root)

        self.app.push_screen(RenameScreen(self.registry_path, anchor), renamed)

    @on(Button.Pressed, ".clone-rename-entry")
    def clone_rename_entry(self) -> None:
        if self.current is None or self.selected_entry is None or self.set_name is None:
            return
        try:
            anchor = rename_anchor(self.current, self.selected_entry)
        except CloneError as exc:
            self.query_one(".directory-status", Static).update(Text(str(exc)))
            return
        if stat.S_ISDIR(anchor.mode):
            def moved(path: Path | None) -> None:
                if path is not None:
                    self.notify(f"Moved selected directory to {path}; review targets under Directory moves.")
                    self.load_directory(anchor.directory.root)

            self.app.push_screen(CloneDirectoryMoveScreen(self.registry_path, self.set_name, anchor), moved)
            return

        def renamed(path: Path | None) -> None:
            if path is not None:
                self.notify(f"Renamed to {path}; review pending targets under Renames.")
                self.load_directory(anchor.directory.root)

        self.app.push_screen(CloneRenameScreen(self.registry_path, self.set_name, anchor), renamed)

    @on(Button.Pressed, ".quarantine-entry")
    def quarantine_entry(self) -> None:
        if self.current is None or self.selected_entry is None or self.set_name is None:
            return
        try:
            anchor = rename_anchor(self.current, self.selected_entry)
            screen = CloneQuarantineScreen(self.registry_path, self.set_name, anchor)
        except CloneError as exc:
            self.query_one(".directory-status", Static).update(Text(str(exc)))
            return

        def renamed(path: Path | None) -> None:
            if path is not None:
                self.notify(f"Renamed locally to {path}; other members were not changed.")
                self.load_directory(anchor.directory.root)

        self.app.push_screen(screen, renamed)

    @on(Button.Pressed, ".quarantine-clones")
    def quarantine_clones(self) -> None:
        if self.current is None or self.selected_entry is None or self.set_name is None:
            return
        try:
            anchor = rename_anchor(self.current, self.selected_entry)
            original = original_name(anchor.name)
            name = original if original is not None else quarantine_name(anchor)
            if stat.S_ISDIR(anchor.mode):
                directory_screen = CloneDirectoryMoveScreen(
                    self.registry_path, self.set_name, anchor, quarantine_name=name, restoring=original is not None
                )

                def directory_quarantined(path: Path | None) -> None:
                    if path is not None:
                        action = "Restored" if original is not None else "Quarantined"
                        self.notify(f"{action} locally; review pending targets under Directory moves.")
                    if path is not None or directory_screen.move_id is not None:
                        self.load_directory(anchor.directory.root)

                self.app.push_screen(directory_screen, directory_quarantined)
                return
            screen = CloneRenameScreen(
                self.registry_path, self.set_name, anchor, quarantine_destination=name, restoring=original is not None
            )
        except CloneError as exc:
            self.query_one(".directory-status", Static).update(Text(str(exc)))
            return

        def quarantined(path: Path | None) -> None:
            if path is not None:
                action = "Restored" if screen.restoring else "Quarantined"
                self.notify(f"{action} locally; review pending targets under Renames.")
            if path is not None or screen.rename_id is not None:
                self.load_directory(anchor.directory.root)

        self.app.push_screen(screen, quarantined)

    @on(Button.Pressed, ".delete-entry")
    def delete_entry(self) -> None:
        if self.current is None or self.selected_entry is None or self.set_name is None:
            return
        try:
            anchor = rename_anchor(self.current, self.selected_entry)
            screen = CloneDeleteScreen(self.registry_path, self.set_name, anchor)
        except CloneError as exc:
            self.query_one(".directory-status", Static).update(Text(str(exc)))
            return

        def deleted(confirmed: bool | None) -> None:
            if confirmed:
                self.notify("Deleted the selected copy; other members were not changed.")
            elif screen.queued_id is not None:
                self.notify(f"Queued deletion {screen.queued_id[:8]}; review it under Deletions.")
            if screen.started:
                self.load_directory(anchor.directory.root)

        self.app.push_screen(screen, deleted)

    @on(Button.Pressed, ".copy-to-other")
    def copy_to_other(self) -> None:
        if self.current is not None and self.selected_entry is not None and self.set_name is not None:
            try:
                source = rename_anchor(self.current, self.selected_entry)
            except CloneError as exc:
                self.query_one(".directory-status", Static).update(Text(str(exc)))
                return
            self.post_message(self.CopyToOther(self, source))

    @on(Button.Pressed, ".move-to-other")
    def move_to_other(self) -> None:
        if self.current is not None and self.selected_entry is not None and self.set_name is not None:
            try:
                source = rename_anchor(self.current, self.selected_entry)
            except CloneError as exc:
                self.query_one(".directory-status", Static).update(Text(str(exc)))
                return
            self.post_message(self.MoveToOther(self, source))

    @on(Button.Pressed, ".move-local")
    def move_local(self) -> None:
        if self.current is not None and self.selected_entry is not None:
            try:
                source = rename_anchor(self.current, self.selected_entry)
            except CloneError as exc:
                self.query_one(".directory-status", Static).update(Text(str(exc)))
                return
            self.post_message(self.MoveLocal(self, source))

    @on(Button.Pressed, ".copy-local")
    def copy_local(self) -> None:
        if self.current is not None and self.selected_entry is not None:
            try:
                source = rename_anchor(self.current, self.selected_entry)
            except CloneError as exc:
                self.query_one(".directory-status", Static).update(Text(str(exc)))
                return
            self.post_message(self.CopyLocal(self, source))

    @on(Button.Pressed, ".delete-local")
    def delete_local(self) -> None:
        if self.current is None or self.selected_entry is None:
            return
        try:
            anchor = rename_anchor(self.current, self.selected_entry)
            screen = LocalDeleteScreen(self.registry_path, anchor)
        except CloneError as exc:
            self.query_one(".directory-status", Static).update(Text(str(exc)))
            return

        def deleted(confirmed: bool | None) -> None:
            if confirmed:
                self.notify("Deleted the local entry; no clone job was created.")
            if screen.started:
                self.load_directory(anchor.directory.root)

        self.app.push_screen(screen, deleted)

    @on(OptionList.OptionSelected)
    def select_entry(self, event: OptionList.OptionSelected) -> None:
        if self.current is None or event.option.id is None:
            return
        name, directory, link = self.entries[int(event.option.id)]
        if directory and not link:
            self.load_directory(self.current / name)
        else:
            self.query_one(".directory-status", Static).update(
                Text(f"Selected: {self.current / name}")
            )


class BrowserScreen(Screen):
    BINDINGS = [("escape", "app.pop_screen", "Dashboard")]

    def __init__(self, left: Path, right: Path, registry_path: Path, set_name: str | None):
        super().__init__()
        self.left = left
        self.right = right
        self.registry_path = registry_path
        self.set_name = set_name

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("File browser. Clone propagation requires confirmation.",
                     id="browser-title")
        with Horizontal(id="browser-panes"):
            yield DirectoryPane("Left", self.left, self.registry_path, self.set_name)
            yield DirectoryPane("Right", self.right, self.registry_path, self.set_name)
        yield Footer()

    @on(DirectoryPane.CopyToOther)
    def copy_to_other(self, event: DirectoryPane.CopyToOther) -> None:
        if self.set_name is None:
            return
        panes = list(self.query(DirectoryPane))
        target = next((pane for pane in panes if pane is not event.pane), None)
        if target is None or target.current is None:
            event.pane.query_one(".directory-status", Static).update("Open the destination directory in the other pane.")
            return
        try:
            destination = directory_anchor(target.current)
        except CloneError as exc:
            event.pane.query_one(".directory-status", Static).update(Text(str(exc)))
            return

        def copied(success: bool) -> None:
            if success:
                self.notify("Copied into clone; review pending propagation under Jobs.")
                target.load_directory(destination.root)

        self.app.push_screen(CloneCopyScreen(self.registry_path, self.set_name, event.source, destination), copied)

    @on(DirectoryPane.MoveToOther)
    def move_to_other(self, event: DirectoryPane.MoveToOther) -> None:
        if self.set_name is None:
            return
        panes = list(self.query(DirectoryPane))
        target = next((pane for pane in panes if pane is not event.pane), None)
        if target is None or target.current is None:
            event.pane.query_one(".directory-status", Static).update("Open the destination directory in the other pane.")
            return
        try:
            destination = directory_anchor(target.current)
        except CloneError as exc:
            event.pane.query_one(".directory-status", Static).update(Text(str(exc)))
            return

        def moved(success: bool) -> None:
            if success:
                self.notify("Moved within clone; review pending targets under Renames.")
                event.pane.load_directory(event.source.directory.root)
                target.load_directory(destination.root)

        self.app.push_screen(CloneMoveScreen(self.registry_path, self.set_name, event.source, destination), moved)

    @on(DirectoryPane.MoveLocal)
    def move_local(self, event: DirectoryPane.MoveLocal) -> None:
        panes = list(self.query(DirectoryPane))
        target = next((pane for pane in panes if pane is not event.pane), None)
        if target is None or target.current is None:
            event.pane.query_one(".directory-status", Static).update("Open the destination directory in the other pane.")
            return
        try:
            destination = directory_anchor(target.current)
        except CloneError as exc:
            event.pane.query_one(".directory-status", Static).update(Text(str(exc)))
            return
        screen = LocalMoveScreen(self.registry_path, event.source, destination)

        def moved(success: bool | None) -> None:
            if success:
                self.notify("Moved locally; no clone job was created.")
            if screen.started:
                event.pane.load_directory(event.source.directory.root)
                target.load_directory(destination.root)

        self.app.push_screen(screen, moved)

    @on(DirectoryPane.MoveMarkedToOther)
    def move_marked(self, event: DirectoryPane.MoveMarkedToOther) -> None:
        self._transfer_marked(event.pane, event.sources, copying=False)

    @on(DirectoryPane.CopyMarkedToOther)
    def copy_marked(self, event: DirectoryPane.CopyMarkedToOther) -> None:
        self._transfer_marked(event.pane, event.sources, copying=True)

    @on(DirectoryPane.CopyMarkedClonesToOther)
    def copy_marked_clones(self, event: DirectoryPane.CopyMarkedClonesToOther) -> None:
        if self.set_name is None:
            return
        target = next((pane for pane in self.query(DirectoryPane) if pane is not event.pane), None)
        if target is None or target.current is None:
            event.pane.query_one(".directory-status", Static).update("Open the destination directory in the other pane.")
            return
        try:
            destination = directory_anchor(target.current)
        except CloneError as exc:
            event.pane.query_one(".directory-status", Static).update(Text(str(exc)))
            return
        screen = BulkCloneCopyScreen(self.registry_path, self.set_name, event.sources, destination)

        def copied(success: bool | None) -> None:
            for name in screen.completed:
                event.pane.marked.pop(name, None)
            if success:
                self.notify(f"Copied {len(screen.completed):,} files; review queued targets under Jobs.")
            if screen.started:
                event.pane.load_directory(event.sources[0].directory.root)
                target.load_directory(destination.root)

        self.app.push_screen(screen, copied)

    @on(DirectoryPane.MoveMarkedClonesToOther)
    def move_marked_clones(self, event: DirectoryPane.MoveMarkedClonesToOther) -> None:
        if self.set_name is None:
            return
        directory_flags = [stat.S_ISDIR(source.mode) for source in event.sources]
        if any(directory_flags) and not all(directory_flags):
            event.pane.query_one(".directory-status", Static).update(
                "Move clone marks requires either files or directories, not a mixture."
            )
            return
        target = next((pane for pane in self.query(DirectoryPane) if pane is not event.pane), None)
        if target is None or target.current is None:
            event.pane.query_one(".directory-status", Static).update("Open the destination directory in the other pane.")
            return
        try:
            destination = directory_anchor(target.current)
        except CloneError as exc:
            event.pane.query_one(".directory-status", Static).update(Text(str(exc)))
            return
        screen = (
            BulkCloneDirectoryMoveScreen(self.registry_path, self.set_name, event.sources, destination)
            if all(directory_flags) else
            BulkCloneMoveScreen(self.registry_path, self.set_name, event.sources, destination)
        )

        def moved(success: bool | None) -> None:
            for name in screen.completed:
                event.pane.marked.pop(name, None)
            if success:
                label = "directories" if all(directory_flags) else "files"
                destination_jobs = "Directory moves" if all(directory_flags) else "Renames"
                self.notify(
                    f"Moved {len(screen.completed):,} {label}; review queued targets under {destination_jobs}."
                )
            if screen.started:
                event.pane.load_directory(event.sources[0].directory.root)
                target.load_directory(destination.root)

        self.app.push_screen(screen, moved)

    def _transfer_marked(self, pane: DirectoryPane, sources: tuple[RenameAnchor, ...], *, copying: bool) -> None:
        panes = list(self.query(DirectoryPane))
        target = next((other for other in panes if other is not pane), None)
        if target is None or target.current is None:
            pane.query_one(".directory-status", Static).update("Open the destination directory in the other pane.")
            return
        try:
            destination = directory_anchor(target.current)
        except CloneError as exc:
            pane.query_one(".directory-status", Static).update(Text(str(exc)))
            return
        screen = (BulkLocalCopyScreen if copying else BulkLocalMoveScreen)(self.registry_path, sources, destination)

        def transferred(success: bool | None) -> None:
            for name in screen.completed:
                pane.marked.pop(name, None)
            if success:
                verb = "Copied" if copying else "Moved"
                self.notify(f"{verb} {len(screen.completed):,} entries locally; no clone job was created.")
            if screen.started:
                pane.load_directory(sources[0].directory.root)
                target.load_directory(destination.root)

        self.app.push_screen(screen, transferred)

    @on(DirectoryPane.CopyLocal)
    def copy_local(self, event: DirectoryPane.CopyLocal) -> None:
        panes = list(self.query(DirectoryPane))
        target = next((pane for pane in panes if pane is not event.pane), None)
        if target is None or target.current is None:
            event.pane.query_one(".directory-status", Static).update("Open the destination directory in the other pane.")
            return
        try:
            destination = directory_anchor(target.current)
        except CloneError as exc:
            event.pane.query_one(".directory-status", Static).update(Text(str(exc)))
            return
        screen = LocalCopyScreen(self.registry_path, event.source, destination)

        def copied(success: bool | None) -> None:
            if success:
                self.notify("Copied locally; no clone job was created.")
            if screen.started:
                target.load_directory(destination.root)

        self.app.push_screen(screen, copied)


class CreateSetScreen(ModalScreen[str | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, registry_path: Path):
        super().__init__()
        self.registry_path = registry_path

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Create clone set")
            yield Input(placeholder="Clone set name", id="set-name")
            yield Static("", classes="dialog-error")
            with Horizontal(classes="dialog-actions"):
                yield Button("Create", id="confirm-create")
                yield Button("Cancel", id="cancel-create")

    @on(Input.Submitted)
    @on(Button.Pressed, "#confirm-create")
    def create(self) -> None:
        name = self.query_one("#set-name", Input).value
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                registry.create(name)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one(".dialog-error", Static).update(Text(str(exc)))
            return
        self.dismiss(name.strip())

    @on(Button.Pressed, "#cancel-create")
    def action_cancel(self) -> None:
        self.dismiss(None)


class AddMemberScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, registry_path: Path, name: str):
        super().__init__()
        self.registry_path = registry_path
        self.set_name = name
        self.added = False
        self.root_selection: tuple[DirectoryAnchor, str] | None = None
        self.directory_selection: DirectoryAnchor | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(Text(f"Add member to {self.set_name}"))
            yield Static("Registered root:")
            with Horizontal(classes="member-path-row"):
                yield Input(placeholder="/mnt/e/archive", id="member-root")
                yield Button("Browse", id="browse-member-root", compact=True)
            yield Static("Directory inside root:")
            with Horizontal(classes="member-path-row"):
                yield Input(placeholder="/mnt/e/archive/photos", id="member-directory")
                yield Button("Browse", id="browse-member-directory", compact=True)
            yield Static("", classes="dialog-error")
            with Horizontal(classes="dialog-actions"):
                yield Button("Add", id="confirm-member")
                yield Button("Add + another", id="add-another-member")
                yield Button("Cancel", id="cancel-member")

    @on(Button.Pressed, "#browse-member-root")
    def browse_root(self) -> None:
        value = self.query_one("#member-root", Input).value
        initial = Path(value).expanduser() if value else Path.home()
        picker = DirectoryPicker(initial, registered_root=True)

        def selected(path: Path | None) -> None:
            if path is not None:
                try:
                    anchor = directory_anchor(path)
                    drive_id = marker(path)["id"]
                    if ((anchor.device, anchor.inode) != picker.current_identity
                            or drive_id != picker.selected_marker_id or directory_anchor(path) != anchor):
                        raise CloneError("The selected root changed; browse it again.")
                except (CloneError, InventoryError, OSError) as exc:
                    self.query_one(".dialog-error", Static).update(Text(f"Cannot use registered root: {exc}"))
                    return
                self.root_selection = (anchor, drive_id)
                self.query_one("#member-root", Input).value = str(path)
                if not self.query_one("#member-directory", Input).value:
                    self.query_one("#member-directory", Input).value = str(path)
                    self.directory_selection = anchor

        self.app.push_screen(picker, selected)

    @on(Button.Pressed, "#browse-member-directory")
    def browse_directory(self) -> None:
        value = self.query_one("#member-root", Input).value
        if not value:
            self.query_one(".dialog-error", Static).update("Choose a registered root first.")
            return
        try:
            root = Path(value).expanduser().resolve(strict=True)
            info = marker(root)
            self._check_root_selection(value, root, info["id"])
        except (CloneError, InventoryError, OSError, RuntimeError) as exc:
            self.query_one(".dialog-error", Static).update(Text(f"Cannot use registered root: {exc}"))
            return

        picker = DirectoryPicker(root, boundary=root)

        def selected(path: Path | None) -> None:
            if path is not None:
                try:
                    anchor = directory_anchor(path)
                    if (anchor.device, anchor.inode) != picker.current_identity:
                        raise CloneError("The selected directory changed; browse it again.")
                    self.directory_selection = anchor
                except CloneError as exc:
                    self.query_one(".dialog-error", Static).update(Text(str(exc)))
                    return
                self.query_one("#member-directory", Input).value = str(path)

        self.app.push_screen(picker, selected)

    @on(Input.Submitted, "#member-directory")
    @on(Button.Pressed, "#confirm-member")
    def add(self) -> None:
        self._add(another=False)

    @on(Button.Pressed, "#add-another-member")
    def add_another(self) -> None:
        self._add(another=True)

    def _check_root_selection(self, value: str, root: Path, drive_id: str) -> None:
        if self.root_selection is not None and Path(value).expanduser() == self.root_selection[0].root:
            anchor, expected_id = self.root_selection
            if root != anchor.root or directory_anchor(anchor.root) != anchor or drive_id != expected_id:
                raise CloneError("The selected root changed; browse it again.")

    def _add(self, *, another: bool) -> None:
        root = self.query_one("#member-root", Input).value
        directory = self.query_one("#member-directory", Input).value
        if not root or not directory:
            self.query_one(".dialog-error", Static).update("Both paths are required.")
            return
        try:
            resolved_root = Path(root).expanduser().resolve(strict=True)
            self._check_root_selection(root, resolved_root, marker(resolved_root)["id"])
            if self.directory_selection is not None and Path(directory).expanduser() == self.directory_selection.root:
                if (self.directory_selection.root.resolve(strict=True) != self.directory_selection.root
                        or directory_anchor(self.directory_selection.root) != self.directory_selection):
                    raise CloneError("The selected directory changed; browse it again.")
            registry = CloneRegistry(self.registry_path)
            try:
                registry.add_member(self.set_name, Path(root), Path(directory))
            finally:
                registry.close()
        except (CloneError, InventoryError, sqlite3.Error, OSError, RuntimeError) as exc:
            self.query_one(".dialog-error", Static).update(Text(str(exc)))
            return
        self.added = True
        if another:
            self.query_one("#member-root", Input).value = ""
            self.query_one("#member-directory", Input).value = ""
            self.root_selection = None
            self.directory_selection = None
            self.query_one(".dialog-error", Static).update("Member added. Choose another or cancel to finish.")
        else:
            self.dismiss(True)

    @on(Button.Pressed, "#cancel-member")
    def action_cancel(self) -> None:
        self.dismiss(self.added)


@dataclass(frozen=True)
class ComparisonResult:
    name: str
    set_id: str
    members: tuple[tuple[str, str], ...]
    count: int


@dataclass(frozen=True)
class Difference:
    path: str
    present: int
    versions: int


@dataclass(frozen=True)
class DifferenceMember:
    drive_id: str
    member_path: str
    name: str
    kind: str | None
    size: int | None
    digest: str | None


@dataclass(frozen=True)
class MissingSuggestion:
    path: str
    source: DifferenceMember
    present: int


class ConfirmQueueScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, path: str, member: DifferenceMember):
        super().__init__()
        self.path = path
        self.member = member

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(Text(
                f"Queue {self.path}\n"
                f"Source: {self.member.name} [{self.member.drive_id[:8]}]:{self.member.member_path}\n\n"
                "This records a job; it does not copy files. Applying the job requires confirmation, "
                "and different destination files will not be overwritten."
            ))
            with Horizontal(classes="dialog-actions"):
                yield Button("Queue", id="confirm-queue")
                yield Button("Cancel", id="cancel-queue")

    @on(Button.Pressed, "#confirm-queue")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#cancel-queue")
    def action_cancel(self) -> None:
        self.dismiss(False)


class ConfirmBulkQueueScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmBulkQueueScreen { align: center middle; }
    ConfirmBulkQueueScreen #bulk-queue-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    ConfirmBulkQueueScreen #bulk-queue-preview { height: 1fr; }
    ConfirmBulkQueueScreen #bulk-queue-actions { height: auto; }
    ConfirmBulkQueueScreen #bulk-queue-actions Button { margin-right: 1; }
    """

    def __init__(self, marked: tuple[tuple[str, DifferenceMember], ...],
                 members: tuple[tuple[str, str], ...]):
        super().__init__()
        self.marked = marked
        self.members = members

    def compose(self) -> ComposeResult:
        with Vertical(id="bulk-queue-dialog"):
            yield Static(Text(f"Review {len(self.marked):,} marked file(s)"))
            with VerticalScroll(id="bulk-queue-preview"):
                yield Static(
                    "These jobs target the other clone members. Queueing does not copy files; "
                    "applying requires separate confirmation. Queueing stops on the first error; "
                    "earlier jobs remain queued."
                )
                details = Text("\nClone members (each source queues to the others):\n")
                for drive_id, member_path in self.members:
                    details.append(f"  [{drive_id[:8]}]:{member_path}\n")
                for path, source in self.marked:
                    assert source.size is not None and source.digest is not None
                    details.append(f"\n{path}\n  Source: {source.name} [{source.drive_id[:8]}]:"
                                   f"{source.member_path}\n  {source.size:,} bytes; SHA-256 {source.digest}\n")
                yield Static(details, id="bulk-queue-details")
            with Horizontal(id="bulk-queue-actions"):
                yield Button("Queue marked", id="confirm-bulk-queue", variant="warning")
                yield Button("Cancel", id="cancel-bulk-queue")

    @on(Button.Pressed, "#confirm-bulk-queue")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#cancel-bulk-queue")
    def action_cancel(self) -> None:
        self.dismiss(False)


class ConfirmMissingSuggestionsScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmMissingSuggestionsScreen { align: center middle; }
    ConfirmMissingSuggestionsScreen #missing-suggestions-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    ConfirmMissingSuggestionsScreen #missing-suggestions-preview { height: 1fr; }
    ConfirmMissingSuggestionsScreen #missing-suggestions-actions { height: auto; }
    ConfirmMissingSuggestionsScreen #missing-suggestions-actions Button { margin-right: 1; }
    """

    def __init__(self, suggestions: tuple[MissingSuggestion, ...], members: int):
        super().__init__()
        self.suggestions, self.members = suggestions, members

    def compose(self) -> ComposeResult:
        with Vertical(id="missing-suggestions-dialog"):
            yield Static(Text(f"Review {len(self.suggestions):,} missing-copy suggestion(s) on this page"))
            with VerticalScroll(id="missing-suggestions-preview"):
                yield Static(
                    "These files had one scanned version and were absent from at least one member. "
                    "A missing copy might have been intentionally deleted; this suggests restoring it, not deleting. "
                    "Results can be stale. Marking changes no files and creates no jobs; "
                    "queueing and applying require separate confirmation. Existing marks and paths with pending "
                    "propagation jobs at the time of this check are excluded.",
                    id="missing-suggestions-warning",
                )
                details = Text()
                for item in self.suggestions:
                    source = item.source
                    assert source.size is not None and source.digest is not None
                    details.append(f"\n{item.path} ({item.present}/{self.members} present)\n"
                                   f"  Source: {source.name} [{source.drive_id[:8]}]:{source.member_path}\n"
                                   f"  {source.size:,} bytes; SHA-256 {source.digest}\n")
                yield Static(details, id="missing-suggestions-details")
            with Horizontal(id="missing-suggestions-actions"):
                yield Button("Mark suggestions", id="confirm-missing-suggestions", variant="warning")
                yield Button("Cancel", id="cancel-missing-suggestions")

    @on(Button.Pressed, "#confirm-missing-suggestions")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#cancel-missing-suggestions")
    def action_cancel(self) -> None:
        self.dismiss(False)


class DifferenceScreen(Screen):
    PAGE_SIZE = 100
    BINDINGS = [("escape", "back", "Dashboard")]

    def __init__(self, registry_path: Path, result: ComparisonResult):
        super().__init__()
        self.registry_path = registry_path
        self.result = result
        self.page = 0
        self.entries: list[Difference] = []
        self.sources: list[DifferenceMember] = []
        self.current_path: str | None = None
        self.marked: dict[str, DifferenceMember] = {}
        self.details_loading = True
        self.queueing = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(Text(f"{self.result.name}: {self.result.count:,} differing path(s)"), id="difference-title")
        with Horizontal(id="difference-columns"):
            with Vertical(id="difference-paths-column"):
                yield Static("Differing paths")
                yield OptionList(id="difference-paths", markup=False)
                with Horizontal(classes="difference-controls"):
                    yield Button("Previous", id="difference-previous", compact=True)
                    yield Button("Next", id="difference-next", compact=True)
                with Horizontal(classes="difference-controls"):
                    yield Button("Suggest missing", id="difference-suggest-missing", compact=True, disabled=True)
            with Vertical(id="difference-members-column"):
                yield Static("Select a file version to queue")
                yield OptionList(id="difference-members", markup=False)
                yield Static("", id="difference-status")
                with Horizontal(classes="difference-controls"):
                    yield Button("Queue file", id="difference-queue", compact=True, disabled=True)
                    yield Button("Back", id="difference-back", compact=True)
                yield Static("0 marked", id="difference-mark-count")
                with Horizontal(classes="difference-controls"):
                    yield Button("Mark", id="difference-mark", compact=True, disabled=True)
                    yield Button("Queue marked", id="difference-queue-marked", compact=True, disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        self.load_page(0)

    def _comparison(self, registry: CloneRegistry) -> Comparison:
        item = registry.get_set(self.result.name)
        members = tuple((row["drive_id"], row["relative_path"]) for row in registry.members(self.result.name))
        if item["id"] != self.result.set_id or members != self.result.members:
            raise CloneError("Clone membership changed since comparison; compare again.")
        return Comparison(registry, item["id"], len(members))

    def load_page(self, page: int) -> None:
        self.page = page
        self.details_loading = True
        self.entries = []
        self.sources = []
        self.current_path = None
        self.query_one("#difference-paths", OptionList).clear_options()
        self.query_one("#difference-members", OptionList).clear_options()
        self.query_one("#difference-queue", Button).disabled = True
        self.query_one("#difference-mark", Button).disabled = True
        self.query_one("#difference-queue-marked", Button).disabled = True
        self.query_one("#difference-suggest-missing", Button).disabled = True
        self.query_one("#difference-previous", Button).disabled = True
        self.query_one("#difference-next", Button).disabled = True
        self.query_one("#difference-status", Static).update("Loading differences...")
        self._read_page(page)

    @work(thread=True, exclusive=True, group="difference-page", exit_on_error=False)
    def _read_page(self, page: int) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                rows = self._comparison(registry).differences_page(self.PAGE_SIZE, page * self.PAGE_SIZE)
                entries = [Difference(row["path"], row["present"], row["versions"]) for row in rows]
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_page, page, entries)

    def _show_page(self, page: int, entries: list[Difference]) -> None:
        if page != self.page:
            return
        self.entries = entries
        options = self.query_one("#difference-paths", OptionList)
        options.add_options([
            Option(self._path_label(item))
            for item in entries
        ])
        self.query_one("#difference-previous", Button).disabled = page == 0
        self.query_one("#difference-next", Button).disabled = (page + 1) * self.PAGE_SIZE >= self.result.count
        self.query_one("#difference-status", Static).update(
            "Select a path. Results may become stale; the source is checked again before queueing."
            if entries else "No differences remain in this page; compare again."
        )
        if entries:
            options.highlighted = 0
            self.load_details(entries[0].path)
        else:
            self.details_loading = False
            self._mark_controls()

    @on(Button.Pressed, "#difference-previous")
    def previous(self) -> None:
        if not self.queueing and self.page:
            self.load_page(self.page - 1)

    @on(Button.Pressed, "#difference-next")
    def next(self) -> None:
        if not self.queueing and (self.page + 1) * self.PAGE_SIZE < self.result.count:
            self.load_page(self.page + 1)

    @on(OptionList.OptionHighlighted, "#difference-paths")
    def select_path(self, event: OptionList.OptionHighlighted) -> None:
        if not self.queueing and event.option_index < len(self.entries):
            self.load_details(self.entries[event.option_index].path)

    def load_details(self, path: str) -> None:
        self.details_loading = True
        self.current_path = path
        self.sources = []
        self.query_one("#difference-members", OptionList).clear_options()
        self.query_one("#difference-queue", Button).disabled = True
        self.query_one("#difference-mark", Button).disabled = True
        self.query_one("#difference-queue-marked", Button).disabled = True
        self._read_details(path)

    @work(thread=True, exclusive=True, group="difference-details", exit_on_error=False)
    def _read_details(self, path: str) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                rows = self._comparison(registry).details(path)
                sources = [
                    DifferenceMember(row["drive_id"], row["relative_path"], row["drive_name"],
                                     row["kind"], row["size"], row["digest"])
                    for row in rows
                ]
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_details, path, sources)

    def _show_details(self, path: str, sources: list[DifferenceMember]) -> None:
        if path != self.current_path or self.queueing:
            return
        self.details_loading = False
        self.sources = sources
        options = self.query_one("#difference-members", OptionList)
        options.clear_options()
        for source in sources:
            if source.kind == "file":
                description = f"{source.size:,} bytes; SHA-256 {source.digest}"
            else:
                description = "directory" if source.kind == "dir" else "missing"
            options.add_option(Option(
                Text(f"{source.name} [{source.drive_id[:8]}]: {description}"),
                disabled=source.kind != "file",
            ))
        marked = self.marked.get(path)
        options.highlighted = next((index for index, source in enumerate(sources) if source == marked), None)
        if options.highlighted is None:
            options.highlighted = next((index for index, source in enumerate(sources)
                                        if source.kind == "file"), None)
        self._mark_controls()

    @on(OptionList.OptionHighlighted, "#difference-members")
    def select_source(self, _event: OptionList.OptionHighlighted) -> None:
        self._mark_controls()

    def _selected_source(self) -> DifferenceMember | None:
        index = self.query_one("#difference-members", OptionList).highlighted
        if index is None or index >= len(self.sources):
            return None
        source = self.sources[index]
        return source if source.kind == "file" and source.digest is not None and source.size is not None else None

    def _path_label(self, item: Difference) -> Text:
        marked = "[✓] " if item.path in self.marked else "[ ] "
        return Text(f"{marked}{item.path}  ({item.present}/{len(self.result.members)}; {item.versions} versions)")

    def _mark_controls(self) -> None:
        source = self._selected_source()
        self.query_one("#difference-queue", Button).disabled = self.queueing or source is None
        button = self.query_one("#difference-mark", Button)
        button.disabled = self.queueing or source is None or self.current_path is None
        marked = self.marked.get(self.current_path) if self.current_path is not None else None
        button.label = "Unmark" if marked is not None and marked == source else "Update" if marked else "Mark"
        self.query_one("#difference-queue-marked", Button).disabled = (
            self.queueing or self.details_loading or not self.marked
        )
        self.query_one("#difference-suggest-missing", Button).disabled = (
            self.queueing or self.details_loading or not self.entries
        )
        self.query_one("#difference-mark-count", Static).update(f"{len(self.marked):,} marked")

    def _update_marked_paths(self) -> None:
        options = self.query_one("#difference-paths", OptionList)
        for index, item in enumerate(self.entries):
            options.replace_option_prompt_at_index(index, self._path_label(item))
        self._mark_controls()

    @on(Button.Pressed, "#difference-mark")
    def mark_file(self) -> None:
        source, path = self._selected_source(), self.current_path
        if self.queueing or source is None or path is None:
            return
        if self.marked.get(path) == source:
            del self.marked[path]
        else:
            self.marked[path] = source
        self._update_marked_paths()

    @on(Button.Pressed, "#difference-suggest-missing")
    def suggest_missing(self) -> None:
        if self.queueing or self.details_loading or not self.entries:
            return
        paths = tuple(item.path for item in self.entries if item.path not in self.marked)
        if not paths:
            self._queue_status("All paths on this page are already marked.")
            return
        self._start_queueing()
        self._queue_status("Checking this page for missing copies...")
        self._suggest_missing(paths)

    @work(thread=True, exclusive=True, group="queue-difference", exit_on_error=False)
    def _suggest_missing(self, paths: tuple[str, ...]) -> None:
        worker = get_current_worker()
        suggestions: list[MissingSuggestion] = []
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                clone_queue._schema(registry)
                with registry.conn:
                    registry.conn.execute("BEGIN")
                    comparison = self._comparison(registry)
                    pending: set[str] = set()
                    if registry.conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clone_jobs'"
                    ).fetchone():
                        placeholders = ",".join("?" for _ in paths)
                        pending = {row["path"] for row in registry.conn.execute(
                            f"""SELECT DISTINCT j.path FROM clone_jobs j WHERE j.set_id=?
                                AND j.path IN ({placeholders}) AND NOT EXISTS
                                (SELECT 1 FROM clone_job_cancellations c WHERE c.job_id=j.id) AND EXISTS
                                (SELECT 1 FROM clone_job_targets t WHERE t.job_id=j.id AND t.status='pending')""",
                            (comparison.set_id, *paths),
                        )}
                    for path in paths:
                        if worker.is_cancelled:
                            return
                        if path in pending:
                            continue
                        rows = comparison.details(path).fetchall()
                        files = [row for row in rows if row["kind"] == "file"]
                        if (len(rows) != len(self.result.members) or not files or len(files) == len(rows)
                                or any(row["kind"] not in (None, "file") for row in rows)):
                            continue
                        if len({(row["size"], row["digest"]) for row in files}) != 1:
                            continue
                        source = files[0]
                        suggestions.append(MissingSuggestion(
                            path, DifferenceMember(source["drive_id"], source["relative_path"], source["drive_name"],
                                                   source["kind"], source["size"], source["digest"]), len(files)
                        ))
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._queue_finished, f"Could not find missing copies: {exc}")
            return
        if not worker.is_cancelled:
            if suggestions:
                self.app.call_from_thread(self._confirm_missing, tuple(suggestions))
            else:
                self.app.call_from_thread(
                    self._queue_finished,
                    "No unmarked missing-copy suggestions on this page; paths may be pending or conflicting.",
                )

    def _confirm_missing(self, suggestions: tuple[MissingSuggestion, ...]) -> None:
        def confirmed(accept: bool) -> None:
            if accept:
                for item in suggestions:
                    self.marked.setdefault(item.path, item.source)
                self._queue_finished(f"Marked {len(suggestions)} suggestion(s). No jobs or files changed.")
            else:
                self._queue_finished("No suggestions marked.")

        self.app.push_screen(ConfirmMissingSuggestionsScreen(suggestions, len(self.result.members)), confirmed)

    @on(Button.Pressed, "#difference-queue-marked")
    def queue_marked(self) -> None:
        if self.queueing or not self.marked:
            return
        marked = tuple(self.marked.items())

        def confirmed(accept: bool) -> None:
            if accept:
                self._start_queueing()
                self._queue_marked(marked)

        self.app.push_screen(ConfirmBulkQueueScreen(marked, self.result.members), confirmed)

    def _start_queueing(self) -> None:
        self.queueing = True
        for selector in ("#difference-paths", "#difference-members", "#difference-previous",
                         "#difference-next", "#difference-queue", "#difference-mark",
                         "#difference-queue-marked", "#difference-suggest-missing", "#difference-back"):
            self.query_one(selector).disabled = True
        self.query_one("#difference-status", Static).update("Hashing source before queueing...")

    @work(thread=True, exclusive=True, group="queue-difference", exit_on_error=False)
    def _queue_marked(self, marked: tuple[tuple[str, DifferenceMember], ...]) -> None:
        worker = get_current_worker()
        completed: list[tuple[str, DifferenceMember]] = []
        current_path = ""
        last_report = time.monotonic()

        def report() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise ScanCancelled()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(
                    self._queue_status, f"Still hashing {len(completed) + 1}/{len(marked)}: {current_path}"
                )
                last_report = now

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    for current_path, source in marked:
                        report()
                        self.app.call_from_thread(
                            self._queue_status, f"Hashing {len(completed) + 1}/{len(marked)}: {current_path}"
                        )
                        self._comparison(registry)
                        number = self.result.members.index((source.drive_id, source.member_path)) + 1
                        clone_queue.add_file(
                            registry, self.result.name, number, current_path, progress=report,
                            expected_member=(source.drive_id, source.member_path), expected_digest=source.digest,
                            expected_members=self.result.members,
                        )
                        completed.append((current_path, source))
            finally:
                registry.close()
            message = f"Queued {len(completed)}/{len(marked)} jobs. No files copied; apply separately."
        except ScanCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            message = (f"Queued {len(completed)}/{len(marked)} jobs; stopped at {current_path}: {exc}. "
                       "Earlier jobs remain queued; remaining marks are kept. No files copied.")
        if not worker.is_cancelled:
            self.app.call_from_thread(self._bulk_queue_finished, tuple(completed), message)

    def _bulk_queue_finished(self, completed: tuple[tuple[str, DifferenceMember], ...], message: str) -> None:
        for path, source in completed:
            if self.marked.get(path) == source:
                del self.marked[path]
        self._queue_finished(message)

    @on(Button.Pressed, "#difference-queue")
    def queue_file(self) -> None:
        index = self.query_one("#difference-members", OptionList).highlighted
        if self.queueing or self.current_path is None or index is None or index >= len(self.sources):
            return
        source = self.sources[index]
        if source.kind != "file" or source.digest is None:
            return
        path = self.current_path

        def confirmed(accept: bool) -> None:
            if accept:
                self._start_queueing()
                self._queue_file(path, source)

        self.app.push_screen(ConfirmQueueScreen(path, source), confirmed)

    @work(thread=True, exclusive=True, group="queue-difference", exit_on_error=False)
    def _queue_file(self, path: str, source: DifferenceMember) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def report() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise ScanCancelled()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._queue_status, "Still hashing source before queueing...")
                last_report = now

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    self._comparison(registry)
                    number = self.result.members.index((source.drive_id, source.member_path)) + 1
                    job_id = clone_queue.add_file(
                        registry, self.result.name, number, path, progress=report,
                        expected_member=(source.drive_id, source.member_path), expected_digest=source.digest,
                        expected_members=self.result.members,
                    )
            finally:
                registry.close()
            message = f"Queued {job_id}. No files copied; apply the job separately after confirmation."
            queued = (path, source)
        except ScanCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            message = f"Could not queue file: {exc}"
            queued = None
        if not worker.is_cancelled:
            self.app.call_from_thread(self._queue_finished, message, queued)

    def _queue_status(self, message: str) -> None:
        self.query_one("#difference-status", Static).update(Text(message))

    def _queue_finished(self, message: str, queued: tuple[str, DifferenceMember] | None = None) -> None:
        if queued is not None and self.marked.get(queued[0]) == queued[1]:
            del self.marked[queued[0]]
        self.queueing = False
        self.query_one("#difference-paths", OptionList).disabled = False
        self.query_one("#difference-members", OptionList).disabled = False
        self.query_one("#difference-back", Button).disabled = False
        self.query_one("#difference-previous", Button).disabled = self.page == 0
        self.query_one("#difference-next", Button).disabled = (self.page + 1) * self.PAGE_SIZE >= self.result.count
        self._update_marked_paths()
        self._queue_status(message)

    def _error(self, message: str) -> None:
        self.query_one("#difference-queue", Button).disabled = True
        self.query_one("#difference-mark", Button).disabled = True
        self.query_one("#difference-queue-marked", Button).disabled = True
        self.query_one("#difference-suggest-missing", Button).disabled = True
        self._queue_status(f"Cannot load comparison results: {message}")

    @on(Button.Pressed, "#difference-back")
    def action_back(self) -> None:
        if not self.queueing:
            self.dismiss(None)


class ScanCancelled(Exception):
    pass


class DsyncApp(App):
    TITLE = "dsync"
    BINDINGS = [("q", "quit", "Quit"), ("r", "refresh_dashboard", "Refresh")]
    CSS = """
    #dashboard { height: 1fr; }
    #sets-column { width: 35%; border: solid $primary; padding: 0 1; }
    #details-column { width: 65%; border: solid $primary; padding: 0 1; }
    #sets { height: 1fr; }
    #details { height: 1fr; overflow-y: auto; }
    #scan-status { height: auto; max-height: 8; overflow-y: auto; }
    #actions, #operation-actions, #recovery-actions, #directory-recovery-actions { height: auto; }
    #actions Button, #operation-actions Button, #recovery-actions Button,
    #directory-recovery-actions Button { min-width: 1; margin-right: 1; }
    #browser-title, .pane-title { height: 1; text-style: bold; }
    #browser-panes { height: 1fr; }
    .directory-pane { width: 1fr; border: solid $primary; padding: 0 1; }
    .directory-path { height: 3; }
    .pane-controls { height: auto; }
    .pane-controls Button { min-width: 1; margin-right: 1; }
    .directory-status { height: 2; }
    .directory-entries { height: 1fr; }
    #difference-title { height: 1; text-style: bold; }
    #difference-columns { height: 1fr; }
    #difference-paths-column, #difference-members-column {
        width: 1fr; border: solid $primary; padding: 0 1;
    }
    #difference-paths, #difference-members { height: 1fr; }
    #difference-status { height: auto; max-height: 6; overflow-y: auto; }
    .difference-controls { height: auto; }
    .difference-controls Button { min-width: 1; margin-right: 1; }
    CreateSetScreen, AddMemberScreen, ConfirmQueueScreen { align: center middle; }
    .dialog { width: 80; max-width: 90%; height: auto; background: $surface;
              border: solid $primary; padding: 1 2; }
    .dialog-error { height: auto; min-height: 1; color: $error; }
    .dialog-actions { height: auto; }
    .dialog-actions Button { margin-right: 1; }
    .member-path-row { height: auto; }
    .member-path-row Input { width: 1fr; }
    .member-path-row Button { min-width: 1; }
    """

    def __init__(self, registry_path: Path):
        super().__init__()
        self.registry_path = registry_path
        self.set_names: list[str] = []
        self.selected_name: str | None = None
        self.browse_root = Path.home()
        self.comparing = False

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="dashboard"):
            with Vertical(id="sets-column"):
                yield Static("Clone sets", classes="pane-title")
                yield OptionList(id="sets", markup=False)
            with Vertical(id="details-column"):
                yield Static("Members and queued work", classes="pane-title")
                yield Static("", id="details")
                yield Static("", id="scan-status")
                with Horizontal(id="actions"):
                    yield Button("New set", id="new-set", compact=True)
                    yield Button("Add member", id="add-member", compact=True)
                    yield Button("Remove member", id="remove-member", compact=True)
                    yield Button("Groups", id="groups", compact=True)
                with Horizontal(id="operation-actions"):
                    yield Button("Compare", id="compare", compact=True)
                    yield Button("Browse", id="browse", compact=True)
                    yield Button("Jobs", id="jobs", compact=True)
                    yield Button("Local moves", id="local-move-jobs", compact=True)
                with Horizontal(id="recovery-actions"):
                    yield Button("Renames", id="rename-jobs", compact=True)
                    yield Button("Copies", id="copy-jobs", compact=True)
                    yield Button("Deletions", id="deletion-jobs", compact=True)
                with Horizontal(id="directory-recovery-actions"):
                    yield Button("Directory moves", id="directory-move-jobs", compact=True)
        yield Footer()

    def on_mount(self) -> None:
        self.action_refresh_dashboard()

    def action_refresh_dashboard(self) -> None:
        if self.comparing:
            return
        self.query_one("#local-move-jobs", Button).disabled = False
        try:
            registry = CloneRegistry(self.registry_path)
        except (sqlite3.Error, OSError) as exc:
            self.query_one("#details", Static).update(Text(f"Cannot open clone registry: {exc}"))
            self.query_one("#compare", Button).disabled = True
            self.query_one("#add-member", Button).disabled = True
            self.query_one("#remove-member", Button).disabled = True
            self.query_one("#jobs", Button).disabled = True
            self.query_one("#rename-jobs", Button).disabled = True
            self.query_one("#directory-move-jobs", Button).disabled = True
            self.query_one("#copy-jobs", Button).disabled = True
            self.query_one("#deletion-jobs", Button).disabled = True
            return
        try:
            self.set_names = [row["name"] for row in registry.sets()]
            options = self.query_one("#sets", OptionList)
            options.clear_options()
            options.add_options([Option(Text(name)) for name in self.set_names])
            if self.set_names:
                index = self.set_names.index(self.selected_name) if self.selected_name in self.set_names else 0
                options.highlighted = index
                self._show_set(registry, self.set_names[index])
            else:
                self.selected_name = None
                self.query_one("#details", Static).update(
                    "No clone sets yet. Create one with `dsync clones create NAME`."
                )
                self.query_one("#compare", Button).disabled = True
                self.query_one("#add-member", Button).disabled = True
                self.query_one("#remove-member", Button).disabled = True
                self.query_one("#jobs", Button).disabled = True
                self.query_one("#rename-jobs", Button).disabled = True
                self.query_one("#directory-move-jobs", Button).disabled = True
                self.query_one("#copy-jobs", Button).disabled = True
                self.query_one("#deletion-jobs", Button).disabled = True
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#details", Static).update(Text(f"Cannot load clone sets: {exc}"))
            self.query_one("#compare", Button).disabled = True
            self.query_one("#add-member", Button).disabled = True
            self.query_one("#remove-member", Button).disabled = True
            self.query_one("#jobs", Button).disabled = True
            self.query_one("#rename-jobs", Button).disabled = True
            self.query_one("#directory-move-jobs", Button).disabled = True
            self.query_one("#copy-jobs", Button).disabled = True
            self.query_one("#deletion-jobs", Button).disabled = True
        finally:
            registry.close()

    def _show_set(self, registry: CloneRegistry, name: str) -> None:
        self.selected_name = name
        members = registry.members(name)
        details = Text(f"{name}\n\n")
        self.browse_root = Path.home()
        found_root = False
        for number, member in enumerate(members, 1):
            try:
                root = _member_path(member)
                state = str(root)
                if not found_root:
                    self.browse_root = root
                    found_root = True
            except CloneError as exc:
                state = f"Unavailable: {exc}"
            details.append(f"{number}. {member['drive_name']} [{member['drive_id'][:8]}]\n   {state}\n")
        if not members:
            details.append("No members configured.\n")
        pending = [job for job in clone_queue.jobs(registry) if job["name"] == name and job["pending"]]
        renames = [job for job in clone_rename.renames(registry)
                   if job["name"] == name and (job["status"] == "local_pending" or job["pending"] or not job["targets"])]
        directory_moves = [job for job in clone_directory.directory_renames(registry) if job["name"] == name]
        pending_copies = registry.conn.execute(
            "SELECT COUNT(*) FROM clone_copies WHERE set_id=? AND status='pending'", (registry.get_set(name)["id"],)
        ).fetchone()[0]
        details.append(f"\n{len(pending):,} propagation job(s) pending.\n{len(renames):,} rename job(s) pending."
                       f"\n{len(directory_moves):,} directory move(s) recorded."
                       f"\n{pending_copies:,} copy job(s) pending.")
        self.query_one("#details", Static).update(details)
        self.query_one("#add-member", Button).disabled = self.comparing
        self.query_one("#remove-member", Button).disabled = self.comparing or not members
        self.query_one("#compare", Button).disabled = self.comparing or len(members) < 2
        self.query_one("#jobs", Button).disabled = self.comparing
        self.query_one("#rename-jobs", Button).disabled = self.comparing
        self.query_one("#directory-move-jobs", Button).disabled = self.comparing
        self.query_one("#copy-jobs", Button).disabled = self.comparing
        self.query_one("#deletion-jobs", Button).disabled = self.comparing
        self.query_one("#local-move-jobs", Button).disabled = self.comparing

    @on(OptionList.OptionHighlighted, "#sets")
    def selected_set(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_index >= len(self.set_names):
            return
        try:
            registry = CloneRegistry(self.registry_path)
        except (sqlite3.Error, OSError) as exc:
            self.query_one("#details", Static).update(Text(f"Cannot open clone registry: {exc}"))
            self.query_one("#compare", Button).disabled = True
            self.query_one("#add-member", Button).disabled = True
            self.query_one("#remove-member", Button).disabled = True
            self.query_one("#jobs", Button).disabled = True
            self.query_one("#rename-jobs", Button).disabled = True
            self.query_one("#directory-move-jobs", Button).disabled = True
            self.query_one("#copy-jobs", Button).disabled = True
            self.query_one("#deletion-jobs", Button).disabled = True
            return
        try:
            self._show_set(registry, self.set_names[event.option_index])
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#details", Static).update(Text(f"Cannot load clone set: {exc}"))
            self.query_one("#compare", Button).disabled = True
            self.query_one("#add-member", Button).disabled = True
            self.query_one("#remove-member", Button).disabled = True
            self.query_one("#jobs", Button).disabled = True
            self.query_one("#rename-jobs", Button).disabled = True
            self.query_one("#directory-move-jobs", Button).disabled = True
            self.query_one("#copy-jobs", Button).disabled = True
            self.query_one("#deletion-jobs", Button).disabled = True
        finally:
            registry.close()

    @on(Button.Pressed, "#browse")
    def browse(self) -> None:
        self.push_screen(BrowserScreen(Path.home(), self.browse_root, self.registry_path, self.selected_name))

    @on(Button.Pressed, "#groups")
    def show_groups(self) -> None:
        self.push_screen(GroupScreen(self.registry_path), lambda _: self.action_refresh_dashboard())

    @on(Button.Pressed, "#new-set")
    def create_set(self) -> None:
        def created(name: str | None) -> None:
            if name is not None:
                self.selected_name = name
                self.action_refresh_dashboard()

        self.push_screen(CreateSetScreen(self.registry_path), created)

    @on(Button.Pressed, "#add-member")
    def add_member(self) -> None:
        if self.selected_name is not None:
            def added_member(added: bool | None) -> None:
                if added:
                    self.query_one("#scan-status", Static).update("Membership changed; compare again.")
                    self.action_refresh_dashboard()

            self.push_screen(AddMemberScreen(self.registry_path, self.selected_name),
                             added_member)

    @on(Button.Pressed, "#remove-member")
    def remove_member(self) -> None:
        if self.selected_name is not None:
            def removed_member(removed: bool | None) -> None:
                if removed:
                    self.query_one("#scan-status", Static).update("Membership changed; compare again.")
                    self.action_refresh_dashboard()

            self.push_screen(RemoveMemberScreen(self.registry_path, self.selected_name),
                             removed_member)

    @on(Button.Pressed, "#jobs")
    def show_jobs(self) -> None:
        if self.selected_name is not None:
            self.push_screen(JobsScreen(self.registry_path, self.selected_name),
                             lambda _: self.action_refresh_dashboard())

    @on(Button.Pressed, "#rename-jobs")
    def show_rename_jobs(self) -> None:
        if self.selected_name is not None:
            self.push_screen(RenameJobsScreen(self.registry_path, self.selected_name),
                             lambda _: self.action_refresh_dashboard())

    @on(Button.Pressed, "#directory-move-jobs")
    def show_directory_move_jobs(self) -> None:
        if self.selected_name is not None:
            self.push_screen(DirectoryMoveJobsScreen(self.registry_path, self.selected_name),
                             lambda _: self.action_refresh_dashboard())

    @on(Button.Pressed, "#copy-jobs")
    def show_copy_jobs(self) -> None:
        if self.selected_name is not None:
            self.push_screen(CopyJobsScreen(self.registry_path, self.selected_name),
                             lambda _: self.action_refresh_dashboard())

    @on(Button.Pressed, "#deletion-jobs")
    def show_deletion_jobs(self) -> None:
        if self.selected_name is not None:
            self.push_screen(DeletionJobsScreen(self.registry_path, self.selected_name),
                             lambda _: self.action_refresh_dashboard())

    @on(Button.Pressed, "#local-move-jobs")
    def show_local_move_jobs(self) -> None:
        self.push_screen(LocalMoveJobsScreen(self.registry_path), lambda _: self.action_refresh_dashboard())

    @on(Button.Pressed, "#compare")
    def compare(self) -> None:
        if self.selected_name is not None:
            self.comparing = True
            self.query_one("#compare", Button).disabled = True
            self.query_one("#browse", Button).disabled = True
            self.query_one("#new-set", Button).disabled = True
            self.query_one("#groups", Button).disabled = True
            self.query_one("#add-member", Button).disabled = True
            self.query_one("#remove-member", Button).disabled = True
            self.query_one("#jobs", Button).disabled = True
            self.query_one("#rename-jobs", Button).disabled = True
            self.query_one("#directory-move-jobs", Button).disabled = True
            self.query_one("#copy-jobs", Button).disabled = True
            self.query_one("#deletion-jobs", Button).disabled = True
            self.query_one("#local-move-jobs", Button).disabled = True
            self.query_one("#sets", OptionList).disabled = True
            self.query_one("#scan-status", Static).update(f"Scanning {self.selected_name}...")
            self._compare(self.selected_name)

    @work(thread=True, exclusive=True, group="comparison", exit_on_error=False)
    def _compare(self, name: str) -> None:
        worker = get_current_worker()
        last_report = 0.0
        try:
            registry = CloneRegistry(self.registry_path)
        except (sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.call_from_thread(self._scan_finished, f"Cannot open clone registry: {exc}")
            return

        def report(label: str, checked: int, hashed: int, reused: int) -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise ScanCancelled()
            now = time.monotonic()
            if now - last_report >= 1:
                self.call_from_thread(
                    self._scan_message,
                    f"Scanning {name}: {label}\n{checked:,} files checked ({hashed:,} hashed, {reused:,} cached).",
                )
                last_report = now

        try:
            members = tuple((row["drive_id"], row["relative_path"]) for row in registry.members(name))
            comparison = compare_set(registry, name, progress=report)
            current_members = tuple((row["drive_id"], row["relative_path"]) for row in registry.members(name))
            if members != current_members or len(members) != comparison.members:
                raise CloneError("Clone membership changed during comparison; compare again.")
            count = 0
            examples = []
            for row in comparison.differences():
                if worker.is_cancelled:
                    raise ScanCancelled()
                count += 1
                if len(examples) < 5:
                    examples.append(row["path"])
            message = f"{name}: {count:,} differing path(s)." if count else f"{name}: no differences found."
            if examples:
                message += "\n" + "\n".join(examples)
                if count > len(examples):
                    message += "\nOpen the results to see all differences."
            result = ComparisonResult(name, comparison.set_id, members, count) if count else None
        except ScanCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            message = f"Comparison failed for {name}: {exc}"
            result = None
        finally:
            registry.close()
        if not worker.is_cancelled:
            self.call_from_thread(self._scan_finished, message, result)

    def _scan_message(self, message: str) -> None:
        self.query_one("#scan-status", Static).update(Text(message))

    def _scan_finished(self, message: str, result: ComparisonResult | None = None) -> None:
        self._scan_message(message)
        self.comparing = False
        self.query_one("#browse", Button).disabled = False
        self.query_one("#new-set", Button).disabled = False
        self.query_one("#groups", Button).disabled = False
        self.query_one("#sets", OptionList).disabled = False
        self.action_refresh_dashboard()
        if result is not None:
            self.push_screen(DifferenceScreen(self.registry_path, result),
                             lambda _: self.action_refresh_dashboard())
