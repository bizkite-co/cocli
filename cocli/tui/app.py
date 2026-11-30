from __future__ import annotations

import asyncio
import inspect
import logging
import os
import shutil
import subprocess
import time
from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager
from datetime import datetime
from typing import (
    Any,
    Callable,
    Optional,
    cast,
)

from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.command import CommandPalette, DiscoveryHit, Hit, Provider
from textual.containers import Container, Horizontal
from textual.screen import ModalScreen
from textual.widgets import Footer, Input, Label, ListItem, ListView, Static, TextArea

from ..application.services import ServiceContainer
from ..core.config import (
    create_default_config_file,
    get_campaign_dir,
    is_campaign_overridden,
)
from ..utils.browser_manager import BrowserManager
from .breadcrumb import BreadcrumbProvider, format_locator
from .calling_palette import CallingPaletteEntry, calling_palette_entries
from .navigation import NavNode, ProcessRun
from .navigation_manager import NavigationStateManager
from .widgets.application_view import ApplicationView
from .widgets.campaign_selection import CampaignSelection
from .widgets.company_detail import CompanyDetail
from .widgets.company_list import CompanyList
from .widgets.company_preview import CompanyPreview
from .widgets.company_search import CompanySearchView
from .widgets.confirm_screen import ConfirmScreen
from .widgets.content_viewer_modal import ContentViewerModal
from .widgets.event_curation import EventCurationView
from .widgets.messages_view import MessagesView
from .widgets.people_search import PeopleSearchView
from .widgets.person_detail import PersonDetail
from .widgets.person_list import PersonList
from .widgets.status_view import StatusView
from .widgets.template_list import TemplateList

logger = logging.getLogger(__name__)

LEADER_KEY = "space"


def tui_debug_log(msg: str) -> None:
    """Direct-to-file logging for TUI events, bypasses framework config."""
    if os.environ.get("TUI_DEBUG", "").lower() not in ("1", "true", "yes"):
        return
    try:
        log_path = ".logs/tui_debug.log"
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat()} - {msg}\n")
            f.flush()
    except Exception:
        pass


@contextmanager
def time_perf(label: str) -> Generator[None, None, None]:
    start = time.perf_counter()
    yield
    end = time.perf_counter()
    tui_debug_log(f"PERF: {label} took {end - start:.4f}s")


