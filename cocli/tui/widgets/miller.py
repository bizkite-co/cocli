"""Reusable 3-column Miller navigation building blocks (Context | Focus | Content).

Encodes the core Textual ergonomics required for lag-free Miller workspaces:
1. ``SyncMarkdown`` renders ``rich.markdown.Markdown`` (or any Rich renderable)
   synchronously inside ``Static`` on the active UI frame rather than queuing
   behind ``textual.widgets.Markdown.update()``'s threadpool executor.
2. ``MillerFocusTable`` configures ``cursor_type="row"`` in ``__init__`` without
   shadowing Textual's ``Reactive`` ``cursor_type`` descriptor and emits
   ``CursorRowChanged`` directly from ``watch_cursor_coordinate``.
3. ``MillerColumns`` and ``MillerPane`` standardize the 3-slot horizontal layout
   (``Context | Focus | Content``), focus-within header highlighting, and
   synchronous ``scroll_home(animate=False)`` on content switches.
"""

from __future__ import annotations

from typing import Any, Literal

from rich.console import RenderableType
from rich.markdown import Markdown as RichMarkdown
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.message import Message
from textual.widgets import DataTable, Label, Static

MillerRole = Literal["context", "focus", "content"]


class SyncMarkdown(Static):
    """Synchronous Rich Markdown / Renderable widget for Miller Content panes.

    Avoids Textual's async ``Markdown.update()`` executor + DOM block churn so
    moving ``j``/``k`` or Up/Down in ``Focus`` updates ``Content`` on the exact
    same UI frame.
    """

    def __init__(self, source: str = "", *args: Any, **kwargs: Any) -> None:
        self.source: str = source
        super().__init__(RichMarkdown(source), *args, **kwargs)

    def set_markdown(self, source: str) -> None:
        """Render Markdown text synchronously and record ``.source``."""
        self.source = source
        self.update(RichMarkdown(source))

    def set_renderable(self, renderable: RenderableType, source_text: str = "") -> None:
        """Render any Rich renderable (Table, Group, Panel) synchronously."""
        self.source = source_text
        self.update(renderable)


class MillerFocusTable(DataTable[Any]):
    """Row-cursor ``DataTable`` for the middle ``Focus`` Miller column.

    Safely initializes ``cursor_type="row"`` via ``__init__`` kwargs (preserving
    Textual's ``Reactive`` descriptor) and posts ``CursorRowChanged`` immediately
    whenever the highlighted row changes.
    """

    class CursorRowChanged(Message):
        """Posted synchronously whenever the highlighted row index changes."""

        def __init__(self, row: int, table_id: str | None = None) -> None:
            super().__init__()
            self.row = row
            self.table_id = table_id

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
    ]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("cursor_type", "row")
        super().__init__(*args, **kwargs)
        self.border_title = ""

    def watch_title(self, title: str) -> None:
        self.border_title = ""

    def watch_cursor_coordinate(
        self, old_coordinate: Coordinate, new_coordinate: Coordinate
    ) -> None:
        super().watch_cursor_coordinate(old_coordinate, new_coordinate)
        if old_coordinate.row != new_coordinate.row:
            self.post_message(self.CursorRowChanged(new_coordinate.row, self.id))


class MillerPane(Vertical):
    """Single column (``context``, ``focus``, or ``content``) inside ``MillerColumns``."""

    def __init__(
        self,
        *children: Any,
        role: MillerRole,
        name: str | None = None,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        role_cls = f"search-pane miller-pane miller-{role}-pane"
        merged_classes = f"{role_cls} {classes}".strip() if classes else role_cls
        super().__init__(*children, name=name, id=id, classes=merged_classes)
        self.miller_role: MillerRole = role

    def set_header_text(self, header_id: str, text: str) -> None:
        """Update the single-line header label inside this pane."""
        self.query_one(f"#{header_id}", Label).update(text)


class MillerColumns(Horizontal):
    """Horizontal 3-column container for ``Context | Focus | Content`` layouts."""

    def __init__(
        self,
        *children: Any,
        name: str | None = None,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        merged = f"miller-columns {classes}".strip() if classes else "miller-columns"
        super().__init__(*children, name=name, id=id, classes=merged)

    def reset_scroll(self, scroll_id: str) -> None:
        """Reset a ``VerticalScroll`` pane to the top synchronously on row change."""
        self.query_one(f"#{scroll_id}", VerticalScroll).scroll_home(animate=False)
