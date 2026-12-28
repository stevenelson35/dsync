"""Review and remove clone membership without touching member files."""

import sqlite3
from pathlib import Path

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option

from .clones import CloneError, CloneRegistry

Member = tuple[str, str, str, str | None]


class ConfirmRemoveMemberScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmRemoveMemberScreen { align: center middle; }
    ConfirmRemoveMemberScreen > Vertical {
        width: 90%; max-width: 90; height: auto; max-height: 90%;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    ConfirmRemoveMemberScreen VerticalScroll { height: auto; max-height: 12; }
    ConfirmRemoveMemberScreen Horizontal { height: auto; }
    ConfirmRemoveMemberScreen Button { margin-right: 1; }
    """

    def __init__(self, name: str, member: Member):
        super().__init__()
        self.set_name, self.member = name, member

    def compose(self) -> ComposeResult:
        drive_id, drive_name, relative, root = self.member
        with Vertical():
            yield Static("Remove clone member?")
            with VerticalScroll():
                yield Static(Text(
                    f"Set: {self.set_name}\n"
                    f"Member: {drive_name} [{drive_id}]\n"
                    f"Location: {root or '(not mapped)'} / {relative}\n\n"
                    "Only membership and cached comparison records are removed. "
                    "Files are not deleted. Other registries and their jobs are not changed."
                ))
            with Horizontal():
                yield Button("Remove", id="confirm-remove-member", variant="warning")
                yield Button("Cancel", id="cancel-remove-confirmation")

    @on(Button.Pressed, "#confirm-remove-member")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#cancel-remove-confirmation")
    def action_cancel(self) -> None:
        self.dismiss(False)


class RemoveMemberScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    RemoveMemberScreen { align: center middle; }
    RemoveMemberScreen > Vertical {
        width: 90%; max-width: 90; height: 80%; max-height: 25;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    RemoveMemberScreen OptionList { height: 1fr; }
    RemoveMemberScreen #remove-member-status { height: auto; max-height: 5; overflow-y: auto; }
    RemoveMemberScreen Horizontal { height: auto; }
    RemoveMemberScreen Button { margin-right: 1; }
    """

    def __init__(self, registry_path: Path, name: str):
        super().__init__()
        self.registry_path, self.set_name = registry_path, name
        self.members: tuple[Member, ...] = ()
        self.applying = False

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(Text(f"Select a member to remove from {self.set_name}"))
            yield OptionList(id="remove-member-list", markup=False)
            yield Static("Files are not deleted. Offline members can be selected.", id="remove-member-status")
            with Horizontal():
                yield Button("Review", id="review-remove-member", disabled=True)
                yield Button("Cancel", id="cancel-remove-member")

    def on_mount(self) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                self.members = tuple(
                    (row["drive_id"], row["drive_name"], row["relative_path"], row["root"])
                    for row in registry.members(self.set_name)
                )
            finally:
                registry.close()
            options = self.query_one(OptionList)
            options.add_options([
                Option(Text(f"{name} [{drive_id[:8]}]: {root or '(not mapped)'} / {relative}"))
                for drive_id, name, relative, root in self.members
            ])
            if self.members:
                options.highlighted = 0
                self.query_one("#review-remove-member", Button).disabled = False
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#remove-member-status", Static).update(Text(str(exc)))

    @on(Button.Pressed, "#review-remove-member")
    def review(self) -> None:
        index = self.query_one(OptionList).highlighted
        if index is None or index >= len(self.members):
            return
        member = self.members[index]
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                registry.check_member_removal(self.set_name, member[0], member[2])
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#remove-member-status", Static).update(Text(str(exc)))
            return

        def confirmed(accept: bool | None) -> None:
            if accept:
                self.applying = True
                self.query_one("#review-remove-member", Button).disabled = True
                self.query_one("#cancel-remove-member", Button).disabled = True
                self.query_one(OptionList).disabled = True
                self.query_one("#remove-member-status", Static).update("Removing records...")
                self.app.run_worker(lambda: self._remove(member), thread=True,
                                    group="remove-member", exit_on_error=False)

        self.app.push_screen(ConfirmRemoveMemberScreen(self.set_name, member), confirmed)

    def _remove(self, member: Member) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                registry.remove_member(self.set_name, member[0], member[2], expected_members=self.members)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.app.call_from_thread(self._failed, str(exc))
            return
        self.app.call_from_thread(self.dismiss, True)

    def _failed(self, message: str) -> None:
        self.applying = False
        self.query_one("#remove-member-status", Static).update(Text(message))
        self.query_one("#review-remove-member", Button).disabled = False
        self.query_one("#cancel-remove-member", Button).disabled = False
        self.query_one(OptionList).disabled = False

    @on(Button.Pressed, "#cancel-remove-member")
    def action_cancel(self) -> None:
        if not self.applying:
            self.dismiss(False)
