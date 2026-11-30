from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional, cast

from pydantic import ValidationError
from textual import events, on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widget import Widget
from textual.widgets import (
    Checkbox,
    Input,
    Label,
    ListItem,
    ListView,
    LoadingIndicator,
    Static,
)

from cocli.core.paths import paths
from cocli.models.campaigns.campaign import Campaign

from ..breadcrumb import format_locator
from .campaign_detail import CampaignDetail
from .campaign_selection import CampaignSelection
from .cluster_view import ClusterView
from .indexes_view import IndexDetail, IndexSelection
from .log_viewer import LogViewerModal, capture_logs
from .queues_view import QueueDetail, QueueSelection
from .stations_browser import StationsBrowserView
from .status_view import StatusView

if TYPE_CHECKING:
    from ..app import CocliApp

logger = logging.getLogger(__name__)


def _format_campaign_load_error(exc: Exception) -> str:
    """Pydantic's default str(ValidationError) buries the field name after
    a huge input_value dump; the TUI only showed 'Field required' for
    image-annex missing [import] (2026-09-19)."""
    if isinstance(exc, ValidationError):
        lines = []
        for err in exc.errors():
            loc = ".".join(str(part) for part in err.get("loc", ())) or "(unknown)"
            lines.append(f"{loc}: {err.get('msg', 'invalid')}")
        if lines:
            return "\n".join(lines)
    return str(exc)


