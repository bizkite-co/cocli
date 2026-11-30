"""3-Column Miller Stations Browser (Context | Focus | Content).

Provides unified, lag-free Miller navigation across ``cocli`` Queues, Indexes,
and WAL Journals:
- **Left (`Context`)**: Station family filter + Station selector + live path breadcrumb
- **Middle (`Focus`)**: Sliding drill-down across declared ``StationDecl`` phases,
  bounded shards, JSON tasks, and ``.usv`` rows, with ``/`` grep
- **Right (`Content`)**: 3-mode synchronous ``SyncMarkdown`` Station Inspector:
  - ``1`` **DATA**: Field-zipped USV/JSON record + live Pydantic validation + ``o`` CRM jump
  - ``2`` **SCHEMA**: Frictionless ``datapackage.json`` fields, hash drift, & conformance audit
  - ``3`` **LINEAGE**: ``StationDecl`` module, ``path_template``, combinators, & pipeline edges
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Optional, cast

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, VerticalScroll
from textual.widgets import DataTable, Input, Label, ListItem, ListView

from cocli.application.station_browser_service import (
    StationDescriptor,
    StationFamily,
    StationFocusNode,
    list_focus_nodes,
    list_station_descriptors,
    render_inspector_markdown,
    resolve_schema_for_path,
)
from cocli.core.paths import paths

from ..breadcrumb import format_locator
from .inputs import CocliSearchInput
from .list_filter import (
    ListFilterState,
    applied_header,
    cancel_filter,
    clear_filter,
    commit_filter,
)
from .miller import MillerColumns, MillerFocusTable, MillerPane, SyncMarkdown
from .remote_pull import RemotePullMixin

if TYPE_CHECKING:
    from ..app import CocliApp

logger = logging.getLogger(__name__)

InspectorMode = Literal["data", "schema", "lineage"]

STATION_FAMILIES: list[tuple[str, str, Optional[StationFamily]]] = [
    ("fam_all", "All Stations", None),
    ("fam_queues", "Queues (Pipeline)", "queues"),
    ("fam_indexes", "Indexes (Materialized)", "indexes"),
    ("fam_wal", "WAL Journals", "wal"),
]


class StationFamilyItem(ListItem):
    def __init__(
        self, item_id: str, label: str, family: Optional[StationFamily]
    ) -> None:
        super().__init__(id=item_id)
        self.family_label = label
        self.family = family

    def compose(self) -> ComposeResult:
        yield Label(self.family_label)


class StationListItem(ListItem):
    def __init__(self, descriptor: StationDescriptor) -> None:
        super().__init__()
        self.descriptor = descriptor

    def compose(self) -> ComposeResult:
        yield Label(self.descriptor.label)


class StationsBrowserView(RemotePullMixin, Container, can_focus=True):
    """3-Column Miller Browser for Queues, Indexes, WAL Journals, and Schemas."""

    BINDINGS = [
        Binding("h", "miller_left", "Up / Back", show=True),
        Binding("l", "drill_right", "Drill In", show=True),
        Binding("1", "mode_data", "1:Data", show=True),
        Binding("2", "mode_schema", "2:Schema", show=True),
        Binding("3", "mode_lineage", "3:Lineage", show=True),
        Binding("m", "cycle_mode", "Cycle Mode", show=False),
        Binding("/", "open_grep", "Grep", show=True),
        Binding("o", "open_entity", "Open Entity", show=True),
        Binding("p", "pull_remote", "Pull Queue", show=True),
        Binding("[", "focus_context", "Focus Stations", show=False),
        Binding("]", "focus_middle", "Focus Items", show=False),
    ]

    def __init__(self, *args: Any, lazy_load: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._lazy_load = lazy_load
        self._family_filter: Optional[StationFamily] = None
        self._stations: list[StationDescriptor] = []
        self._active_station: Optional[StationDescriptor] = None
        self._path_stack: list[Path] = []
        self._focus_nodes: list[StationFocusNode] = []
        self._inspector_mode: InspectorMode = "data"
        self._filter_state = ListFilterState()
        self.focus_table = MillerFocusTable(id="stations-focus-table")
        self.grep_input = CocliSearchInput(
            placeholder="Grep station phase / USV rows (Enter to apply, Esc to cancel)...",
            id="stations-grep-input",
            classes="list-filter",
        )

    def compose(self) -> ComposeResult:
        with MillerColumns(id="stations-miller-columns"):
            with MillerPane(role="context", id="stations-context-pane"):
                yield Label(
                    "CONTEXT · STATIONS",
                    id="stations-context-header",
                    classes="pane-header",
                )
                yield ListView(
                    *[
                        StationFamilyItem(fid, flabel, fam)
                        for fid, flabel, fam in STATION_FAMILIES
                    ],
                    id="stations-family-list",
                )
                yield ListView(id="stations-list")
                yield Label("/", id="stations-breadcrumb")

            with MillerPane(role="focus", id="stations-focus-pane"):
                yield Label(
                    "FOCUS · PHASES & SHARDS",
                    id="stations-focus-header",
                    classes="pane-header",
                )
                yield self.grep_input
                yield self.focus_table

            with MillerPane(role="content", id="stations-content-pane"):
                yield Label(
                    self._content_header_text(),
                    id="stations-content-header",
                    classes="pane-header",
                )
                with VerticalScroll(id="stations-content-scroll", can_focus=True):
                    yield SyncMarkdown(
                        "Select a station to inspect phases, data, Frictionless schemas, and lineage.",
                        id="stations-inspector-md",
                    )

    def on_mount(self) -> None:
        self.focus_table.add_column("Node / Record", width=32)
        self.focus_table.add_column("Summary", width=42)
        fam_lv = self.query_one("#stations-family-list", ListView)
        if fam_lv.children and fam_lv.index is None:
            fam_lv.index = 0
        if not self._lazy_load:
            self.reload_stations()

    def _campaign_name(self) -> str:
        app = cast("CocliApp", self.app)
        if hasattr(app, "services") and app.services.campaign_name:
            return app.services.campaign_name
        return "roadmap"

    def reload_stations(self, select_station_id: Optional[str] = None) -> None:
        """Rebuild the left station list for the active campaign & family filter."""
        campaign = self._campaign_name()
        self._stations = list_station_descriptors(campaign, self._family_filter)
        stations_lv = self.query_one("#stations-list", ListView)
        stations_lv.clear()
        for desc in self._stations:
            stations_lv.append(StationListItem(desc))

        target_idx = 0
        if select_station_id:
            for idx, desc in enumerate(self._stations):
                if desc.station_id == select_station_id:
                    target_idx = idx
                    break
        if self._stations:
            stations_lv.index = target_idx
            self._select_station(self._stations[target_idx])
        else:
            self._active_station = None
            self._focus_nodes = []
            self.focus_table.clear()

    def select_station_by_identity(
        self, family: StationFamily, name: str, focus_middle: bool = True
    ) -> None:
        """Jump directly to ``family:name`` (e.g. ``queues:gm-list``)."""
        self._family_filter = None
        fam_lv = self.query_one("#stations-family-list", ListView)
        fam_lv.index = 0
        self.reload_stations(select_station_id=f"{family}:{name}")
        if focus_middle:
            self.focus_table.focus()
            self.call_after_refresh(self.focus_table.focus)

    def _select_station(self, station: StationDescriptor) -> None:
        self._active_station = station
        self._path_stack = [station.root_path]
        clear_filter(self._filter_state)
        self._hide_grep_input()
        self._refresh_focus_column()

    def _current_target_path(self) -> Optional[Path]:
        if self._path_stack:
            return self._path_stack[-1]
        if self._active_station:
            return self._active_station.root_path
        return None

    def _refresh_focus_column(self) -> None:
        if not self._active_station:
            return
        target = self._current_target_path()
        self._focus_nodes = list_focus_nodes(
            self._active_station,
            target_path=target,
            grep_query=self._filter_state.committed,
        )

        # Update breadcrumb & Focus header
        rel_crumb = self._active_station.name
        if target and target != self._active_station.root_path:
            try:
                sub = target.relative_to(self._active_station.root_path)
                rel_crumb = f"{self._active_station.name}/{sub}"
            except ValueError:
                rel_crumb = target.name
        self.query_one("#stations-breadcrumb", Label).update(f"📍 {rel_crumb}")

        base_hdr = f"FOCUS · {rel_crumb} ({len(self._focus_nodes)})"
        self.query_one("#stations-focus-header", Label).update(
            applied_header(base_hdr, self._filter_state)
        )

        self.focus_table.clear()
        for node in self._focus_nodes:
            self.focus_table.add_row(node.label, node.summary)

        if self._focus_nodes:
            self.focus_table.move_cursor(row=0)
            self._render_inspector(self._focus_nodes[0])
        else:
            self._render_inspector(None)

    def _selected_focus_node(self) -> Optional[StationFocusNode]:
        row = self.focus_table.cursor_row
        if isinstance(row, int) and 0 <= row < len(self._focus_nodes):
            return self._focus_nodes[row]
        return None

    def _content_header_text(self) -> str:
        m = self._inspector_mode
        d_lbl = "[1:DATA]" if m == "data" else "1:Data"
        s_lbl = "[2:SCHEMA]" if m == "schema" else "2:Schema"
        l_lbl = "[3:LINEAGE]" if m == "lineage" else "3:Lineage"
        return f"CONTENT · {d_lbl}  {s_lbl}  {l_lbl}"

    def _render_inspector(self, node: Optional[StationFocusNode]) -> None:
        self.query_one("#stations-content-header", Label).update(
            self._content_header_text()
        )
        if not self._active_station:
            return
        md = render_inspector_markdown(
            self._active_station,
            node,
            self._inspector_mode,
            self._campaign_name(),
        )
        self.query_one("#stations-inspector-md", SyncMarkdown).set_markdown(md)
        self.query_one("#stations-content-scroll", VerticalScroll).scroll_home(
            animate=False
        )

    @on(ListView.Highlighted, "#stations-family-list")
    def _on_family_highlighted(self, event: ListView.Highlighted) -> None:
        if isinstance(event.item, StationFamilyItem):
            if self._family_filter != event.item.family:
                self._family_filter = event.item.family
                self.reload_stations()

    @on(ListView.Selected, "#stations-family-list")
    def _on_family_selected(self, event: ListView.Selected) -> None:
        event.stop()
        if isinstance(event.item, StationFamilyItem):
            self._family_filter = event.item.family
            self.reload_stations()
            self.query_one("#stations-list", ListView).focus()

    @on(ListView.Highlighted, "#stations-list")
    def _on_station_highlighted(self, event: ListView.Highlighted) -> None:
        if isinstance(event.item, StationListItem):
            if (
                self._active_station is None
                or self._active_station.station_id != event.item.descriptor.station_id
            ):
                self._select_station(event.item.descriptor)

    @on(ListView.Selected, "#stations-list")
    def _on_station_selected(self, event: ListView.Selected) -> None:
        event.stop()
        if isinstance(event.item, StationListItem):
            self._select_station(event.item.descriptor)
            self.focus_table.focus()

    @on(MillerFocusTable.CursorRowChanged)
    def _on_focus_row_changed(self, event: MillerFocusTable.CursorRowChanged) -> None:
        if 0 <= event.row < len(self._focus_nodes):
            self._render_inspector(self._focus_nodes[event.row])

    @on(DataTable.RowHighlighted, "#stations-focus-table")
    def _on_focus_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if 0 <= event.cursor_row < len(self._focus_nodes):
            self._render_inspector(self._focus_nodes[event.cursor_row])

    @on(DataTable.RowSelected, "#stations-focus-table")
    def _on_focus_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        self.action_drill_right()

    @on(Input.Submitted, "#stations-grep-input")
    def _on_grep_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        commit_filter(self._filter_state, event.value)
        self._hide_grep_input()
        self._refresh_focus_column()
        self.focus_table.focus()

    def _hide_grep_input(self) -> None:
        self.grep_input.remove_class("-open")

    def action_open_grep(self) -> None:
        self._filter_state.editing = True
        self.grep_input.value = self._filter_state.committed
        self.grep_input.add_class("-open")
        self.grep_input.focus()

    def action_mode_data(self) -> None:
        self._inspector_mode = "data"
        self._render_inspector(self._selected_focus_node())

    def action_mode_schema(self) -> None:
        self._inspector_mode = "schema"
        self._render_inspector(self._selected_focus_node())

    def action_mode_lineage(self) -> None:
        self._inspector_mode = "lineage"
        self._render_inspector(self._selected_focus_node())

    def action_cycle_mode(self) -> None:
        order: tuple[InspectorMode, InspectorMode, InspectorMode] = (
            "data",
            "schema",
            "lineage",
        )
        idx = order.index(self._inspector_mode)
        self._inspector_mode = order[(idx + 1) % len(order)]
        self._render_inspector(self._selected_focus_node())

    def action_focus_context(self) -> None:
        self.query_one("#stations-list", ListView).focus()

    def action_focus_middle(self) -> None:
        self.focus_table.focus()

    def action_open_entity(self) -> None:
        """Jump from a highlighted USV/JSON station record straight to PersonDetail or CompanyDetail."""
        node = self._selected_focus_node()
        if node is None:
            return
        app = cast("CocliApp", self.app)
        if node.person_slug and paths.people.entry(node.person_slug).exists():
            app.open_person_detail(node.person_slug)
            return
        if node.company_slug:
            app.open_company_detail(node.company_slug)
            return
        self.app.notify("No company_slug or person_slug on selected item", severity="warning")

    def action_drill_right(self) -> None:
        """Slide right (`l` / `Enter`): Context -> Focus -> Subpath/USV rows -> Content scroll."""
        fam_lv = self.query_one("#stations-family-list", ListView)
        stations_lv = self.query_one("#stations-list", ListView)
        if fam_lv.has_focus:
            stations_lv.focus()
            return
        if stations_lv.has_focus:
            self.focus_table.focus()
            return

        node = self._selected_focus_node()
        if node is None:
            return
        if node.kind in ("phase", "dir", "usv_file"):
            if not node.exists:
                self.app.notify(
                    f"{node.label} is declared by StationDecl but not yet materialized on disk",
                    severity="warning",
                )
                return
            clear_filter(self._filter_state)
            self._path_stack.append(node.path)
            self._refresh_focus_column()
            return
        # Leaf record (usv_row / json_file / file): slide focus to Content scroll
        self.query_one("#stations-content-scroll", VerticalScroll).focus()

    def action_miller_left(self) -> None:
        """Handle 'h' key via Textual BINDINGS before CocliApp.action_navigate_up."""
        if self.grep_input.has_focus:
            return
        if self.action_drill_left():
            return
        try:
            nav_list = self.app.query_one("#app_nav_list", ListView)
            if nav_list.visible:
                nav_list.focus()
                return
        except Exception:
            pass
        nav_up = getattr(self.app, "action_navigate_up", None)
        if callable(nav_up):
            nav_up()

    def action_drill_left(self) -> bool:
        """Slide left (`h`): Content -> Focus -> Parent path -> Context list.

        Returns True if handled internally, False if already at leftmost Context pane.
        """
        content_scroll = self.query_one("#stations-content-scroll", VerticalScroll)
        if content_scroll.has_focus or content_scroll.has_focus_within:
            self.focus_table.focus()
            return True

        if self.focus_table.has_focus:
            if self._filter_state.committed:
                clear_filter(self._filter_state)
                self._refresh_focus_column()
                return True
            if len(self._path_stack) > 1:
                self._path_stack.pop()
                self._refresh_focus_column()
                return True
            self.query_one("#stations-list", ListView).focus()
            return True

        stations_lv = self.query_one("#stations-list", ListView)
        if stations_lv.has_focus:
            return False

        return False

    def get_breadcrumb_locator(self) -> str:
        """Return paste-ready breadcrumb + data path (with #L<row> for USV records)."""
        if not self._active_station:
            return format_locator(
                ["Stations"], paths.campaign(self._campaign_name()).path, is_dir_hint=True
            )

        st = self._active_station
        station_tag = f"{st.family}:{st.name}"
        if self._inspector_mode != "data":
            station_tag = f"{station_tag} ({self._inspector_mode})"
        trail: list[str] = ["Stations", station_tag]

        target = self._current_target_path() or st.root_path
        if target != st.root_path:
            try:
                rel_sub = str(target.relative_to(st.root_path))
                trail.append(rel_sub)
            except ValueError:
                trail.append(target.name)

        if self._filter_state.committed.strip():
            trail.append(f"/{self._filter_state.committed.strip()}")

        node = self._selected_focus_node()
        if self._inspector_mode == "schema":
            schema = resolve_schema_for_path(st, node.path if node else target)
            if schema.datapackage_path is not None:
                return format_locator(trail, schema.datapackage_path)

        if node is not None:
            if node.kind == "usv_row":
                entity_hint = node.company_slug or node.person_slug or ""
                row_lbl = f"#L{node.row_number}" + (
                    f" ({entity_hint})" if entity_hint else ""
                )
                if not trail[-1].endswith(node.path.name):
                    trail.append(f"{node.path.name}{row_lbl}")
                else:
                    trail[-1] = f"{trail[-1]}{row_lbl}"
                return format_locator(
                    trail, node.path, line_number=node.row_number
                )

            clean_name = (
                node.label.split(" ", 1)[1]
                if " " in node.label and not node.label[0].isalnum()
                else node.label
            )
            trail.append(clean_name)
            return format_locator(
                trail,
                node.path,
                is_dir_hint=node.kind in ("phase", "dir"),
            )

        return format_locator(trail, target, is_dir_hint=target.is_dir())

    def remote_pull_label(self) -> str:
        if self._active_station and self._active_station.family == "queues":
            return f"{self._active_station.name} queue"
        return "station"

    async def fetch_remote(self) -> str:
        if not self._active_station or self._active_station.family != "queues":
            return "Select a queue station to pull from S3"
        app = cast("CocliApp", self.app)
        q_name = self._active_station.name
        result = await asyncio.to_thread(
            app.services.data_sync_service.sync_queues, q_name
        )
        if isinstance(result, dict) and result.get("status") == "error":
            raise RuntimeError(str(result.get("message") or "sync failed"))
        self._refresh_focus_column()
        return f"Pulled {q_name}"

    def on_key(self, event: events.Key) -> None:
        if getattr(self.app, "leader_mode", False):
            return

        if self.grep_input.has_focus:
            if event.key == "escape":
                restored = cancel_filter(self._filter_state, self.grep_input.value)
                if restored is not None:
                    self.grep_input.value = restored
                self._hide_grep_input()
                self.focus_table.focus()
                event.prevent_default()
                event.stop()
            return

        if isinstance(self.app.focused, Input):
            return

        content_scroll = self.query_one("#stations-content-scroll", VerticalScroll)
        fam_lv = self.query_one("#stations-family-list", ListView)
        stations_lv = self.query_one("#stations-list", ListView)

        if event.key == "l":
            self.action_drill_right()
            event.prevent_default()
            event.stop()
            return

        if event.key == "h":
            if self.action_drill_left():
                event.prevent_default()
                event.stop()
                return

        if event.key == "escape" and self._filter_state.committed:
            clear_filter(self._filter_state)
            self._refresh_focus_column()
            event.prevent_default()
            event.stop()
            return

        if content_scroll.has_focus:
            if event.key == "j":
                content_scroll.scroll_down()
                event.prevent_default()
                event.stop()
            elif event.key == "k":
                content_scroll.scroll_up()
                event.prevent_default()
                event.stop()
        elif fam_lv.has_focus:
            if event.key == "j":
                fam_lv.action_cursor_down()
                event.prevent_default()
                event.stop()
            elif event.key == "k":
                fam_lv.action_cursor_up()
                event.prevent_default()
                event.stop()
        elif stations_lv.has_focus:
            if event.key == "j":
                stations_lv.action_cursor_down()
                event.prevent_default()
                event.stop()
            elif event.key == "k":
                stations_lv.action_cursor_up()
                event.prevent_default()
                event.stop()
