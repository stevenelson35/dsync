"""Explicit checkbox rendering shared by dsync TUI selection controls."""

from rich.segment import Segment
from rich.style import Style
from textual.content import Content
from textual.strip import Strip
from textual.style import Style as TextualStyle
from textual.widgets import Checkbox as TextualCheckbox
from textual.widgets import SelectionList
from textual.widgets._option_list import OptionList


class DsyncCheckbox(TextualCheckbox):
    BUTTON_LEFT = "["
    BUTTON_INNER = " "
    BUTTON_RIGHT = "]"

    @property
    def _button(self) -> Content:
        button_style = self.get_visual_style("toggle--button")
        side_style = TextualStyle(
            foreground=button_style.background,
            background=self.background_colors[1],
        )
        inner = "✓" if self.value else " "
        return Content.assemble(
            (self.BUTTON_LEFT, side_style),
            (inner, button_style),
            (self.BUTTON_RIGHT, side_style),
        )


class DsyncSelectionList(SelectionList):
    def get_left_gutter_width(self) -> int:
        return 4

    def render_line(self, y: int) -> Strip:
        line = OptionList.render_line(self, y)
        _, scroll_y = self.scroll_offset
        selection_index = scroll_y + y
        try:
            selection = self.get_option_at_index(selection_index)
        except Exception:
            return line

        component_style = "selection-list--button"
        if selection.value in self._selected:
            component_style += "-selected"
        if self.highlighted == selection_index:
            component_style += "-highlighted"

        underlying_style = next(iter(line)).style or self.rich_style
        button_style = self.get_component_rich_style(component_style)
        side_style = Style.from_color(button_style.bgcolor, underlying_style.bgcolor)
        side_style += Style(meta={"option": selection_index})
        button_style += Style(meta={"option": selection_index})

        return Strip(
            [
                Segment("[", style=side_style),
                Segment("✓" if selection.value in self._selected else " ", style=button_style),
                Segment("]", style=side_style),
                Segment(" ", style=underlying_style),
                *line,
            ]
        )