class ApplicationView(Container):
    """A consolidated view for Application-level tasks."""

    class CampaignActivated(Message):
        def __init__(self, campaign_name: str) -> None:
            super().__init__()
            self.campaign_name = campaign_name

    BINDINGS = [
        ("[", "focus_sidebar", "Focus Sidebar"),
        ("]", "focus_content", "Focus Content"),
        ("v", "view_full_log", "View Full Log"),
        ("ctrl+r", "run_active_operation", "Run Operation"),
        Binding("enter", "run_active_operation", "Run Operation", show=False),
        Binding("i", "edit_op_params", "Edit Operation Parameters"),
    ]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.active_category: str = "operations"
        self.active_op_id: Optional[str] = None
        self.can_focus = True
        self.current_log_content: str = ""

    def compose(self) -> ComposeResult:
        with Horizontal():
            # Left Column: Stacked Sidebar
            with Vertical(id="app_sidebar_column"):
                with Vertical(id="app_nav_container"):
                    yield Label("Admin", classes="sidebar-title")
                    yield ListView(
                        ListItem(Label("Campaigns"), id="nav_campaigns"),
                        ListItem(Label("Cluster Dashboard"), id="nav_cluster"),
                        ListItem(Label("Environment Status"), id="nav_status"),
                        ListItem(Label("Indexes"), id="nav_indexes"),
                        ListItem(Label("Queues"), id="nav_queues"),
                        ListItem(Label("Operations"), id="nav_operations"),
                        ListItem(Label("Stations (Miller)"), id="nav_stations"),
                        id="app_nav_list",
                    )

                with Vertical(id="app_sub_nav_container"):
                    yield Label("Menu", id="sub_sidebar_title", classes="sidebar-title")
                    yield QueueSelection(
                        id="sidebar_queues", classes="sub-sidebar-list"
                    )
                    yield IndexSelection(
                        id="sidebar_indexes", classes="sub-sidebar-list"
                    )
                    yield CampaignSelection(
                        id="sidebar_campaigns", classes="sub-sidebar-list"
                    )
                    yield ListView(
                        ListItem(Label("[dim]--- Reporting ---[/dim]"), disabled=True),
                        ListItem(Label("Generate Report"), id="op_report"),
                        ListItem(Label("Analyze Emails"), id="op_analyze_emails"),
                        # Sync
                        ListItem(Label("[dim]--- Data Sync ---[/dim]"), disabled=True),
                        ListItem(Label("Sync All"), id="op_sync_all"),
                        ListItem(Label("Refresh DEV from PROD"), id="op_refresh_dev"),
                        ListItem(Label("Sync GM List Queue"), id="op_sync_gm_list"),
                        ListItem(
                            Label("Sync GM Details Queue"), id="op_sync_gm_details"
                        ),
                        ListItem(
                            Label("Sync Enrichment Queue"), id="op_sync_enrichment"
                        ),
                        ListItem(Label("Sync Indexes"), id="op_sync_indexes"),
                        # Maintenance
                        ListItem(
                            Label("[dim]--- Maintenance ---[/dim]"), disabled=True
                        ),
                        ListItem(Label("Compact Email Index"), id="op_compact_index"),
                        ListItem(Label("Compact Prospects"), id="op_compact_prospects"),
                        ListItem(Label("Compile Lifecycle"), id="op_compile_lifecycle"),
                        ListItem(
                            Label("Compile To-Call List"), id="op_compile_to_call"
                        ),
                        ListItem(
                            Label("Purge To-Call Queue"), id="op_purge_to_call"
                        ),
                        ListItem(Label("Restore Company Names"), id="op_restore_names"),
                        ListItem(Label("Push Local Queue"), id="op_push_queue"),
                        ListItem(Label("Audit Integrity"), id="op_audit_integrity"),
                        ListItem(Label("Audit Queue"), id="op_audit_queue"),
                        ListItem(Label("Purge Pending"), id="op_purge_pending"),
                        ListItem(
                            Label("Rollout Discovery Batch"), id="op_rollout_discovery"
                        ),
                        ListItem(Label("Cluster Path Check"), id="op_path_check"),
                        id="sidebar_operations",
                        classes="sub-sidebar-list",
                    )

            # Center: The main content area
            with Container(id="app_main_content"):
                yield LoadingIndicator(id="app_loading", classes="hidden")

                # Content Roots
                with VerticalScroll(
                    id="view_operations", classes="category-content-root"
                ):
                    with Horizontal(id="op_header_row", classes="pane-header"):
                        yield Label(
                            "Select an operation.", id="op_title", classes="op-title"
                        )
                        yield Static("", id="op_status_indicator")
                    yield Static("", id="op_description", classes="op-description")
                    yield Label("", id="op_last_run", classes="op-timestamp")
                    with Vertical(id="op_params_area"):
                        yield Label("Operation Parameters:", id="op_params_title")
                        with Horizontal(id="op_name_container"):
                            yield Label("Batch Name:", id="op_name_label")
                            yield Input(
                                placeholder="rollout_1",
                                id="op_name_input",
                                value="rollout_1",
                            )
                        with Horizontal(id="op_limit_container"):
                            yield Label("Limit (Target Amount):", id="op_limit_label")
                            yield Input(
                                placeholder="20", id="op_limit_input", value="20"
                            )
                        with Horizontal(id="op_purge_container"):
                            yield Checkbox(
                                "Purge existing queue before repopulating",
                                id="op_purge_checkbox",
                                value=False,
                            )
                        with Horizontal(id="op_dry_run_container"):
                            yield Checkbox(
                                "Dry run (preview only, writes nothing)",
                                id="op_dry_run_checkbox",
                                value=True,
                            )
                    yield Container(id="op_content_area")
                    with VerticalScroll(id="op_log_preview_container"):
                        yield Static("", id="op_log_preview")

                yield QueueDetail(id="queue_detail", classes="category-content-root")
                yield IndexDetail(id="index_detail", classes="category-content-root")
                yield CampaignDetail(
                    id="campaign-detail", classes="category-content-root"
                )

                yield StatusView(id="view_status", classes="category-content-root")
                yield ClusterView(id="view_cluster", classes="category-content-root")
                yield StationsBrowserView(
                    id="view_stations",
                    classes="category-content-root",
                    lazy_load=True,
                )

            # Right sidebar for Recent Operations
            with Vertical(id="app_recent_runs"):
                yield Label("Recent Runs", classes="sidebar-title")
                yield ListView(id="recent_runs_list")

    async def on_mount(self) -> None:
        from ..app import time_perf

        with time_perf("TUI: ApplicationView.on_mount"):
            self.query_one("#app_loading").display = False
            nav_list = self.query_one("#app_nav_list", ListView)
            nav_list.index = 0

            self.query_one("#op_params_area").display = False

            def initial_setup() -> None:
                if self.active_category == "operations":
                    self.show_category("campaigns", focus=False)
                    nav_list.focus()

            self.call_after_refresh(initial_setup)
            self.update_recent_runs()

    def get_breadcrumb_locator(self) -> str:
        """Return paste-ready breadcrumb + data path for the active Admin subview."""
        app = cast("CocliApp", self.app)
        campaign = app.services.campaign_name or "roadmap"

        if self.active_category == "stations":
            sb = self.query_one("#view_stations", StationsBrowserView)
            return sb.get_breadcrumb_locator()

        if self.active_category == "queues":
            q_detail = self.query_one("#queue_detail", QueueDetail)
            if q_detail.active_queue is not None:
                q_name = q_detail.active_queue.name
                return format_locator(
                    ["Admin", "Queues", q_name],
                    paths.campaign(campaign).queue(q_name).path,
                    is_dir_hint=True,
                )
            return format_locator(
                ["Admin", "Queues"],
                paths.campaign(campaign).queues,
                is_dir_hint=True,
            )

        if self.active_category == "indexes":
            idx_detail = self.query_one("#index_detail", IndexDetail)
            if idx_detail.active_index:
                idx_map = {
                    "gm_prospects": "google_maps_prospects",
                    "email_index": "emails",
                    "domain_index": "domains",
                    "lifecycle": "lifecycle",
                    "exclusions": "exclude",
                }
                mapped = idx_map.get(idx_detail.active_index, idx_detail.active_index)
                target_path = (
                    paths.indexes / "domains"
                    if mapped == "domains"
                    else paths.campaign(campaign).index(mapped).path
                )
                return format_locator(
                    ["Admin", "Indexes", mapped], target_path, is_dir_hint=True
                )
            return format_locator(
                ["Admin", "Indexes"],
                paths.campaign(campaign).indexes,
                is_dir_hint=True,
            )

        if self.active_category == "campaigns":
            c_lv = self.query_one("#sidebar_campaigns", ListView)
            item = c_lv.highlighted_child
            c_name = (
                str(item.id).replace("camp_", "")
                if item and item.id
                else campaign
            )
            return format_locator(
                ["Admin", "Campaigns", c_name],
                paths.campaign(c_name).config,
            )

        if self.active_category == "operations":
            op_part = self.active_op_id or "none"
            return format_locator(
                ["Admin", "Operations", op_part],
                paths.campaign(campaign).path,
                is_dir_hint=True,
            )

        return format_locator(
            ["Admin", self.active_category.title()],
            paths.campaign(campaign).path,
            is_dir_hint=True,
        )

    def open_station_in_miller(
        self, family: Any, station_name: str
    ) -> None:
        """Switch Admin to the 3-column Stations Miller browser focused on ``station_name``."""
        self.app.set_focus(None)
        nav_list = self.query_one("#app_nav_list", ListView)
        nav_list.index = 6
        self.show_category("stations", focus=False)
        sb = self.query_one("#view_stations", StationsBrowserView)
        sb.select_station_by_identity(family, station_name, focus_middle=True)

    def action_focus_sidebar(self) -> None:
        self.query_one("#app_nav_list", ListView).focus()

    def action_focus_content(self) -> None:
        target = self._get_active_sidebar_widget()
        if target:
            target.focus()

    def _get_active_sidebar_widget(self) -> Optional[Widget]:
        cmap = {
            "operations": "#sidebar_operations",
            "campaigns": "#sidebar_campaigns",
            "indexes": "#sidebar_indexes",
            "queues": "#sidebar_queues",
        }
        sel = cmap.get(self.active_category)
        if sel:
            try:
                return self.query_one(sel)
            except Exception:
                return None
        return None

    def on_key(self, event: events.Key) -> None:
        focused = self.app.focused
        if not focused or isinstance(focused, Input):
            return

        if event.key == "h":
            if self.active_category in ["queues", "indexes"] and focused.id in [
                "queue_detail",
                "index_detail",
            ]:
                sw = self._get_active_sidebar_widget()
                if sw:
                    sw.focus()
                event.stop()
                return
            if (
                isinstance(focused, ListView)
                and focused.id
                and str(focused.id).startswith("sidebar_")
            ):
                self.query_one("#app_nav_list", ListView).focus()
                event.stop()
                return
            # From Status/Cluster/Stations views back to Sidebar
            if focused.id in [
                "view_status",
                "view_cluster",
                "stations-list",
                "stations-family-list",
            ]:
                self.query_one("#app_nav_list", ListView).focus()
                event.stop()
                return

        if isinstance(focused, ListView) and (
            focused.id == "app_nav_list"
            or (focused.id and str(focused.id).startswith("sidebar_"))
        ):
            if event.key == "j":
                focused.action_cursor_down()
                event.prevent_default()
                event.stop()
            elif event.key == "k":
                focused.action_cursor_up()
                event.prevent_default()
                event.stop()
            elif event.key == "l" or event.key == "enter":
                if focused.id == "sidebar_operations":
                    # For operations, ENTER focuses the detail area for parameter editing
                    try:
                        self.query_one("#view_operations").focus()
                    except Exception:
                        pass
                else:
                    focused.action_select_cursor()
                event.prevent_default()
                event.stop()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Handle selection in any of our ListViews."""
        if event.list_view.id == "app_nav_list":
            index = event.list_view.index
            categories = [
                "campaigns",
                "cluster",
                "status",
                "indexes",
                "queues",
                "operations",
                "stations",
            ]
            if index is not None and 0 <= index < len(categories):
                self.show_category(categories[index])
        elif event.list_view.id == "sidebar_operations":
            try:
                # Selection in sidebar just shifts focus to detail for editing
                self.query_one("#view_operations").focus()

                # If editable, jump straight into edit mode
                if self.active_op_id in [
                    "op_compile_to_call",
                    "op_rollout_discovery",
                    "op_purge_to_call",
                ]:
                    self.action_edit_op_params()
            except Exception:
                pass
        elif event.list_view.id == "sidebar_queues":
            try:
                q_detail = self.app.query_one("#queue_detail", QueueDetail)
                q_detail.focus()
            except Exception:
                pass
        elif event.list_view.id == "sidebar_indexes":
            try:
                idx_detail = self.app.query_one("#index_detail", IndexDetail)
                idx_detail.focus()
            except Exception:
                pass

    def show_category(self, category: str, focus: bool = True) -> None:
        """Exclusively switch the visible content and sidebars for a category."""
        from ..app import time_perf

        with time_perf(f"TUI: ApplicationView.show_category ({category})"):
            self.active_category = category

            # Map categories to their sidebar and content view IDs
            category_map: dict[str, dict[str, Optional[str]]] = {
                "campaigns": {
                    "sidebar": "sidebar_campaigns",
                    "view": "campaign-detail",
                },
                "cluster": {"sidebar": None, "view": "view_cluster"},
                "status": {"sidebar": None, "view": "view_status"},
                "indexes": {"sidebar": "sidebar_indexes", "view": "index_detail"},
                "queues": {"sidebar": "sidebar_queues", "view": "queue_detail"},
                "operations": {
                    "sidebar": "sidebar_operations",
                    "view": "view_operations",
                },
                "stations": {"sidebar": None, "view": "view_stations"},
            }

            target = category_map.get(category, {})
            target_sidebar_id = target.get("sidebar")
            target_view_id = target.get("view")

            # 1. Update Sidebars
            for sidebar in self.query(".sub-sidebar-list"):
                sidebar.styles.display = (
                    "block" if sidebar.id == target_sidebar_id else "none"
                )

            sub_nav = self.query_one("#app_sub_nav_container")
            if category in ["status", "cluster", "stations"]:
                sub_nav.styles.display = "none"
            else:
                sub_nav.styles.display = "block"

            recent_runs = self.query_one("#app_recent_runs")
            recent_runs.display = category != "stations"

            # 2. Update Content
            main_content = self.query_one("#app_main_content")
            for child in main_content.children:
                if child.id == "app_loading":
                    continue
                is_target = child.id == target_view_id
                child.display = is_target

            # 3. Category Specific UI Updates
            title_label = self.query_one("#sub_sidebar_title", Label)
            if category == "campaigns":
                title_label.update("[bold]Campaigns[/bold]")
                try:
                    sidebar = self.query_one("#sidebar_campaigns", ListView)
                    if sidebar.index is None and sidebar.children:
                        sidebar.index = 0
                except Exception:
                    pass
            elif category == "status":
                title_label.update("[bold]Environment[/bold]")
            elif category == "cluster":
                title_label.update("[bold]Cluster[/bold]")
            elif category == "indexes":
                title_label.update("[bold]Indexes[/bold]")
                try:
                    sidebar = self.query_one("#sidebar_indexes", ListView)
                    if sidebar.index is None and sidebar.children:
                        sidebar.index = 0
                    # Force detail update for initial selection
                    item = sidebar.highlighted_child
                    if item and item.id:
                        idx_id = str(item.id).replace("idx_", "")
                        self.app.query_one("#index_detail", IndexDetail).update_detail(
                            idx_id
                        )
                except Exception:
                    pass
            elif category == "operations":
                title_label.update("[bold]Operations[/bold]")
                try:
                    sidebar = self.query_one("#sidebar_operations", ListView)
                    if sidebar.index is None and sidebar.children:
                        sidebar.index = 1
                except Exception:
                    pass
            elif category == "queues":
                title_label.update("[bold]Queues[/bold]")
                try:
                    sidebar = self.query_one("#sidebar_queues", ListView)
                    if sidebar.index is None and sidebar.children:
                        sidebar.index = 0
                    # Force detail update for initial selection
                    item = sidebar.highlighted_child
                    if item and item.id:
                        q_id = str(item.id).replace("q_", "")
                        self.app.query_one("#queue_detail", QueueDetail).update_detail(
                            q_id
                        )
                except Exception:
                    pass
            elif category == "stations":
                title_label.update("[bold]Stations[/bold]")
                try:
                    sb = self.query_one("#view_stations", StationsBrowserView)
                    sb.reload_stations()
                except Exception:
                    pass

            def shift_focus() -> None:
                try:
                    if category == "stations":
                        sb = self.query_one("#view_stations", StationsBrowserView)
                        sb.action_focus_context()
                    elif category in ["status", "cluster"]:
                        cv = self.app.query_one(f"#{target_view_id}")
                        cv.focus()
                    else:
                        sw = self._get_active_sidebar_widget()
                        if sw:
                            sw.focus()
                except Exception:
                    pass

            app = cast("CocliApp", self.app)
            if focus:
                if app.services.sync_search:
                    shift_focus()
                else:
                    self.call_after_refresh(shift_focus)

    def update_recent_runs(self) -> None:
        from ..app import time_perf

        with time_perf("TUI: ApplicationView.update_recent_runs"):
            try:
                app = cast("CocliApp", self.app)
                runs_list = self.query_one("#recent_runs_list", ListView)

                # Simple optimization: only rebuild if the count has changed
                if (
                    len(runs_list.children) == len(app.process_runs)
                    and len(app.process_runs) > 0
                ):
                    return

                runs_list.clear()
                for run in reversed(app.process_runs[-15:]):
                    status_color = (
                        "green"
                        if run.status == "success"
                        else "yellow"
                        if run.status == "running"
                        else "red"
                    )
                    timestamp = run.start_time.strftime("%H:%M:%S")
                    label = f"[{status_color}]{run.title}[/] [dim]({timestamp})[/]"
                    runs_list.append(ListItem(Static(label)))
            except Exception as e:
                logger.error(f"Failed to update recent runs: {e}")

    def _apply_op_param_visibility(self, op_id: str) -> None:
        params_area = self.query_one("#op_params_area", Vertical)
        params_area.display = op_id in [
            "op_compile_to_call",
            "op_rollout_discovery",
            "op_purge_to_call",
        ]
        self.query_one("#op_name_container").display = (
            op_id == "op_rollout_discovery"
        )
        self.query_one("#op_limit_container").display = op_id in [
            "op_compile_to_call",
            "op_rollout_discovery",
        ]
        self.query_one("#op_purge_container").display = (
            op_id == "op_compile_to_call"
        )
        # Dry run defaults to True and is shown for every operation
        # that supports it - a destructive one (op_purge_to_call)
        # needs the same preview-first safety net as compile_to_call
        # (Mark, 2026-09-01: "Same for purge").
        self.query_one("#op_dry_run_container").display = op_id in [
            "op_compile_to_call",
            "op_purge_to_call",
        ]

    @on(ListView.Highlighted, "#sidebar_operations")
    @work(exclusive=True)
    async def handle_op_highlight(self, event: ListView.Highlighted) -> None:
        from ..app import time_perf

        if not event.item or not event.item.id:
            return

        op_id = str(event.item.id)
        self.active_op_id = op_id
        # Visibility depends only on op_id — apply before the debounce so a
        # highlight is not racing a 250ms sleep (TUI tests and fast key-repeat).
        self._apply_op_param_visibility(op_id)

        # Debounce
        app = cast("CocliApp", self.app)
        if not app.services.sync_search:
            await asyncio.sleep(0.25)

        with time_perf(f"TUI: handle_op_highlight ({op_id})"):
            op = await asyncio.to_thread(
                app.services.operation_service.get_details, op_id
            )
            if not op:
                return

            try:
                self.query_one("#op_title", Label).update(op.title)
                self.query_one("#op_description", Static).update(op.description)
                content_area = self.query_one("#op_content_area", Container)
                content_area.remove_children()
                self.query_one("#op_last_run", Label).update(
                    f"Last Run: {self.get_last_run_info(op_id)}"
                )
            except Exception as e:
                logger.error(f"Error updating op header: {e}")

    @on(ListView.Highlighted, "#sidebar_indexes")
    @work(exclusive=True)
    async def handle_index_highlight(self, event: ListView.Highlighted) -> None:
        from ..app import time_perf

        if not event.item or not event.item.id:
            return

        # Debounce
        app = cast("CocliApp", self.app)
        if not app.services.sync_search:
            await asyncio.sleep(0.25)

        index_id = str(event.item.id).replace("idx_", "")
        with time_perf(f"TUI: handle_index_highlight ({index_id})"):
            try:
                detail = self.app.query_one("#index_detail", IndexDetail)
                detail.update_detail(index_id)
            except Exception:
                pass

    @on(ListView.Selected, "#sidebar_indexes")
    def handle_index_selection(self, event: ListView.Selected) -> None:
        try:
            detail = self.app.query_one("#index_detail", IndexDetail)
            detail.focus()
        except Exception:
            pass

    @on(ListView.Highlighted, "#sidebar_queues")
    @work(exclusive=True)
    async def handle_queue_highlight(self, event: ListView.Highlighted) -> None:
        from ..app import time_perf

        if not event.item or not event.item.id:
            return

        # Debounce
        app = cast("CocliApp", self.app)
        if not app.services.sync_search:
            await asyncio.sleep(0.25)

        queue_id = str(event.item.id).replace("q_", "")
        logger.warning(f"handle_queue_highlight: queue_id={queue_id}")
        with time_perf(f"TUI: handle_queue_highlight ({queue_id})"):
            try:
                detail = self.app.query_one("#queue_detail", QueueDetail)
                detail.update_detail(queue_id)
            except Exception as e:
                logger.error(f"Error updating queue detail: {e}")

    @on(ListView.Selected, "#sidebar_queues")
    def handle_queue_selection(self, event: ListView.Selected) -> None:
        try:
            detail = self.app.query_one("#queue_detail", QueueDetail)
            detail.focus()
        except Exception:
            pass

    def action_edit_op_params(self) -> None:
        """Action to focus the operation parameters."""
        if self.active_op_id == "op_compile_to_call":
            try:
                self.query_one("#op_limit_input", Input).focus()
            except Exception:
                pass
        elif self.active_op_id == "op_rollout_discovery":
            try:
                self.query_one("#op_name_input", Input).focus()
            except Exception:
                pass
        elif self.active_op_id == "op_purge_to_call":
            try:
                self.query_one("#op_dry_run_checkbox", Checkbox).focus()
            except Exception:
                pass

    def action_view_full_log(self) -> None:
        if self.current_log_content:
            focused = self.app.focused
            if isinstance(focused, ListView) and focused.id == "sidebar_operations":
                item = focused.highlighted_child
                if item and item.id:
                    op_id = str(item.id)
                    app = cast("CocliApp", self.app)
                    op = app.services.operation_service.get_details(op_id)
                    self.app.push_screen(
                        LogViewerModal(
                            op.title if op else "Log", self.current_log_content
                        )
                    )

    def action_run_active_operation(self) -> None:
        """Standardized shortcut to run the operation currently highlighted in the sidebar.
        Works whether focus is in sidebar or content area.
        """
        if self.active_category == "operations":
            try:
                # Find the sidebar, even if not focused
                sidebar = self.query_one("#sidebar_operations", ListView)
                item = sidebar.highlighted_child
                if item and item.id:
                    self.run_operation(str(item.id))
            except Exception as e:
                logger.error(f"Failed to run active operation: {e}")

    def get_last_run_info(self, op_id: str) -> str:
        app = cast("CocliApp", self.app)
        runs = [
            r for r in app.process_runs if r.op_id == op_id and r.status == "success"
        ]
        if runs:
            return max(runs, key=lambda r: r.start_time).start_time.strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        return "Never"

    def log_callback(self, text: str) -> None:
        self.current_log_content += text
        try:
            preview = self.query_one("#op_log_preview", Static)
            lines = self.current_log_content.split("\n")
            preview.update("\n".join(lines[-10:]))
        except Exception:
            pass

    @work(exclusive=True, thread=True)
    async def run_operation(self, op_id: str) -> None:
        indicator = self.query_one("#op_status_indicator", Static)
        indicator.update("[bold yellow]Running...[/bold yellow]")
        self.current_log_content = ""
        app = cast("CocliApp", self.app)
        op = app.services.operation_service.get_details(op_id)
        if not op:
            return
        params: dict[str, Any] = {}
        if op_id == "op_compile_to_call":
            try:
                params["limit"] = int(
                    self.query_one("#op_limit_input", Input).value or 20
                )
            except ValueError:
                params["limit"] = 20
            params["purge"] = self.query_one(
                "#op_purge_checkbox", Checkbox
            ).value
            # Defaults to True (Mark, 2026-09-01: this app is too new to
            # expect users to know what an operation will do before running
            # it - the first run from this panel must always be a preview,
            # not a live write, until the user consciously unchecks it).
            params["dry_run"] = self.query_one(
                "#op_dry_run_checkbox", Checkbox
            ).value
        elif op_id == "op_rollout_discovery":
            try:
                params["batch_name"] = self.query_one("#op_name_input", Input).value
                params["limit"] = int(
                    self.query_one("#op_limit_input", Input).value or 50
                )
            except ValueError:
                params["limit"] = 50
        elif op_id == "op_purge_pending":
            # No special params needed for purge for now
            pass
        elif op_id == "op_purge_to_call":
            # Defaults to True, same reasoning as op_compile_to_call above -
            # this is a destructive, whole-queue delete.
            params["dry_run"] = self.query_one(
                "#op_dry_run_checkbox", Checkbox
            ).value

        from ..navigation import ProcessRun

        run_record = ProcessRun(op_id, op.title)
        app.process_runs.append(run_record)
        self.call_after_refresh(self.update_recent_runs)

        try:
            with capture_logs(self.log_callback):
                exec_result = await app.services.operation_service.execute(
                    op_id, log_callback=self.log_callback, params=params
                )
            run_record.status = "success"
            op_result = exec_result.get("result") or {}
            if op_result.get("dry_run"):
                indicator.update("[bold yellow]Previewed (dry run) - nothing written[/bold yellow]")
                if op_id == "op_purge_to_call":
                    message = (
                        f"{op.title}: would remove {op_result.get('would_purge', 0)} "
                        "pending tasks. Uncheck Dry run to actually apply."
                    )
                else:
                    message = (
                        f"{op.title}: would create {op_result.get('would_create_count', 0)}, "
                        f"update {op_result.get('would_update_count', 0)}, enqueue "
                        f"{op_result.get('would_enqueue_count', 0)} (skipped "
                        f"{op_result.get('skipped_already_pending', 0)} pending, "
                        f"{op_result.get('skipped_do_not_call', 0)} do-not-call). "
                        "Uncheck Dry run to actually apply."
                    )
                self.app.notify(message)
            else:
                indicator.update("[bold green]Success[/bold green]")
                self.app.notify(f"{op.title} Complete")
        except Exception as e:
            run_record.status = "failed"
            indicator.update("[bold red]Failed[/bold red]")
            self.app.notify(f"Error: {e}", severity="error")
        finally:
            run_record.end_time = datetime.now()
            self.call_after_refresh(self.update_recent_runs)
            self.call_after_refresh(
                lambda: self.app.query_one("#op_last_run", Label).update(
                    f"Last Run: {self.get_last_run_info(op_id)}"
                )
            )

    @on(CampaignSelection.CampaignSelected)
    async def handle_campaign_activation(
        self, message: CampaignSelection.CampaignSelected
    ) -> None:
        try:
            campaign_name = message.campaign_name
            app = cast("CocliApp", self.app)
            if hasattr(app, "services"):
                # 1. Activate in Core
                app.services.set_campaign(campaign_name)
                app.services.campaign_service.activate()

                # 2. Update Detail View
                campaign = await asyncio.to_thread(Campaign.load, campaign_name)
                detail = self.app.query_one("#campaign-detail", CampaignDetail)
                detail.update_detail(campaign)
                detail.focus()

                self.app.notify(f"Activated Campaign: {campaign_name}")
                self.post_message(self.CampaignActivated(campaign_name))
        except Exception as e:
            logger.error(f"Failed to activate campaign: {e}")
            try:
                detail = self.app.query_one("#campaign-detail", CampaignDetail)
                detail.display_error(
                    "Error Loading Campaign",
                    f"Invalid Campaign: {message.campaign_name}\n\n{_format_campaign_load_error(e)}",
                )
            except Exception:
                pass

    @on(CampaignSelection.CampaignHighlighted)
    @work(exclusive=True)
    async def handle_campaign_highlight(
        self, message: CampaignSelection.CampaignHighlighted
    ) -> None:
        from ..app import time_perf

        # Debounce to prevent rapid navigation stutter
        app = cast("CocliApp", self.app)
        if not app.services.sync_search:
            await asyncio.sleep(0.25)

        with time_perf(f"TUI: handle_campaign_highlight ({message.campaign_name})"):
            try:
                campaign = await asyncio.to_thread(Campaign.load, message.campaign_name)
                detail = self.app.query_one("#campaign-detail", CampaignDetail)
                detail.update_detail(campaign)
            except Exception as e:
                logger.error(f"Failed to load campaign {message.campaign_name}: {e}")
                try:
                    detail = self.app.query_one("#campaign-detail", CampaignDetail)
                    detail.display_error(
                        "Error Loading Campaign",
                        f"Invalid Campaign: {message.campaign_name}\n\n{_format_campaign_load_error(e)}",
                    )
                except Exception:
                    pass
