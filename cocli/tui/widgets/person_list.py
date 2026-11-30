import asyncio
import logging
from typing import TYPE_CHECKING, cast

from textual import events, on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.message import Message
from textual.widgets import Input, Label, ListItem, ListView

if TYPE_CHECKING:
    from ..app import CocliApp
from cocli.core.paths import paths
from cocli.models.search import SearchResult

from ..base import CocliPanel
from ..breadcrumb import format_locator
from .inputs import CocliSearchInput
from .list_filter import (
    ListFilterState,
    applied_header,
    cancel_filter,
    clear_filter,
    commit_filter,
)

logger = logging.getLogger(__name__)

# Same page size as the company list. A hard cap of 20 made the search box
# look broken: matches past the first screen never appeared, and j/k could
# not walk the rest of the directory.
PERSON_SEARCH_LIMIT = 500

class PersonList(CocliPanel):
    """A view container to display a list of people."""

    DEFAULT_CSS = """
    PersonList {
        height: 1fr;
    }
    #person_list_view {
        height: 1fr;
    }
    """

    class PersonSelected(Message):
        """Posted when a person is selected from the list."""
        def __init__(self, person_slug: str) -> None:
            super().__init__()
            self.person_slug = person_slug

    class PersonHighlighted(Message):
        """Posted when cursor highlight moves to a person in the list."""
        def __init__(self, person_slug: str | None) -> None:
            super().__init__()
            self.person_slug = person_slug

    BINDINGS = [
        ("s", "focus_search", "Search"),
        Binding("/", "open_filter", "Filter"),
        ("alt+s", "reset_view", "Return to List"),
    ]

    def __init__(self, name: str | None = None, id: str | None = None, classes: str | None = None):
        super().__init__(panel_title="PEOPLE", name=name, id=id, classes=classes)
        self.all_fz_items: list[SearchResult] = []
        self.filtered_fz_items: list[SearchResult] = []
        self._filter = ListFilterState()
        self._header_base = "PEOPLE"
        self._segment_hint: str | None = None

    def compose(self) -> ComposeResult:
        yield Label("PEOPLE", id="person_list_header", classes="pane-header")
        yield CocliSearchInput(
            placeholder="Filter  ·  Enter applies  ·  Esc cancels",
            id="person_search_input",
            classes="list-filter",
        )
        yield ListView(id="person_list_view")

    async def on_mount(self) -> None:
        """Called when the screen is mounted."""
        app = cast("CocliApp", self.app)
        if app.services.sync_search:
            results = app.services.fuzzy_search(
                search_query="",
                item_type="person",
                limit=PERSON_SEARCH_LIMIT,
            )
            self.filtered_fz_items = results
            self.update_person_list_view()
        else:
            self.run_search("")
        self.focus_list()

    def get_breadcrumb_locator(self) -> str:
        lv = self.query_one("#person_list_view", ListView)
        idx = lv.index
        if isinstance(idx, int) and 0 <= idx < len(self.filtered_fz_items):
            slug = self.filtered_fz_items[idx].slug
            if slug:
                return format_locator(
                    ["People", slug],
                    paths.people.entry(slug).path / f"{slug}.md",
                )
        return format_locator(["People"], paths.people.path, is_dir_hint=True)

    def focus_list(self) -> None:
        """Move focus to the result list so j/k/l drive the cursor."""
        list_view = self.query_one("#person_list_view", ListView)
        if list_view.children and list_view.index is None:
            list_view.index = 0
        list_view.focus()

    def action_open_filter(self) -> None:
        """Open the slash-filter row. `s` uses the same path."""
        self.action_focus_search()

    def action_focus_search(self) -> None:
        """Show the filter row and focus it."""
        self.query_one("#person_search_input", CocliSearchInput).focus()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "open_filter" and self._filter.editing:
            return False
        return True

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        if event.widget.id != "person_search_input":
            return
        self._filter.editing = True
        event.widget.add_class("-open")
        self._refresh_people_header()

    def _commit_person_filter(self) -> None:
        search_input = self.query_one("#person_search_input", CocliSearchInput)
        commit_filter(self._filter, search_input.value)
        self._refresh_people_header()
        self._close_filter_input(search_input)

    def _cancel_person_filter(self) -> None:
        search_input = self.query_one("#person_search_input", CocliSearchInput)
        restored = cancel_filter(self._filter, search_input.value)
        if restored is not None:
            search_input.value = restored
        self._refresh_people_header()
        self._close_filter_input(search_input)

    def _close_filter_input(self, search_input: CocliSearchInput) -> None:
        self.focus_list()
        search_input.remove_class("-open")

    def _refresh_people_header(self) -> None:
        headers = self.query("#person_list_header")
        if not headers:
            return
        self.query_one("#person_list_header", Label).update(
            applied_header(self._header_base, self._filter)
        )

    def action_open_highlighted(self) -> None:
        """Open the person under the cursor."""
        list_view = self.query_one("#person_list_view", ListView)
        idx = list_view.index
        if idx is None or not (0 <= idx < len(self.filtered_fz_items)):
            return
        slug = self.filtered_fz_items[idx].slug
        if slug:
            self.post_message(self.PersonSelected(slug))

    def apply_segment_filter(self, template_id: str, query_hint: str | None) -> None:
        """Apply a left-column Miller context segment filter."""
        self._segment_hint = query_hint
        search_input = self.query_one("#person_search_input", CocliSearchInput)
        effective_query = search_input.value or (query_hint or "")
        app = cast("CocliApp", self.app)
        if app.services.sync_search:
            results = app.services.fuzzy_search(
                search_query=effective_query,
                item_type="person",
                limit=PERSON_SEARCH_LIMIT,
            )
            self.filtered_fz_items = results
            self.update_person_list_view()
        else:
            self.run_search(effective_query)

    def action_reset_view(self) -> None:
        """Clear the search input and return focus to the list."""
        self._segment_hint = None
        search_input = self.query_one("#person_search_input", CocliSearchInput)
        clear_filter(self._filter)
        if search_input.value:
            search_input.value = ""
        self._refresh_people_header()
        self._close_filter_input(search_input)

    def on_key(self, event: events.Key) -> None:
        """Vim keys match the company list: s searches, j/k move, l opens."""
        if getattr(self.app, "leader_mode", False):
            return

        search_input = self.query_one("#person_search_input", CocliSearchInput)
        list_view = self.query_one("#person_list_view", ListView)

        if search_input.has_focus:
            if event.key == "enter":
                self._commit_person_filter()
                event.prevent_default()
                event.stop()
            elif event.key == "escape":
                self._cancel_person_filter()
                event.prevent_default()
                event.stop()
            elif event.key == "up":
                list_view.action_cursor_up()
                event.prevent_default()
                event.stop()
            elif event.key == "down":
                list_view.action_cursor_down()
                event.prevent_default()
                event.stop()
            return

        if event.key in ("s", "/"):
            self.action_focus_search()
            event.prevent_default()
            event.stop()
        elif event.key == "j":
            list_view.action_cursor_down()
            event.prevent_default()
            event.stop()
        elif event.key == "k":
            list_view.action_cursor_up()
            event.prevent_default()
            event.stop()
        elif event.key == "l":
            self.action_open_highlighted()
            event.prevent_default()
            event.stop()

    @on(Input.Changed)
    async def on_input_changed(self, event: Input.Changed) -> None:
        """Called when the search input changes."""
        app = cast("CocliApp", self.app)
        if app.services.sync_search:
            results = app.services.fuzzy_search(
                search_query=event.value,
                item_type="person",
                limit=PERSON_SEARCH_LIMIT,
            )
            self.filtered_fz_items = results
            self.update_person_list_view()
        else:
            self.run_search(event.value)

    @work(exclusive=True, thread=True)
    async def run_search(self, query: str) -> None:
        """
        Runs the fuzzy search in a background thread to avoid blocking the UI.
        """
        # Small debounce
        await asyncio.sleep(0.1)
        
        try:
            if not self.is_running or not self.app:
                return
            
            app = cast("CocliApp", self.app)
            if not hasattr(app, 'services'):
                return

            results = app.services.fuzzy_search(
                search_query=query,
                item_type="person",
                limit=PERSON_SEARCH_LIMIT,
            )
            
            if not self.is_running:
                return

            self.filtered_fz_items = results
            self.call_after_refresh(self.update_person_list_view)
        except Exception as e:
            logger.error(f"Person search worker failed: {e}", exc_info=True)

    def update_person_list_view(self) -> None:
        """Updates the ListView with filtered people."""
        try:
            list_view = self.query_one("#person_list_view", ListView)
            list_view.clear()
            rows = [
                ListItem(Label(str(item.name) if item.name else ""), name=str(item.name or ""))
                for item in self.filtered_fz_items
            ]
            if rows:
                list_view.extend(rows)
                list_view.index = 0
                first_slug = self.filtered_fz_items[0].slug
                self.post_message(self.PersonHighlighted(first_slug))
            else:
                list_view.index = None
                self.post_message(self.PersonHighlighted(None))
            count = len(self.filtered_fz_items)
            self._header_base = f"PEOPLE ({count})"
            self._refresh_people_header()
        except Exception as e:
            logger.error(f"Error updating person list view: {e}")

    @on(ListView.Highlighted, "#person_list_view")
    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        """Notify preview column when the highlighted person changes."""
        list_view = self.query_one("#person_list_view", ListView)
        idx = list_view.index
        if idx is not None and 0 <= idx < len(self.filtered_fz_items):
            self.post_message(self.PersonHighlighted(self.filtered_fz_items[idx].slug))
        else:
            self.post_message(self.PersonHighlighted(None))

    @on(ListView.Selected)
    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Called when a person is selected from the list."""
        event.stop()
        self.action_open_highlighted()