class MenuBar(Horizontal):
    """A custom menu bar that highlights the active section."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.active_section: str = ""

    def compose(self) -> ComposeResult:
        from ..core.environment import Environment, get_environment

        env = get_environment()

        # Left-aligned items
        yield Label("Companies ( C)", id="menu-companies", classes="menu-item")
        yield Label("People ( P)", id="menu-people", classes="menu-item")
        yield Label("Messages ( M)", id="menu-messages", classes="menu-item")
        yield Label("Events ( E)", id="menu-events", classes="menu-item")
        yield Label("Admin ( A)", id="menu-admin", classes="menu-item")

        # Environment Indicator (Visible only if not PROD)
        if env != Environment.PROD:
            color = "bold yellow"
            yield Label(
                f"[{color}] {env.value.upper()} [/]",
                id="menu-environment",
                classes="menu-item",
            )

        # Spacer to push following items to the right
        yield Static("", id="menu-spacer")

        # Twilio Balance Warning (visible only when low)
        yield Label("", id="menu-balance", classes="menu-item")

        # Activity Indicator
        yield Label("", id="menu-activity", classes="menu-item")

        # Right-aligned Application item with placeholder (updated on mount)
        yield Label("Application ( A)", id="menu-application", classes="menu-item")

    def on_mount(self) -> None:
        """Update the campaign name label on mount to avoid blocking compose."""
        self.refresh_campaign()

    def set_balance_warning(self, msg: str) -> None:
        try:
            label = self.query_one("#menu-balance", Label)
            label.update(msg)
        except Exception:
            pass

    def set_activity(self, msg: str) -> None:
        try:
            label = self.query_one("#menu-activity", Label)
            if msg:
                label.update(f"[bold yellow] {msg}...[/bold yellow]")
            else:
                label.update("")
        except Exception:
            pass

    def set_active(self, section: str) -> None:
        for label in self.query(Label):
            label.remove_class("active-menu-item")

        target_id = f"menu-{section}"
        try:
            self.query_one(f"#{target_id}", Label).add_class("active-menu-item")
        except Exception:
            pass

    def refresh_campaign(self) -> None:
        """Updates the campaign name label in the menu bar."""
        app = cast("CocliApp", self.app)
        campaign_name = app.services.campaign_name or "[No Campaign]"

        # Add visual indicator if the campaign is overridden (from CLI or Environment)
        if is_campaign_overridden():
            display_text = f"[bold white on blue] {campaign_name} [/] ( A)"
        else:
            display_text = f"{campaign_name} ( A)"

        try:
            self.query_one("#menu-application", Label).update(display_text)
        except Exception:
            pass


class CreateTaskModal(ModalScreen[bool]):
    """A modal screen for creating a new task."""

    def compose(self) -> ComposeResult:
        yield Container(
            Label("Create New Task", id="modal-title"),
            Input(placeholder="Task Title", id="task-title"),
            Input(placeholder="Slug (optional)", id="task-slug"),
            Input(placeholder="Description (optional)", id="task-body"),
            Horizontal(
                Static("Create as DRAFT?"),
                Static("  "),
                Label("NO", id="draft-toggle"),
                id="draft-row",
            ),
            Horizontal(Static("Enter to Create, ESC to Cancel"), id="modal-footer"),
            id="create-task-modal",
        )

    def on_mount(self) -> None:
        self.is_draft = False
        self.query_one("#task-title").focus()

    def on_key(self, event: events.Key) -> None:
        if event.key == "escape":
            self.dismiss(False)
        elif event.key == "enter":
            self._create_task()
        elif event.key == "d" and not isinstance(self.focused, Input):
            self._toggle_draft()

    def _toggle_draft(self) -> None:
        self.is_draft = not self.is_draft
        label = self.query_one("#draft-toggle", Label)
        label.update("YES" if self.is_draft else "NO")
        label.styles.color = "yellow" if self.is_draft else "white"

    def _create_task(self) -> None:
        title = self.query_one("#task-title", Input).value
        if not title:
            self.app.notify("Task title is required", severity="error")
            return

        slug = self.query_one("#task-slug", Input).value
        body = self.query_one("#task-body", Input).value

        try:
            # We call the command logic directly.
            # Note: create_task uses typer.Exit so we might need to handle it
            # but for TUI we can just call the manager directly if needed.
            from ..core.tasks import TaskIndexManager
            from ..models.tasks import MissionTask, TaskStatus
            from ..utils.textual_utils import sanitize_id

            if not slug:
                slug = sanitize_id(title)

            manager = TaskIndexManager()
            if any(t.slug == slug for t in manager.tasks) or manager._is_task_completed(
                slug
            ):
                self.app.notify(f"Task '{slug}' already exists", severity="error")
                return

            status = TaskStatus.DRAFT if self.is_draft else TaskStatus.PENDING
            folder = "draft" if self.is_draft else "pending"

            # Use issues_root from manager to ensure consistency
            task_file = manager.issues_root / folder / f"{slug}.md"
            task_file.parent.mkdir(parents=True, exist_ok=True)
            task_file.write_text(f"# {title}\n\n{body or ''}", encoding="utf-8")

            new_task = MissionTask(slug=slug)
            new_task.title = title
            new_task.status = status
            manager.tasks.append(new_task)

            manager.save()

            self.app.notify(f"Task created: {slug}")
            self.dismiss(True)
        except Exception as e:
            self.app.notify(f"Error creating task: {e}", severity="error")


class CocliCommandProvider(Provider):
    """Provides Cocli-specific commands to the Textual Command Palette.

    Was pressed-but-empty until 2026-08-31: Textual's CommandPalette shows
    discover() results when it first opens (before you type anything) and
    only switches to search() once there's a query
    (textual/command.py: `hits = self.search(query) if query else
    self.discover()`). This provider only ever implemented search(), so
    Ctrl+P opened to a blank list every time - it worked fine, you just had
    to already know to start typing before anything appeared. There was
    also a whole second, never-wired-up copy of this machinery
    (get_commands/wrap_action/record_command/command_history) sitting
    alongside the real one (command_mru/update_command_mru/
    action_wrapper) - confirmed dead via grep (no caller besides each
    other) before deleting, not just unused-looking."""

    def _commands(self) -> list[tuple[str, Callable[[], Any], str]]:
        """The single source of command entries, MRU-sorted, shared by
        discover() (shown before typing) and search() (shown while
        typing) - the previous version hand-duplicated this list in both
        places and they'd already drifted (one had "Show Application",
        the other "Show Admin")."""
        app = cast("CocliApp", self.app)
        from ..core.environment import Environment, get_environment

        commands = [
            (
                "Show Companies",
                app.action_show_companies,
                "Switch to the companies search and list view.",
            ),
            ("Show People", app.action_show_people, "Switch to the people list view."),
            (
                "Show Messages",
                app.action_show_messages,
                "Switch to the email outreach operations view.",
            ),
            (
                "Show Events",
                app.action_show_events,
                "Switch to the community event curation view.",
            ),
            (
                "Show Admin",
                app.action_show_admin,
                "Switch to the system admin and campaign view.",
            ),
            (
                "Show Stations (Miller)",
                app.action_show_stations,
                "Inspect Queues, Indexes, WAL journals, and Frictionless schemas in Miller columns.",
            ),
            (
                "Copy Breadcrumb",
                app.action_copy_breadcrumb,
                "Copy the current navigation breadcrumb and data path to clipboard.",
            ),
            (
                "Focus Sidebar",
                app.action_focus_sidebar,
                "Focus the sidebar/template pane in the current view.",
            ),
            (
                "Focus Content",
                app.action_focus_content,
                "Focus the main content/list pane in the current view.",
            ),
            (
                "Create Task",
                self.action_create_task,
                "Create a new task in the mission queue.",
            ),
            ("Quit", app.action_quit, "Exit the application."),
        ]

        if get_environment() != Environment.PROD:
            commands.append(
                (
                    "Refresh DEV from PROD",
                    app.action_refresh_dev,
                    "Clones PROD data into the current DEV environment.",
                )
            )

        for entry in calling_palette_entries():
            commands.append(
                (entry.name, self._calling_palette_action(entry), entry.help)
            )

        # OperationService's registry (ApplicationView's Operations panel -
        # sync/scaling/maintenance/reporting jobs, including op_compile_to_call)
        # is a separate mechanism from these hand-picked navigation commands,
        # but it's exactly the kind of thing someone searching the palette for
        # "to-call" or "call" would expect to find (Mark, 2026-08-31) - it
        # wasn't here at all before. Navigates to the panel and highlights the
        # operation rather than running it blind: several ops take parameters
        # (op_compile_to_call's limit/purge) the palette has no UI to set.
        existing_names = {name for name, _, _ in commands}
        for op in app.services.operation_service.list_operations():
            if op.title in existing_names:
                continue
            commands.append(
                (op.title, self._go_to_operation_action(op.id), op.description)
            )

        def mru_score(cmd_name: str) -> int:
            if cmd_name in app.command_mru:
                return 100 - app.command_mru.index(cmd_name)
            return 0

        return sorted(commands, key=lambda c: (mru_score(c[0]), c[0]), reverse=True)

    def _calling_palette_action(self, entry: CallingPaletteEntry) -> Callable[[], Any]:
        """Run a `cocli calling` command after the palette finishes dismissing.

        Sync, balance, status, and inspection run on a worker and report the
        result. test-voice and test-sms ask first. Argument-taking commands
        open the CLI form instead of guessing a value."""

        def go() -> None:
            app = cast("CocliApp", self.app)

            def start() -> None:
                if entry.confirm:
                    app.push_screen(ConfirmScreen(entry.confirm), after_confirm)
                    return
                launch()

            def after_confirm(confirmed: bool | None) -> None:
                if confirmed:
                    launch()

            def launch() -> None:
                if entry.present == "usage":
                    app.push_screen(
                        ContentViewerModal(entry.name, entry.usage or "")
                    )
                    return
                app.notify(f"{entry.name}...")
                app.run_worker(worker())

            async def worker() -> None:
                from .calling_palette import execute_calling_command

                try:
                    result = await asyncio.to_thread(
                        execute_calling_command, entry.action_id
                    )
                except Exception as exc:
                    app.notify(f"{entry.name} failed: {exc}", severity="error")
                    return
                if entry.present == "viewer":
                    app.push_screen(ContentViewerModal(entry.name, result.text))
                    if result.severity != "information":
                        app.notify(result.text.split("\n", 1)[0], severity=result.severity)
                    return
                app.notify(result.text, severity=result.severity, timeout=10)

            app.call_after_refresh(start)

        return go

    def _go_to_operation_action(self, op_id: str) -> Callable[[], Any]:
        """Returns a no-arg callable (for _commands()'s uniform shape)
        that navigates to it when called - a small factory rather than a
        lambda capturing the loop variable directly, to avoid the classic
        late-binding bug (every lambda in the loop would otherwise close
        over the same final `op.id`)."""

        async def go() -> None:
            await self._go_to_operation(op_id)

        return go

    async def _go_to_operation(self, op_id: str) -> None:
        """Navigates to the Application view's Operations panel and
        highlights/focuses the given operation, so the user can review its
        parameters before running it (Enter, same as selecting it there
        directly) - not executed blindly from the palette.

        action_show_application() reuses an existing ApplicationView if one
        is already mounted (same "preserve state across screen switches"
        pattern action_show_companies() uses) - its active_category may
        already be on some other section (campaigns, cluster, ...) from
        earlier navigation, so #sidebar_operations may not even be the
        currently displayed sidebar. show_category("operations") is
        ApplicationView's own public method for switching + showing the
        right sidebar/content pair - reused here rather than partially
        reimplementing its display-switching side effects by hand."""
        app = cast("CocliApp", self.app)
        await app.action_show_application()

        def _select_and_focus() -> None:
            try:
                app_view = app.query_one(ApplicationView)
                app_view.show_category("operations", focus=False)
                list_view = app_view.query_one("#sidebar_operations", ListView)
                for index, item in enumerate(list_view.children):
                    if item.id == op_id:
                        list_view.index = index
                        list_view.focus()
                        break
            except Exception:
                pass

        # This whole action runs while the CommandPalette is still mid-
        # dismissal (called from its own hit-selection handling) - once it
        # finishes popping, Screen._on_screen_resume() runs the *base*
        # screen's own _update_auto_focus(), which stomps whatever we
        # focus here if we do it too early (confirmed via a pilot test:
        # calling .focus() synchronously here still left app_nav_list
        # focused). Deferring past that with call_after_refresh so we
        # apply our choice after Textual's own auto-focus has already run.
        app.call_after_refresh(_select_and_focus)

    async def discover(self) -> AsyncGenerator[DiscoveryHit, None]:
        """Shown immediately when the palette opens, before any typing."""
        for name, action, help_text in self._commands()[:5]:
            yield DiscoveryHit(
                name, self.action_wrapper(name, action), text=name, help=help_text
            )

    async def search(self, query: str) -> AsyncGenerator[Hit, None]:
        """Search for commands matching the query."""
        matcher = self.matcher(query)
        for name, action, help_text in self._commands():
            score = matcher.match(name)
            if score > 0:
                yield Hit(
                    score,
                    matcher.highlight(name),
                    self.action_wrapper(name, action),
                    help=help_text,
                )

    def action_wrapper(self, name: str, action: Callable[[], Any]) -> Callable[[], Any]:
        """Wraps an action to update MRU on execution."""

        async def wrapped() -> None:
            cast("CocliApp", self.app).update_command_mru(name)
            res = action()
            if asyncio.iscoroutine(res):
                await res

        return wrapped

    def action_create_task(self) -> None:
        """Action to show the create task modal."""
        self.app.push_screen(CreateTaskModal())


class CocliApp(App[None]):
    """A Textual app to manage cocli."""

    dark: bool = False
    CSS_PATH = "tui.css"

    # Command palette providers
    COMMANDS = {CocliCommandProvider}

    BINDINGS = [
        ("l", "select_item", "Select"),
        ("h", "navigate_up", "Back"),
        ("q", "quit", "Quit"),
        Binding("escape", "navigate_up", "Back", show=False),
        Binding("ctrl+c", "copy_text", "Copy", show=False),
        ("alt+s", "navigate_up", "Navigate Up"),
        Binding("meta+s", "navigate_up", "Navigate Up", show=False),
        Binding("[", "focus_sidebar", "Focus Sidebar", show=False),
        Binding("]", "focus_content", "Focus Content", show=False),
        ("t", "focus_templates", "Templates"),
        Binding("ctrl+p", "command_palette", "Commands", show=True),
        Binding("y", "open_campaign_yazi", "Yazi"),
        Binding("Y", "copy_breadcrumb", "Copy Path", show=True),
    ]

    leader_mode: bool = False
    leader_key_buffer: str = ""

    def compose(self) -> ComposeResult:
        """Create child widgets for the app."""
        yield MenuBar(id="menu_bar")
        yield Container(id="app_content")
        yield Footer()

    def __init__(
        self,
        services: Optional[ServiceContainer] = None,
        auto_show: bool = True,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        # textual_image queries the terminal (Sixel/Kitty DA escape sequences,
        # reading the reply off stdin) to pick its render backend, and it can
        # only do that *before* Textual claims the terminal - its own code
        # comment says so ("querying the terminal isn't possible anymore once
        # Textual is started"). We used to only import textual_image lazily,
        # inside CompanyDetail's screenshot widget, which is built well after
        # .run() has put the terminal in raw/alt-screen mode - so the query's
        # reply gets swallowed by Textual's input driver and it silently
        # falls back to low-resolution half-cell rendering, even on
        # terminals (confirmed here: the same one Yazi gets true Sixel/Kitty
        # graphics in) that do support real terminal graphics. Triggering the
        # import here, before super().__init__() does anything terminal-
        # related, lets the query actually complete.
        import textual_image.widget  # noqa: F401
        from textual_image.renderable import Image as _detected_image_backend

        tui_debug_log(
            f"textual_image backend detected: {_detected_image_backend.__module__}"
        )

        super().__init__(*args, **kwargs)
        self.services = services or ServiceContainer()
        self.auto_show = auto_show
        self.process_runs: list[ProcessRun] = []
        self.command_mru: list[str] = []
        self.nav_manager = NavigationStateManager(self)
        self.browser_manager = BrowserManager()
        self._return_to_messages_recent_calls = False
        self._return_to_messages_flag = False
        self._return_to_messages_section: Optional[str] = None
        self._return_to_company_slug: Optional[str] = None
        self.last_copied_breadcrumb: str = ""

        # Explicitly ensure the OperationService uses our shared services container
        # to prevent it from spawning its own ServiceContainer (which breaks mocks)
        if hasattr(self.services, "operation_service"):
            # Trigger lazy load if it's a property, but ensure it's synced
            _ = self.services.operation_service
        self.nav_tree: dict[type[Any], NavNode] = {
            # --- Companies Branch ---
            CompanyDetail: NavNode(
                widget_class=CompanyDetail,
                parent_action="action_show_companies",
                root_widget=CompanyList,
                model_type="companies",
            ),
            CompanyList: NavNode(
                widget_class=CompanyList,
                parent_action="action_focus_templates",
                root_widget=CompanySearchView,
                model_type="companies",
            ),
            CompanySearchView: NavNode(
                widget_class=CompanySearchView,
                model_type="companies",
                is_branch_root=True,
            ),
            # --- People Branch ---
            PersonDetail: NavNode(
                widget_class=PersonDetail,
                parent_action="action_show_people",
                root_widget=PeopleSearchView,
                model_type="people",
            ),
            PeopleSearchView: NavNode(
                widget_class=PeopleSearchView, model_type="people", is_branch_root=True
            ),
            PersonList: NavNode(
                widget_class=PersonList, model_type="people", is_branch_root=True
            ),
            # --- Admin Branch ---
            StatusView: NavNode(
                widget_class=StatusView,
                parent_action="action_show_admin",
                root_widget=ApplicationView,
            ),
            CampaignSelection: NavNode(
                widget_class=CampaignSelection,
                parent_action="action_show_admin",
                root_widget=ApplicationView,
            ),
            ApplicationView: NavNode(widget_class=ApplicationView, is_branch_root=True),
            # --- Messages Branch ---
            MessagesView: NavNode(widget_class=MessagesView, is_branch_root=True),
            # --- Events Branch ---
            EventCurationView: NavNode(
                widget_class=EventCurationView, is_branch_root=True
            ),
        }

    def _start_pi_sync_background(self) -> None:
        """
        Check if PI sync is needed and run it in a background thread.
        This is non-blocking and updates the timestamp on completion.
        """
        import os

        # Skip auto-sync if environment variable is set
        if os.environ.get("COCLI_SKIP_AUTO_SYNC", "").lower() in ("1", "true", "yes"):
            tui_debug_log("APP: Skipping PI sync (COCLI_SKIP_AUTO_SYNC=1)")
            return

        import logging
        import threading

        from cocli.core.sync_tracker import SyncTracker

        from ..core.config import get_campaign

        logger = logging.getLogger(__name__)
        campaign = get_campaign()

        if not campaign:
            return

        tracker = SyncTracker(campaign)
        if not tracker.needs_sync():
            tui_debug_log(f"APP: PI sync not needed for {campaign}")
            return

        def _run_sync() -> None:
            try:
                from cocli.application.pi_sync_service import PiSyncService

                service = PiSyncService(campaign)
                service.sync_all_nodes(blocking=True)
                summary = service.get_summary()

                if summary["failed"] == 0:
                    tracker.update_last_sync()
                    logger.info(
                        f"PI sync completed: {summary['total_files_synced']} files synced"
                    )
                else:
                    logger.warning(
                        f"PI sync completed with {summary['failed']} failures"
                    )
            except Exception as e:
                logger.error(f"PI sync failed: {e}")

        thread = threading.Thread(target=_run_sync, daemon=True)
        thread.start()
        tui_debug_log(f"APP: Started background PI sync for campaign: {campaign}")

    def _start_balance_check_background(self) -> None:
        """Check Twilio balance in a background thread if Twilio provider is configured."""
        import threading

        from ..core.config import get_campaign
        from ..utils.calling_provider import (
            TwilioBridgeCallingProvider,
            get_calling_provider,
        )

        def _check_balance() -> None:
            try:
                provider = get_calling_provider(get_campaign())
                if (
                    isinstance(provider, TwilioBridgeCallingProvider)
                    and provider.is_configured()
                ):
                    is_low, bal, curr = provider.is_low_balance()
                    if is_low and bal is not None:
                        c = curr or "USD"
                        msg = f"[bold yellow]⚠️ Twilio: ${bal:.2f}[/bold yellow]"
                        self.call_from_thread(self._set_menu_balance_warning, msg)
                        self.call_from_thread(
                            self.notify,
                            f"⚠️ Low Twilio Balance: ${bal:.2f} {c} (Threshold: ${provider.low_balance_threshold:.2f})",
                            severity="warning",
                            timeout=8,
                        )
            except Exception as e:
                tui_debug_log(f"APP: Twilio balance check failed: {e}")

        thread = threading.Thread(target=_check_balance, daemon=True)
        thread.start()

    def _set_menu_balance_warning(self, text: str) -> None:
        if hasattr(self, "menu_bar") and self.menu_bar:
            self.menu_bar.set_balance_warning(text)

    async def on_mount(self) -> None:
        with time_perf("APP: on_mount"):
            tui_debug_log("--- APP START ---")
            self.main_content = self.query_one("#app_content", Container)
            self.menu_bar = self.query_one(MenuBar)

            with time_perf("APP: create_default_config_file"):
                create_default_config_file()

            if os.environ.get("COCLI_ENV") != "test":
                # Start the Gossip Bridge in background (non-blocking)
                import threading

                from ..core.gossip_bridge import bridge

                def start_bridge() -> None:
                    try:
                        if bridge:
                            bridge.start()
                            tui_debug_log("APP: Gossip Bridge started.")
                    except Exception as e:
                        tui_debug_log(f"APP: Gossip Bridge failed to start: {e}")

                bridge_thread = threading.Thread(target=start_bridge, daemon=True)
                bridge_thread.start()

                # Start PI sync check in background (non-blocking)
                self._start_pi_sync_background()

                # Check Twilio balance in background if configured (non-blocking)
                self._start_balance_check_background()

            if self.auto_show:
                await self.action_show_companies()

    async def on_unmount(self) -> None:
        """Handle cleanup on application exit."""
        if os.environ.get("COCLI_ENV") == "test":
            return
        from ..core.gossip_bridge import bridge

        if bridge:
            try:
                self.notify("Stopping Gossip Bridge...", timeout=2)
                with time_perf("APP: bridge.stop()"):
                    bridge.stop()
                tui_debug_log("APP: Gossip Bridge stopped.")
            except Exception as e:
                tui_debug_log(f"APP: Gossip Bridge failed to stop: {e}")

    def action_open_campaign_yazi(self) -> None:
        """Suspend the TUI and open yazi - context-aware (2026-09-16, was
        two separate keys: campaign-root ``y`` here and a company-specific
        ``e`` in CompanyDetail, which looked like accidental duplicates but
        actually targeted different folders on purpose. Consolidated into
        one key that opens whichever folder is more specific to the
        current view, rather than keeping a second binding around just to
        reach the company folder).

        Opens the visible PersonDetail's person directory, else the visible
        CompanyDetail's company folder, else the campaign root.
        """
        from ..core.paths import paths
        from .widgets.company_detail import CompanyDetail
        from .widgets.person_detail import PersonDetail

        person: Optional[PersonDetail] = None
        for person_widget in self.query(PersonDetail):
            if person_widget.display and person_widget.visible:
                person = person_widget
                break

        detail: Optional[CompanyDetail] = None
        if person is None:
            for company_widget in self.query(CompanyDetail):
                if company_widget.display and company_widget.visible:
                    detail = company_widget
                    break

        if person is not None:
            slug = person.person_slug
            folder = paths.people.entry(slug).path if slug else None
            if folder is None or not folder.is_dir():
                self.notify(f"Person folder not found: {slug}", severity="error")
                return
        elif detail is not None:
            slug = detail.company_data["company"].get("slug")
            folder = paths.companies.entry(slug).path if slug else None
            if folder is None or not folder.is_dir():
                self.notify(f"Company folder not found: {slug}", severity="error")
                return
        else:
            name = self.services.campaign_name
            if not name:
                self.notify("No campaign selected", severity="error")
                return
            folder = get_campaign_dir(name)
            if folder is None or not folder.is_dir():
                self.notify(f"Campaign directory not found: {name}", severity="error")
                return

        browser = shutil.which("yazi")
        if not browser:
            self.notify("yazi not found on PATH", severity="error")
            return
        try:
            with self.suspend():
                subprocess.run([browser, str(folder)], check=False)
            self.refresh()
            time.sleep(0.1)
        except Exception as e:
            logger.error("Yazi session failed: %s", e)
            self.notify(f"Yazi failed: {e}", severity="error")
            return

        if detail is not None:
            detail.refresh_notes_data()
            detail.refresh_meetings_data()
        elif person is not None:
            person.reload()

    def action_focus_sidebar(self) -> None:
        """Focus the sidebar in views that have one (like ApplicationView)."""
        for widget in self.query(ApplicationView):
            if widget.visible:
                widget.action_focus_sidebar()
                return

    def action_focus_content(self) -> None:
        """Focus the main content area."""
        for widget in self.query(ApplicationView):
            if widget.visible:
                widget.action_focus_content()
                return

    # Keys allowed to bubble and trigger shortcuts even when typing
    INPUT_CONTROL_KEYS = {
        "tab",
        "backtab",
        "enter",
        "escape",
        "ctrl+c",
        "alt+s",
        "meta+s",
        "f1",
        "f2",
        "f3",
        "f4",
        "f5",
        "f6",
        "f7",
        "f8",
        "f9",
        "f10",
        "f11",
        "f12",
    }

    async def on_key(self, event: events.Key) -> None:
        # 0. CRITICAL Protection: If an Input is focused, do NOT intercept shortcuts
        # or Leader mode unless they are explicit control keys.
        if isinstance(self.focused, Input):
            if event.key not in self.INPUT_CONTROL_KEYS:
                # This is a typing character (including 'space').
                # Let it bubble to the Input widget by NOT calling event.stop()
                # but we must also NOT handle it as a shortcut.
                return

        # 0.5 alt+s/meta+s are meant to be a universal escape alias
        # throughout this app (several widgets - CompanyDetail,
        # PersonDetail - explicitly group them with "escape" in their own
        # key handling), but Textual's own built-in CommandPalette has no
        # idea about that convention and doesn't bind them itself - a
        # pushed Screen doesn't forward unmatched keys up to the App's own
        # alt+s BINDING (action_navigate_up), so without this the palette
        # just silently ate the keypress and stayed open (confirmed via a
        # pilot test, 2026-08-31). CommandPalette is a ModalScreen
        # (SystemModalScreen -> ModalScreen), whose plain "escape" binding
        # ultimately calls .dismiss() - calling it directly here reuses
        # that same close path instead of guessing at a private API.
        if event.key in ("alt+s", "meta+s") and isinstance(self.screen, ModalScreen):
            event.stop()
            event.prevent_default()

            # Vim-ish convention (Mark, 2026-09-16): alt+s while typing in
            # a TextArea means "exit INSERT mode" - i.e. stop capturing
            # keys as text - not "leave this screen". There's no real
            # INSERT/NORMAL state machine backing these TextAreas, so the
            # closest honest equivalent is moving focus off the TextArea;
            # the modal-cancel behavior below must never fire while a
            # TextArea has focus, on any screen, or a document full of
            # real notes is one keypress from being discarded again (the
            # 2026-09-16 Jimmy Jean incident this was already fixed for
            # once - that fix made the discard *confirmed*, not *absent*,
            # which still isn't what "exit insert mode" means).
            if isinstance(self.focused, TextArea):
                self.screen.focus_next()
                return

            from .widgets.confirm_screen import ConfirmScreen

            if isinstance(self.screen, ConfirmScreen):
                self.screen.dismiss(False)
            elif isinstance(self.screen, CommandPalette):
                self.screen.dismiss()
            elif hasattr(self.screen, "action_cancel"):
                # Data-entry modals (CallLogModal, EmailComposeModal) define
                # this to confirm before discarding unsaved content - a
                # blind dismiss(None) here silently threw away real call
                # notes (2026-09-16). Route through it instead of assuming
                # every other ModalScreen is safe to just close.
                result = self.screen.action_cancel()
                if inspect.isawaitable(result):
                    await result
            else:
                self.screen.dismiss(None)
            return

        # 1. HIGH PRIORITY: Leader mode must intercept keys before anyone else
        if event.key == LEADER_KEY:
            self.leader_mode = True
            self.leader_key_buffer = LEADER_KEY
            tui_debug_log(f"APP: Leader mode active (key={event.key})")
            event.stop()
            event.prevent_default()
            return

        if self.leader_mode:
            self.leader_key_buffer += event.key
            tui_debug_log(f"APP: Leader buffer: {self.leader_key_buffer}")

            if self.leader_key_buffer == LEADER_KEY + "c":
                await self.action_show_companies()
            elif self.leader_key_buffer == LEADER_KEY + "p":
                await self.action_show_people()
            elif self.leader_key_buffer == LEADER_KEY + "m":
                await self.action_show_messages()
            elif self.leader_key_buffer == LEADER_KEY + "e":
                await self.action_show_events()
            elif self.leader_key_buffer == LEADER_KEY + "a":
                await self.action_show_admin()
            elif self.leader_key_buffer == LEADER_KEY + "s":
                await self.action_show_stations()
            elif self.leader_key_buffer == LEADER_KEY + "y":
                self.action_copy_breadcrumb()

            self.reset_leader_mode()
            event.stop()
            event.prevent_default()
            return

        tui_debug_log(
            f"APP: on_key: {event.key} (focused={self.focused.__class__.__name__ if self.focused else 'None'})"
        )

    def reset_leader_mode(self) -> None:
        self.leader_mode = False
        self.leader_key_buffer = ""

    def check_action(
        self, action: str, parameters: tuple[object, ...]
    ) -> bool | None:
        if action in ("copy_breadcrumb", "open_campaign_yazi") and isinstance(
            self.focused, (Input, TextArea)
        ):
            return False
        return True

    def resolve_current_breadcrumb(self) -> str:
        """Resolve the innermost active ``BreadcrumbProvider`` locator."""
        node: Any = self.focused
        while node is not None:
            if (
                isinstance(node, BreadcrumbProvider)
                and getattr(node, "display", True)
                and getattr(node, "visible", True)
            ):
                return node.get_breadcrumb_locator()
            node = getattr(node, "parent", None)

        try:
            content = self.query_one("#app_content", Container)
            for child in reversed(list(content.children)):
                if (
                    isinstance(child, BreadcrumbProvider)
                    and child.display
                    and child.visible
                ):
                    return child.get_breadcrumb_locator()
        except Exception:
            pass

        from ..core.paths import paths

        campaign = self.services.campaign_name
        if campaign:
            return format_locator(
                ["cocli", campaign],
                paths.campaign(campaign).path,
                is_dir_hint=True,
            )
        return format_locator(["cocli"], paths.root, is_dir_hint=True)

    def action_copy_breadcrumb(self) -> None:
        """Copy the current navigation breadcrumb + relative data path to clipboard."""
        locator = self.resolve_current_breadcrumb()
        self.last_copied_breadcrumb = locator
        self.copy_to_clipboard(locator)
        self.notify(f"Copied: {locator}", timeout=5)

    def copy_to_clipboard(self, text: str) -> None:
        super().copy_to_clipboard(text)
        from ..utils.open_url import copy_to_windows_clipboard, is_wsl

        if is_wsl():
            copy_to_windows_clipboard(text)

    def _selected_text_for_copy(self) -> str:
        selection = self.screen.get_selected_text()
        if selection:
            return selection
        focused = self.focused
        selected = getattr(focused, "selected_text", None)
        return str(selected) if selected else ""

    def action_copy_text(self) -> None:
        """Copy mouse-selected (or TextArea-selected) text."""
        selection = self._selected_text_for_copy()
        if not selection:
            self.notify(
                "Nothing selected — drag to highlight, then two-finger tap (or Ctrl+C)",
                severity="warning",
            )
            return
        self.copy_to_clipboard(selection)
        self.notify("Copied")

    def on_mouse_up(self, event: events.MouseUp) -> None:
        """Two-finger tap is a right-click in Windows Terminal.

        Textual enables mouse tracking, so that tap is delivered here instead
        of WT's native 'right-click copies the selection'. Copy whatever
        Textual currently has highlighted. Shift+drag still uses WT's own
        selection (Microsoft: hold Shift to bypass mouse mode).
        """
        if event.button != 3:
            return
        selection = self._selected_text_for_copy()
        if not selection:
            return
        self.copy_to_clipboard(selection)
        self.notify("Copied")
        event.stop()

    def action_navigate_up(self) -> None:
        """
        Unifies all 'Up' navigation.
        Handles Drill-Down exit (Leaf -> Root) and List Reset (Root -> Focus List).
        """
        tui_debug_log("APP: action_navigate_up triggered")

        if self._return_to_company_slug:
            target_comp_slug = self._return_to_company_slug
            self._return_to_company_slug = None
            self._restore_or_open_company_from_person(target_comp_slug)
            return

        if self._return_to_messages_flag or self._return_to_messages_recent_calls:
            self._return_to_messages_recent_calls = False
            self._return_to_messages_flag = False
            self.run_worker(self._return_to_messages())
            return

        target_node = self._get_active_nav_node()

        if not target_node:
            tui_debug_log("APP: No active nav node detected, defaulting to companies")
            self.run_worker(self.action_show_companies())
            return

        tui_debug_log(f"APP: Target node: {target_node.widget_class.__name__}")

        if target_node.parent_action:
            tui_debug_log(f"APP: Scheduling parent action: {target_node.parent_action}")

            p_action = target_node.parent_action
            r_widget_class = target_node.root_widget
            w_class = target_node.widget_class

            def do_nav_up() -> None:
                if hasattr(self, p_action):
                    attr = getattr(self, p_action)
                    if asyncio.iscoroutinefunction(attr):
                        self.run_worker(attr())
                    else:
                        attr()
                else:
                    try:
                        w = self.query_one(w_class)
                        if hasattr(w, p_action):
                            getattr(w, p_action)()
                    except Exception:
                        pass

                # Use local capture to ensure target_node isn't None in closure
                if r_widget_class:
                    # Skip auto-reset if returning from a detail view to preserve search state
                    is_detail = any(
                        leaf in w_class.__name__.lower() for leaf in ["detail", "modal"]
                    )
                    if not is_detail:
                        tui_debug_log(
                            f"APP: Resetting view for {r_widget_class.__name__}"
                        )
                        try:
                            target = self.query_one(r_widget_class)
                            if hasattr(target, "action_reset_view"):
                                target.action_reset_view()
                            elif hasattr(target, "action_focus_sidebar"):
                                target.action_focus_sidebar()
                            elif hasattr(
                                target, "action_focus_template"
                            ):  # For SearchView
                                target.action_focus_template()
                        except Exception as e:
                            tui_debug_log(f"APP: Failed to reset root: {e}")

            self.call_later(do_nav_up)
        else:
            # Already at branch root, just reset view/focus list/sidebar
            try:
                widget = self.query_one(target_node.widget_class)
                tui_debug_log(
                    f"APP: Already at root {target_node.widget_class.__name__}, resetting view"
                )

                # SPECIAL CASE: CompanySearchView. Navigate Up should focus Templates if we are in Search
                if isinstance(widget, CompanySearchView):
                    tui_debug_log("APP: Focus Templates in CompanySearchView")
                    widget.action_reset_view()
                elif hasattr(widget, "action_reset_view"):
                    widget.action_reset_view()
                elif hasattr(widget, "action_focus_sidebar"):
                    widget.action_focus_sidebar()
            except Exception as e:
                tui_debug_log(f"APP: Failed to reset view at root: {e}")

    def _get_active_nav_node(self) -> Optional[NavNode]:
        """Finds the most specific active navigation node currently visible."""
        tui_debug_log("APP: _get_active_nav_node starting search")
        # 1. Detail Views (Leaf nodes) have priority
        for widget_class, node in self.nav_tree.items():
            if node.parent_action:
                try:
                    widgets = list(self.query(widget_class))
                    for w in widgets:
                        # display=False keeps CSS visibility, so a hidden
                        # list that still holds focus must not count as the
                        # screen the user is looking at.
                        if w.display and w.visible and w.has_focus_within:
                            tui_debug_log(
                                f"APP: Found active leaf: {widget_class.__name__}"
                            )
                            return node
                except Exception as e:
                    tui_debug_log(f"APP: Error querying {widget_class.__name__}: {e}")
                    continue

        # 2. List Views (Branch nodes)
        for widget_class, node in self.nav_tree.items():
            if not node.parent_action:
                try:
                    widgets = list(self.query(widget_class))
                    for w in widgets:
                        # display=False keeps CSS visibility, so a hidden
                        # list that still holds focus must not count as the
                        # screen the user is looking at.
                        if w.display and w.visible and w.has_focus_within:
                            tui_debug_log(
                                f"APP: Found active root: {widget_class.__name__}"
                            )
                            return node
                except Exception as e:
                    tui_debug_log(
                        f"APP: Error querying root {widget_class.__name__}: {e}"
                    )
                    continue

        tui_debug_log("APP: No active nav node detected")
        return None

    def on_person_list_person_selected(
        self, message: PersonList.PersonSelected
    ) -> None:
        self.open_person_detail(message.person_slug)

    def open_person_detail(
        self,
        person_slug: str,
        *,
        return_to_company_slug: Optional[str] = None,
    ) -> None:
        """Open the 3-column Miller PersonDetail workspace for person_slug.

        When navigated from CompanyDetail -> Contacts, preserves the mounted
        CompanyDetail (hidden) so pressing 'h' / Esc returns cleanly to the
        exact Contact row without losing state.
        """
        content = self.query_one("#app_content")
        try:
            self.query_one(MenuBar).set_active("people")
        except Exception:
            pass

        self.set_focus(None)
        for child in list(content.children):
            if return_to_company_slug and isinstance(child, CompanyDetail):
                child.display = False
            elif isinstance(
                child, (CompanySearchView, PeopleSearchView, PersonList, ApplicationView)
            ):
                child.display = False
            else:
                child.remove()

        self._return_to_company_slug = return_to_company_slug
        detail = PersonDetail(person_slug=person_slug)
        content.mount(detail)
        detail.focus()
        self.call_after_refresh(detail.action_focus_timeline)

    def _restore_or_open_company_from_person(self, company_slug: str) -> None:
        content = self.query_one("#app_content")
        try:
            self.query_one(MenuBar).set_active("companies")
        except Exception:
            pass

        existing_detail: Optional[CompanyDetail] = None
        for child in list(content.children):
            if isinstance(child, PersonDetail):
                child.remove()
            elif isinstance(child, CompanyDetail) and (
                child.company_data.get("company", {}).get("slug") == company_slug
            ):
                existing_detail = child

        if existing_detail is not None:
            from ..application.company_service import list_known_contacts

            existing_detail.display = True
            cursor_row = existing_detail.contacts_table.cursor_row
            existing_detail.company_data["contacts"] = list_known_contacts(company_slug)
            existing_detail._refresh_contacts_table()
            existing_detail.refresh_activity_data()
            if isinstance(cursor_row, int):
                existing_detail.contacts_table.move_cursor(row=cursor_row)
            existing_detail.contacts_table.focus()
            return

        self.open_company_detail(company_slug)

    def on_company_list_company_selected(
        self, message: CompanyList.CompanySelected
    ) -> None:
        self.open_company_detail(message.company_slug)

    async def _return_to_messages(self) -> None:
        await self.action_show_messages()
        mv = self.query_one(MessagesView)
        mv.display = True
        if self._return_to_messages_section:
            section = self._return_to_messages_section
            self._return_to_messages_section = None
            await mv.show_section(section, focus=True)
        else:
            mv.action_focus_current_section()

    async def _return_to_recent_calls(self) -> None:
        await self._return_to_messages()

    def open_company_detail(
        self,
        company_slug: str,
        *,
        return_to_messages: bool = False,
        return_to_messages_section: Optional[str] = None,
        return_to_messages_recent_calls: bool = False,
    ) -> None:
        """Navigate to a company's detail view by slug - the same
        auto-materialize-on-demand path CompanyList.CompanySelected uses,
        callable directly from anywhere else in the TUI that only has a
        company_slug on hand (e.g. the Tracking pane's send-log entries)."""
        if return_to_messages_recent_calls:
            return_to_messages = True
            if return_to_messages_section is None:
                return_to_messages_section = "recent-messages"

        try:
            company_data = self.services.get_company_details(company_slug)
            if not company_data:
                from ..core.paths import paths

                existing = paths.companies.entry(company_slug)
                if existing.exists():
                    # The directory is already a company. A search-row stub
                    # must not replace _index.md when the load failed
                    # (blank journal callback_at did this on 2026-10-20).
                    logger.warning(
                        "Company directory exists but did not load: slug=%s",
                        company_slug,
                    )
                    self.notify(
                        f"'{company_slug}' is on disk but could not be loaded.",
                        severity="warning",
                    )
                    self.bell()
                    return

                # A lead in "All leads" or search results may originate from raw prospects
                # data (google_maps_prospects checkpoint) before being materialized to disk.
                # Auto-materialize the company directory on demand so the user can open it.
                match_item = None
                search_views = list(self.query(CompanySearchView))
                if search_views:
                    c_list = search_views[0].company_list
                    match_item = next(
                        (i for i in c_list.filtered_fz_items if i.slug == company_slug),
                        None,
                    )
                if not match_item and hasattr(self.services, "fuzzy_search"):
                    try:
                        results = self.services.fuzzy_search(company_slug)
                        match_item = next(
                            (i for i in results if i.slug == company_slug),
                            None,
                        )
                    except Exception:
                        match_item = None

                if match_item:
                    temp_list = CompanyList()
                    company_obj = temp_list._preview_company(match_item)
                    if company_obj:
                        company_obj.save()
                        logger.info(
                            f"Auto-materialized prospect directory for slug={company_slug!r}"
                        )
                        company_data = self.services.get_company_details(company_slug)

            if company_data:
                content = self.query_one("#app_content")
                # Hide Branch Roots, Remove Details
                self._return_to_company_slug = None
                for child in content.children:
                    if (
                        isinstance(child, MessagesView)
                        and (return_to_messages or return_to_messages_recent_calls)
                    ) or isinstance(
                        child,
                        (CompanySearchView, PeopleSearchView, PersonList, ApplicationView),
                    ):
                        child.display = False
                    else:
                        child.remove()

                company_detail = CompanyDetail(company_data)
                content.mount(company_detail)
                company_detail.styles.display = "block"
                self._return_to_messages_flag = return_to_messages
                self._return_to_messages_section = return_to_messages_section
                self._return_to_messages_recent_calls = return_to_messages_recent_calls
            else:
                # A "lead" shown in the list can come from raw prospects
                # data (google_maps_prospects checkpoint) that was never
                # materialized into a companies/<slug>/ directory -
                # get_company_details_for_view() requires that directory
                # to exist and returns None otherwise. The preview pane
                # doesn't hit this (it renders straight from the search
                # result, no filesystem lookup), so a lead can preview
                # fine and still fail to open - confirmed ~47% of "All
                # Leads" results for roadmap have no directory at all
                # (Mark, 2026-08-31). This used to be a silent
                # self.bell() with zero logging, indistinguishable from
                # any other failure - now at least visible and diagnosable.
                logger.warning(
                    f"No company directory for slug={company_slug!r} - "
                    "likely a discovered prospect never materialized as a company"
                )
                self.notify(
                    f"'{company_slug}' hasn't been imported as a company yet.",
                    severity="warning",
                )
                self.bell()
        except Exception as e:
            logger.error(
                f"Failed to open company detail for slug={company_slug!r}: {e}",
                exc_info=True,
            )
            self.notify(f"Failed to open company: {e}", severity="error")
            self.bell()

    def update_command_mru(self, name: str) -> None:
        """Updates the most recently used command list."""
        if name in self.command_mru:
            self.command_mru.remove(name)
        self.command_mru.insert(0, name)
        self.command_mru = self.command_mru[:5]

    async def action_show_companies(self) -> None:
        """Show the company list view."""
        with time_perf("APP: action_show_companies"):
            try:
                menu_bar = self.query_one(MenuBar)
                menu_bar.set_activity("Switching")
                menu_bar.set_active("companies")
            except Exception:
                pass

            content = self.main_content
            search_view = None

            # 1. Find or Hide children
            self._return_to_company_slug = None
            for child in content.children:
                if isinstance(child, CompanySearchView):
                    search_view = child
                    child.display = True
                elif isinstance(
                    child, (PeopleSearchView, PersonList, ApplicationView)
                ):
                    child.display = False
                else:
                    child.remove()  # Remove detail views

            if search_view:
                # Restore focus to company list instead of template list to preserve flow
                search_view.company_list.query_one(ListView).focus()
                self.menu_bar.set_activity("")
                return

            # 2. Create fresh if not found (initial startup)
            template_list = TemplateList(
                id="search-templates-pane", classes="search-pane"
            )
            company_list = CompanyList(
                id="search-companies-pane", classes="search-pane"
            )
            company_preview = CompanyPreview(
                Static("Select a company to see details."),
                id="search-preview-pane",
                classes="search-pane",
            )

            search_view = CompanySearchView(
                template_list=template_list,
                company_list=company_list,
                company_preview=company_preview,
            )

            with time_perf("APP: mount(CompanySearchView)"):
                await self.main_content.mount(search_view)

            # Start the search
            if self.services.sync_search:
                await company_list.perform_search("")
            else:
                self.run_worker(company_list.perform_search(""))

            # Focus the template list after initial paint
            def focus_templates() -> None:
                try:
                    if search_view.is_mounted:
                        template_list.focus_list()
                except Exception:
                    pass
                self.menu_bar.set_activity("")

            self.call_after_refresh(focus_templates)

    def action_focus_templates(self) -> None:
        """Focus the template list in search view."""
        for search_view in self.query(CompanySearchView):
            if search_view.visible:
                search_view.action_focus_template()
                return

    async def action_show_people(self) -> None:
        """Show the 3-column Miller People workspace (Context | Focus | Content)."""
        with time_perf("APP: action_show_people"):
            try:
                menu_bar = self.query_one(MenuBar)
                menu_bar.set_activity("Switching")
                menu_bar.set_active("people")
            except Exception:
                pass

            self._return_to_company_slug = None
            content = self.main_content
            people_view: Optional[PeopleSearchView] = None

            for child in content.children:
                if isinstance(child, PeopleSearchView):
                    people_view = child
                    child.display = True
                elif isinstance(child, (CompanySearchView, ApplicationView)):
                    child.display = False
                else:
                    child.remove()

            if people_view:
                people_view.action_focus_people()
                self.menu_bar.set_activity("")
                return

            people_view = PeopleSearchView()
            await self.main_content.mount(people_view)
            self.menu_bar.set_activity("")

    async def action_show_messages(self) -> None:
        """Show the email outreach operations view (templates, target
        batches, send log, unsubscribe rate)."""
        with time_perf("APP: action_show_messages"):
            self.menu_bar.set_activity("Switching")
            self.menu_bar.set_active("messages")

            content = self.main_content
            messages_view = None

            for child in content.children:
                if isinstance(child, MessagesView):
                    messages_view = child
                    child.display = True
                elif isinstance(
                    child,
                    (CompanySearchView, PeopleSearchView, PersonList, ApplicationView),
                ):
                    child.display = False
                else:
                    child.remove()

            if messages_view:
                messages_view.action_focus_master()
                self.menu_bar.set_activity("")
                return

            messages_view = MessagesView()
            await self.main_content.mount(messages_view)
            self.menu_bar.set_activity("")

    async def action_show_events(self) -> None:
        """Show the community event curation view."""
        with time_perf("APP: action_show_events"):
            self.menu_bar.set_activity("Switching")
            self.menu_bar.set_active("events")

            content = self.main_content
            event_view = None

            for child in content.children:
                if isinstance(child, EventCurationView):
                    event_view = child
                    child.display = True
                elif isinstance(
                    child,
                    (CompanySearchView, PeopleSearchView, PersonList, ApplicationView),
                ):
                    child.display = False
                else:
                    child.remove()

            if event_view:
                event_view.action_focus_master()
                self.menu_bar.set_activity("")
                return

            event_view = EventCurationView()
            await self.main_content.mount(event_view)
            self.menu_bar.set_activity("")

    async def action_show_admin(self) -> None:
        """Show the system admin and campaign view."""
        with time_perf("APP: action_show_admin"):
            tui_debug_log("APP: action_show_admin starting")
            try:
                menu_bar = self.query_one(MenuBar)
                menu_bar.set_activity("Loading")
                menu_bar.set_active("admin")
            except Exception:
                pass

            content = self.main_content
            app_view = None

            for child in content.children:
                if isinstance(child, ApplicationView):
                    app_view = child
                    child.display = True
                elif isinstance(
                    child, (CompanySearchView, PeopleSearchView, PersonList)
                ):
                    child.display = False
                else:
                    child.remove()

            if app_view:
                app_view.action_focus_sidebar()
                self.menu_bar.set_activity("")
                return

            app_view = ApplicationView()
            await self.main_content.mount(app_view)
            tui_debug_log("APP: action_show_admin finished")

            # Aggressive focus
            def do_focus() -> None:
                try:
                    app_view.action_focus_sidebar()
                except Exception as e:
                    tui_debug_log(f"APP: Failed to focus ApplicationView: {e}")
                self.menu_bar.set_activity("")

            self.call_after_refresh(do_focus)

    # Alias for backward compatibility
    async def action_show_application(self) -> None:
        await self.action_show_admin()

    async def action_show_stations(self) -> None:
        """Open Admin directly in the 3-column Miller Stations Browser."""
        await self.action_show_admin()
        try:
            app_view = self.query_one(ApplicationView)
            nav_list = app_view.query_one("#app_nav_list", ListView)
            nav_list.index = 6
            app_view.show_category("stations", focus=True)
        except Exception as exc:
            tui_debug_log(f"APP: Failed to open stations browser: {exc}")

    async def action_refresh_dev(self) -> None:
        """Triggers a local DEV data refresh from PROD."""
        from ..core.environment import Environment, get_environment

        if get_environment() == Environment.PROD:
            self.notify("Cannot refresh-dev while in PROD mode.", severity="error")
            return

        self.notify("Refreshing DEV data from PROD... (rsync)")

        async def run_refresh() -> None:
            result = await self.services.operation_service.execute("op_refresh_dev")
            if result.get("status") == "success":
                self.notify("DEV environment refreshed successfully!")
            else:
                self.notify(
                    f"Refresh failed: {result.get('message')}", severity="error"
                )

        self.run_worker(run_refresh())

    @on(ApplicationView.CampaignActivated)
    async def on_application_view_campaign_activated(
        self, message: ApplicationView.CampaignActivated
    ) -> None:
        with time_perf("APP: on_application_view_campaign_activated"):
            self.notify(f"Campaign Activated: {message.campaign_name}")
            # Refresh the service container's campaign-dependent services
            self.services.set_campaign(message.campaign_name)
            self.query_one(MenuBar).refresh_campaign()
            await self.action_show_companies()

            # action_show_companies() reuses an existing CompanySearchView
            # (it's an optimization to preserve search state across normal
            # screen switches - see its own docstring/comment), so switching
            # campaigns alone doesn't re-run the search: the list still
            # shows whichever company rows were last fetched for the OLD
            # campaign. Force a fresh "All Leads" query against the now-
            # active campaign, the same way selecting it in the template
            # list would (CompanySearchView.on_template_selected).
            try:
                search_view = self.query_one(CompanySearchView)
            except Exception:
                search_view = None
            if search_view:
                template_list_view = search_view.template_list.query_one(ListView)
                template_list_view.index = 0
                search_view.company_list.apply_template("tpl_all")
                search_view.template_list.trigger_counts_update()

    def action_select_item(self) -> None:
        focused_widget = self.focused
        if not focused_widget:
            return
        node: Optional[Any] = focused_widget
        while node is not None:
            open_highlighted = getattr(node, "action_open_highlighted", None)
            if callable(open_highlighted):
                open_highlighted()
                return
            if hasattr(node, "action_select_item") and not isinstance(
                node, (ListView, ListItem, CocliApp)
            ):
                node.action_select_item()
                return
            if isinstance(node, ListView):
                node.action_select_cursor()
                return
            node = getattr(node, "parent", None)

    def action_escape(self) -> None:
        """Escape context without search reset."""
        tui_debug_log("APP: action_escape triggered")
        node = self._get_active_nav_node()
        if node and node.parent_action:
            self.action_navigate_up()
        elif isinstance(self.focused, Input):
            self.focused.value = ""


if __name__ == "__main__":
    app: CocliApp = CocliApp()
    app.run()
