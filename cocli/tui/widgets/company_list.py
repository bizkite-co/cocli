from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Optional, cast

from rich.text import Text
from textual import events, on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container
from textual.message import Message
from textual.widgets import Input, Label, ListItem, ListView, LoadingIndicator, Static

if TYPE_CHECKING:
    from ..app import CocliApp
from cocli.models.companies.company import Company
from cocli.models.email_address import EmailAddress
from cocli.models.search import SearchResult

from ..base import CocliPanel
from .inputs import CocliSearchInput
from .list_filter import (
    ListFilterState,
    applied_header,
    cancel_filter,
    clear_filter,
    commit_filter,
)
from .mark_prefix import MarkPrefixMixin

logger = logging.getLogger(__name__)

_DUE_SOON_WINDOW = timedelta(days=3)


def _to_call_row_style(callback_at_raw: Optional[str]) -> Optional[str]:
    """Color for a to-call list row based on its scheduled callback:
    overdue -> orange (Mark's "approaching red"), due within
    _DUE_SOON_WINDOW -> yellow, farther out or never-scheduled (None,
    which also means "due now") -> no special style. See
    to-call-list-sort-and-color-code-by-callback-due-status ticket."""
    if not callback_at_raw:
        return None
    try:
        callback_dt = datetime.fromisoformat(callback_at_raw)
    except (ValueError, TypeError):
        return None
    if callback_dt.tzinfo is None:
        callback_dt = callback_dt.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    if callback_dt <= now:
        return "bold orange1"
    if callback_dt - now <= _DUE_SOON_WINDOW:
        return "bold yellow"
    return None


class CompanyList(MarkPrefixMixin, CocliPanel):
    class CompanyHighlighted(Message):
        def __init__(self, company: Company) -> None:
            super().__init__()
            self.company = company

    class CompanySelected(Message):
        """Posted when a company is selected from the list."""

        def __init__(self, company_slug: str) -> None:
            super().__init__()
            self.company_slug = company_slug

    BINDINGS = [
        Binding("l", "open_highlighted", "Open", show=False, priority=True),
        ("alt+s", "reset_view", "Return to List"),
        Binding("m", "open_mark_menu", "Mark"),
        Binding("u", "upload_lead_filter", "Upload Filter"),
        Binding("r", "refresh_to_call", "Refresh To-Call"),
        Binding("/", "open_filter", "Filter"),
    ]

    def __init__(
        self, name: str | None = None, id: str | None = None, classes: str | None = None
    ):
        super().__init__(panel_title="SEARCH", name=name, id=id, classes=classes)
        self.filtered_fz_items: list[SearchResult] = []
        self.filter_contact: bool = False
        # DEFAULT TO MRU (Most Recently Updated)
        self.sort_recent: bool = True
        self.current_filters: dict[str, Any] = {}
        self.current_sort: Optional[str] = "recent"
        self.search_offset: int = 0
        self.search_limit: int = 500
        self._ignoring_input_change: bool = False
        self._last_g_time: float = 0.0
        self._next_index: Optional[int] = None
        self._filter = ListFilterState()
        self._header_base = "SEARCH"

    def compose(self) -> ComposeResult:
        yield Label("SEARCH", id="search_header", classes="pane-header")
        yield CocliSearchInput(
            placeholder="Filter  ·  Enter applies  ·  Esc cancels",
            id="company_search_input",
            classes="list-filter",
        )
        with Container(id="list_container"):
            yield ListView(id="company_list_view")
            yield LoadingIndicator(id="search_loading")
        yield Static("", id="mark-prefix-bar", classes="mark-prefix-bar hidden")

    def apply_template(self, tpl_id: str) -> None:
        """Handle template selection from external source."""
        self.current_filters = {}
        self.current_sort = None
        self.search_offset = 0
        # Templates own their filters; do not AND the global contact toggle.
        self.filter_contact = False

        if tpl_id == "tpl_all":
            self.sort_recent = True
            self.current_sort = "recent"
        elif tpl_id == "tpl_with_email":
            self.current_filters = {"has_email": True}
        elif tpl_id == "tpl_no_email":
            self.current_filters = {"no_email": True}
        elif tpl_id == "tpl_actionable":
            self.current_filters = {"has_email_and_phone": True}
        elif tpl_id == "tpl_no_address":
            self.current_filters = {"no_address": True}
        elif tpl_id == "tpl_top_rated":
            self.current_sort = "rating"
        elif tpl_id == "tpl_most_reviewed":
            self.current_sort = "reviews"
        elif tpl_id == "tpl_to_call":
            self.current_filters = {"to_call": True}
            # Mark, 2026-10-08: "the past due items do not get highlighted
            # and put at the top of the list" - sort_recent defaults True
            # from __init__ and nothing here ever cleared it for this
            # template, so sort_by = self.current_sort or ("recent" if
            # self.sort_recent else None) evaluated to "recent" instead
            # of None - search_service.py's dedicated to-call ORDER BY
            # (testimonial-target tier, then priority, then most-overdue-
            # first) was correct but dead code, silently overridden by
            # the earlier "if sort_by == 'recent'" branch (plain
            # last_modified DESC, unrelated to callback_at) every time
            # this template was opened. Confirmed live: multiple earlier
            # fixes to that ORDER BY clause itself never took effect
            # because this path was never reached at all.
            self.sort_recent = False
        elif tpl_id == "tpl_invalid":
            self.current_filters = {"invalid": True}
        elif tpl_id == "tpl_filter_in":
            self.current_filters = {"filter_in": True}
        elif tpl_id == "tpl_filter_out":
            self.current_filters = {"filter_out": True}

        # Clear search without triggering redundant update
        search_inputs = self.query("#company_search_input")
        if search_inputs:
            search_input = search_inputs.first()
            self._ignoring_input_change = True
            try:
                if hasattr(search_input, "value"):
                    search_input.value = ""
            finally:
                self._ignoring_input_change = False
            clear_filter(self._filter)
            search_input.remove_class("-open")

        # FORCE search update for the new template
        self.search_offset = 0
        self.run_search("")

        # Focus list after template application
        list_views = self.query("#company_list_view")
        if list_views:
            list_view = list_views.first()
            if not list_view.has_focus:
                list_view.focus()

    async def on_mount(self) -> None:
        """Initialize the list on mount."""
        # Initial search is now handled by app.action_show_companies via apply_template
        list_views = self.query(ListView)
        if list_views:
            list_views.first().focus()

    def action_open_filter(self) -> None:
        """Open the slash-filter row. `s` uses the same path."""
        self.action_focus_search()

    def action_focus_search(self) -> None:
        """Show the filter row and focus it."""
        self.query_one(CocliSearchInput).focus()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "open_filter" and self._filter.editing:
            return False
        return True

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        if event.widget.id != "company_search_input":
            return
        self._filter.editing = True
        event.widget.add_class("-open")
        self._refresh_search_header()

    def _commit_search_filter(self) -> None:
        search_input = self.query_one(CocliSearchInput)
        commit_filter(self._filter, search_input.value)
        self._refresh_search_header()
        self._close_filter_input(search_input)

    def _cancel_search_filter(self) -> None:
        search_input = self.query_one(CocliSearchInput)
        restored = cancel_filter(self._filter, search_input.value)
        if restored is not None:
            search_input.value = restored
        self._refresh_search_header()
        self._close_filter_input(search_input)

    def _close_filter_input(self, search_input: CocliSearchInput) -> None:
        self._focus_company_list()
        search_input.remove_class("-open")

    def _refresh_search_header(self) -> None:
        headers = self.query("#search_header")
        if not headers:
            return
        cast(Label, headers.first()).update(applied_header(self._header_base, self._filter))

    def action_open_highlighted(self) -> None:
        """Open the highlighted company (list index, not display-name match)."""
        item = self._highlighted_result()
        if item is None or not item.slug:
            logger.debug("open_highlighted: no row under cursor")
            return
        logger.debug("open_highlighted slug=%s", item.slug)
        self.post_message(self.CompanySelected(item.slug))

    def action_reset_view(self) -> None:
        """Clear the search input and return focus to the list."""
        search_input = self.query_one(CocliSearchInput)
        clear_filter(self._filter)
        if search_input.value:
            search_input.value = ""
        self._refresh_search_header()
        self._close_filter_input(search_input)

    def action_add_company(self) -> None:
        """Pushes the Add Company modal."""
        from .company_add_modal import CompanyAddModal

        self.app.push_screen(CompanyAddModal())

    def action_toggle_filter(self) -> None:
        """Toggle the 'Actionable Leads' filter (has email OR phone)."""
        self.filter_contact = not self.filter_contact
        # Notification of state change might be nice since header is gone
        status = "Actionable Only" if self.filter_contact else "All Leads"
        self.app.notify(f"Filter: {status}")

        query = self.query_one("#company_search_input", CocliSearchInput).value
        self.run_search(query)

    def action_toggle_sort(self) -> None:
        """Toggle sorting between Alphabetical and Recent."""
        self.sort_recent = not self.sort_recent
        status = "Recent" if self.sort_recent else "Alphabetical"
        self.app.notify(f"Sorting: {status}")

        query = self.query_one("#company_search_input", CocliSearchInput).value
        self.run_search(query)

    def _focus_company_list(self) -> None:
        """Leave search typing mode and put focus on the result list."""
        list_views = self.query("#company_list_view")
        if not list_views:
            return
        list_view = cast(ListView, list_views.first())
        if list_view.children and list_view.index is None:
            list_view.index = 0
        list_view.focus()

    @on(Input.Submitted)
    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter applies the filter and leaves typing mode."""
        self._commit_search_filter()
        event.stop()

    @on(CocliSearchInput.DebouncedChanged)
    def on_search_debounced(self, event: CocliSearchInput.DebouncedChanged) -> None:
        """Called after 250ms of inactivity after typing."""
        if self._ignoring_input_change:
            return
        self.search_offset = 0
        self.run_search(event.value)

    def on_key(self, event: events.Key) -> None:
        """Handle key events for the CompanyList widget."""
        # IF we are in leader mode, do NOT handle any keys here, let them bubble to App
        if getattr(self.app, "leader_mode", False):
            return

        if self.handle_mark_prefix_key(event):
            return

        list_views = self.query("#company_list_view")
        search_inputs = self.query("#company_search_input")

        if not list_views or not search_inputs:
            return

        list_view = cast(ListView, list_views.first())
        search_input = cast(CocliSearchInput, search_inputs.first())

        # 1. Protection & Passthrough: If search is focused
        if search_input.has_focus:
            if event.key == "enter":
                self._commit_search_filter()
                event.prevent_default()
                event.stop()
            elif event.key == "escape":
                self._cancel_search_filter()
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

        # 2. List-only shortcuts (list view or a row inside it).
        # Enter is ListView's own select binding — do not intercept it here.
        if list_view.has_focus or list_view.has_focus_within:
            if event.key == "f":
                self.action_toggle_filter()
                event.stop()
                return
            elif event.key == "r":
                self.action_toggle_sort()
                event.stop()
                return
            elif event.key in ("s", "/"):
                self.action_focus_search()
                event.stop()
                return
            elif event.key == "a":
                self.action_add_company()
                event.stop()
                return
            elif event.key == "w":
                self.action_open_website()
                event.stop()
                return
            elif event.key in ("G", "shift+g") or event.character == "G" or event.key == "end":
                if list_view.children:
                    list_view.index = len(list_view.children) - 1
                    list_view.scroll_end(animate=False)
                event.prevent_default()
                event.stop()
                return
            elif event.key == "home":
                if list_view.children:
                    list_view.index = 0
                    list_view.scroll_home(animate=False)
                event.prevent_default()
                event.stop()
                return
            elif event.key == "g":
                import time

                now = time.time()
                if hasattr(self, "_last_g_time") and (now - self._last_g_time < 0.5):
                    self._last_g_time = 0.0
                    if list_view.children:
                        list_view.index = 0
                        list_view.scroll_home(animate=False)
                    event.prevent_default()
                    event.stop()
                    return
                else:
                    self._last_g_time = now
                    event.prevent_default()
                    event.stop()
                    return
            elif event.key == "j":
                if (
                    list_view.index is not None
                    and list_view.index >= len(list_view.children) - 1
                    and len(self.filtered_fz_items) == self.search_limit
                ):
                    self.search_offset += self.search_limit
                    self._next_index = 0
                    self.run_search(
                        self.query_one("#company_search_input", CocliSearchInput).value
                    )
                else:
                    list_view.action_cursor_down()
                event.prevent_default()
                event.stop()
                return
            elif event.key == "k":
                if list_view.index == 0 and self.search_offset > 0:
                    self.search_offset = max(0, self.search_offset - self.search_limit)
                    self._next_index = -1
                    self.run_search(
                        self.query_one("#company_search_input", CocliSearchInput).value
                    )
                else:
                    list_view.action_cursor_up()
                event.prevent_default()
                event.stop()
                return
            elif event.key == "]":  # Next Page
                self.search_offset += self.search_limit
                self._next_index = 0
                self.run_search(
                    self.query_one("#company_search_input", CocliSearchInput).value
                )
                event.prevent_default()
                event.stop()
                return
            elif event.key == "[":  # Prev Page
                if self.search_offset >= self.search_limit:
                    self.search_offset -= self.search_limit
                    self._next_index = -1
                    self.run_search(
                        self.query_one("#company_search_input", CocliSearchInput).value
                    )
                event.prevent_default()
                event.stop()
                return
            elif event.key == "escape":
                # If search is focused, return focus to list
                if self.query_one(CocliSearchInput).has_focus:
                    list_view.focus()
                    event.prevent_default()
                    event.stop()
                    return

    async def on_input_changed(self, event: Input.Changed) -> None:
        """Called when the search input changes."""
        if self._ignoring_input_change:
            return
        # Standard changed events are still useful for non-search CocliInputs
        # but for search we rely on on_search_debounced

    def run_search(self, query: str) -> None:
        app = cast("CocliApp", self.app)
        sort_by = self.current_sort or ("recent" if self.sort_recent else None)

        # Merge template filters with contact filter
        search_filters = dict(self.current_filters)

        # If 'Actionable Only' is on, we normally require email OR phone.
        # But if the user specifically asked for 'Missing Email' template,
        # we should respect that and NOT force the global actionable filter
        # to require an email if it conflicts.
        if self.filter_contact and not search_filters.get("no_email"):
            search_filters["has_contact_info"] = True

        # Visual feedback: Show loading indicator over list
        try:
            self.query_one("#search_loading").display = True
        except Exception:
            pass

        if app.services.sync_search:
            # Synchronous search for tests
            results = app.services.fuzzy_search(
                search_query=query,
                item_type="company",
                filters=search_filters,
                sort_by=sort_by,
                limit=self.search_limit,
                offset=self.search_offset,
            )
            self.filtered_fz_items = results
            # For synchronous tests, we need immediate update
            self.update_company_list_view()
        else:
            self.trigger_async_search(query)

    async def perform_search(self, query: str) -> None:
        """Helper for on_mount and other direct calls."""
        app = cast("CocliApp", self.app)
        sort_by = self.current_sort or ("recent" if self.sort_recent else None)

        search_filters = dict(self.current_filters)
        if self.filter_contact and not search_filters.get("no_email"):
            search_filters["has_contact_info"] = True

        try:
            loading = self.query("#search_loading")
            if loading:
                loading.first().display = True
        except Exception:
            pass

        results = app.services.fuzzy_search(
            search_query=query,
            item_type="company",
            filters=search_filters,
            sort_by=sort_by,
            limit=self.search_limit,
            offset=self.search_offset,
        )
        self.filtered_fz_items = results

        if app.services.sync_search:
            self.update_company_list_view()
        else:
            self.app.call_after_refresh(self.update_company_list_view)

    @work(exclusive=True, thread=True)
    async def trigger_async_search(self, query: str) -> None:
        """
        Runs the fuzzy search in a background thread to avoid blocking the UI.
        Exclusive=True ensures only the latest search task runs.
        """
        if not self.is_mounted:
            return

        app = cast("CocliApp", self.app)

        # Ensure loading state is visible
        try:

            def show_loading() -> None:
                self.query_one("#search_loading").display = True

            self.call_after_refresh(show_loading)
        except Exception:
            pass

        # Skip delay for synchronous/test searches to avoid race conditions
        # Note: We check app.services.sync_search
        if not app.services.sync_search:
            await asyncio.sleep(0.1)

        try:
            if not self.is_running or not self.app:
                return

            from ..app import time_perf

            with time_perf(f"TUI: fuzzy_search (query='{query}')"):
                sort_by = self.current_sort or ("recent" if self.sort_recent else None)

                search_filters = dict(self.current_filters)
                if self.filter_contact and not search_filters.get("no_email"):
                    search_filters["has_contact_info"] = True

                results = app.services.fuzzy_search(
                    search_query=query,
                    item_type="company",
                    filters=search_filters,
                    sort_by=sort_by,
                    limit=self.search_limit,
                    offset=self.search_offset,
                )

            if not self.is_running:
                return

            self.filtered_fz_items = results
            self.app.call_after_refresh(self.update_company_list_view)
        except Exception as e:
            logger.error(f"Search worker failed: {e}", exc_info=True)

            def hide_loading() -> None:
                loading = self.query("#search_loading")
                if loading:
                    loading.first().display = False

            self.app.call_after_refresh(hide_loading)

    def update_company_list_view(self) -> None:
        """Updates the ListView with filtered companies."""
        # Visual feedback cleanup
        loading = self.query("#search_loading")
        if loading:
            loading.first().display = False

        try:
            total_count = getattr(self.filtered_fz_items, "total_count", None)
            if total_count is None:
                total_count = len(self.filtered_fz_items)
            count_str = f"{total_count:,}" if total_count > 0 else "0"
            self._header_base = f"SEARCH ({count_str} results)"
            self._refresh_search_header()
        except Exception:
            pass

        try:
            list_views = self.query(ListView)
            if not list_views:
                return

            list_view = list_views.first()
            old_index = list_view.index
            list_view.clear()

            if not self.filtered_fz_items:
                list_view.index = None
                return

            new_items = []
            is_to_call_view = bool(self.current_filters.get("to_call"))
            for item in self.filtered_fz_items:
                item_name = str(item.name) if item.name else ""
                style = _to_call_row_style(item.to_call_callback_at) if is_to_call_view else None
                item_tags = item.tags or []
                is_hq = "hq" in item_tags or "headquarters" in item_tags
                if is_hq:
                    label_text = Text(item_name, style=style or "")
                    label_text.append(" (HQ)", style="bold cyan")
                    label_renderable: Any = label_text
                else:
                    label_renderable = Text(item_name, style=style) if style else item_name
                new_items.append(
                    ListItem(Label(label_renderable, markup=False), name=item_name)
                )

            # extend() is more synchronous for small lists and helps tests
            list_view.extend(new_items)

            app = cast("CocliApp", self.app)

            # Atomic selection and highlight trigger
            def select_and_highlight() -> None:
                if not list_view.is_mounted:
                    return
                # Only set index if there are children
                if list_view.children:
                    if self._next_index is not None:
                        if self._next_index == -1:
                            list_view.index = len(new_items) - 1
                        else:
                            list_view.index = min(self._next_index, len(new_items) - 1)
                        self._next_index = None
                    elif old_index is not None and old_index < len(new_items):
                        list_view.index = old_index
                    else:
                        list_view.index = 0

                    if self.filtered_fz_items:
                        if app.services.sync_search:
                            company = self._preview_company(self._highlighted_result())
                            if company:
                                self.post_message(self.CompanyHighlighted(company))
                        else:
                            self.debounce_highlight()

            # For tests, we need immediate synchronization
            if app.services.sync_search:
                select_and_highlight()
            else:
                self.app.call_after_refresh(select_and_highlight)
        except Exception as e:
            logger.error(f"Error updating list view: {e}")

    @on(ListView.Selected)
    def on_list_view_selected(self, event: ListView.Selected) -> None:
        idx = event.index
        if idx is None:
            idx = event.list_view.index
        if idx is not None and 0 <= idx < len(self.filtered_fz_items):
            selected_item = self.filtered_fz_items[idx]
            if selected_item.slug:
                self.post_message(self.CompanySelected(selected_item.slug))
                event.stop()

    def _highlighted_result(self) -> Optional[SearchResult]:
        """Search row for the current list cursor (not display-name match)."""
        list_views = self.query("#company_list_view")
        if not list_views:
            return None
        list_view = cast(ListView, list_views.first())
        idx = list_view.index
        if idx is None or idx < 0 or idx >= len(self.filtered_fz_items):
            return None
        return self.filtered_fz_items[idx]

    def _preview_company(self, item: Optional[SearchResult]) -> Optional[Company]:
        """Build preview from the DuckDB search row; do not block on markdown."""
        if item is None or not item.slug:
            return None
        try:
            email = None
            if item.email:
                try:
                    email = EmailAddress.validate(item.email)
                except ValueError:
                    email = None
            company = Company(
                name=item.name,
                slug=item.slug,
                domain=item.domain,
                email=email,
                phone_number=item.phone_number,
                phone_1=item.phone_number,
                street_address=item.street_address,
                city=item.city,
                state=item.state,
                zip_code=item.zip,
                average_rating=item.average_rating,
                reviews_count=item.reviews_count,
                tags=list(item.tags) if item.tags else [],
            )
            setattr(company, "_enqueued_at", item.enqueued_at)
            from cocli.application.roadmap_usage import attach_stored_usage

            attach_stored_usage(company)
            if item.list_found_at:
                try:
                    company.list_found_at = datetime.fromisoformat(item.list_found_at)
                except (ValueError, TypeError):
                    pass
            if item.details_found_at:
                try:
                    company.details_found_at = datetime.fromisoformat(
                        item.details_found_at
                    )
                except (ValueError, TypeError):
                    pass
            if item.enqueued_at:
                try:
                    company.enqueued_at = datetime.fromisoformat(item.enqueued_at)
                except (ValueError, TypeError):
                    pass
            if item.last_enriched:
                try:
                    company.last_enriched = datetime.fromisoformat(item.last_enriched)
                except (ValueError, TypeError):
                    pass
            return company
        except Exception as e:
            logger.debug("preview from search result failed slug=%s: %s", item.slug, e)
            return None

    @on(ListView.Highlighted)
    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if self._highlighted_result():
            self.debounce_highlight()

    @work(exclusive=True)
    async def debounce_highlight(self) -> None:
        """After a short pause, preview whichever row the cursor is on now."""
        await asyncio.sleep(0.25)
        item = self._highlighted_result()
        company = self._preview_company(item)
        if company is None:
            logger.debug(
                "preview skip: no company for cursor index slug=%s",
                getattr(item, "slug", None),
            )
            return
        logger.debug("preview highlight slug=%s", item.slug if item else None)
        self.post_message(self.CompanyHighlighted(company))

    def action_open_website(self) -> None:
        """Open the previewed (highlighted) company's website."""
        from cocli.utils.open_url import open_url

        from .company_preview import CompanyPreview

        previews = list(self.app.query(CompanyPreview))
        if previews and previews[0].company is not None:
            previews[0].action_open_website()
            return

        list_view = self.query_one("#company_list_view", ListView)
        idx = list_view.index
        if idx is None or idx >= len(self.filtered_fz_items):
            self.app.notify("No company selected", severity="warning")
            return

        domain = self.filtered_fz_items[idx].domain
        if not domain:
            self.app.notify("No domain found", severity="warning")
            return
        url = f"http://{domain}"
        if open_url(url):
            self.app.notify(f"Opening {url}")
        else:
            self.app.notify(f"Could not open browser for {url}", severity="error")

    def action_refresh_to_call(self) -> None:
        """Add more leads to the To-Call queue, right from the To-Call
        view - the same op_compile_to_call operation Admin's Operations
        screen exposes, but with purge always off (Mark, 2026-09-16: the
        one-off purge+refill was a development-phase cleanup, not the
        steady-state workflow - normal use is topping up the existing
        queue by a configurable batch size, never wiping it) and no
        params form, since there's nothing to confirm for a non-destructive
        add."""
        if not self.current_filters.get("to_call"):
            self.app.notify("Only available in To-Call view", severity="warning")
            return

        from cocli.core.config import get_campaign

        campaign = get_campaign()
        if not campaign:
            self.app.notify("No campaign set", severity="error")
            return

        self.app.run_worker(self._refresh_to_call(campaign), exclusive=True)

    async def _refresh_to_call(self, campaign: str) -> None:
        from cocli.core.config import get_to_call_batch_size

        limit = get_to_call_batch_size(campaign)
        self.app.notify(f"Adding up to {limit} more lead(s) to To-Call...")

        app = cast("CocliApp", self.app)
        try:
            result = await app.services.operation_service.execute(
                "op_compile_to_call",
                params={"purge": False, "limit": limit, "dry_run": False},
            )
        except Exception as e:
            logger.error(f"Refresh To-Call failed: {e}")
            self.app.notify(f"Refresh failed: {e}", severity="error")
            return

        created = result.get("created_count", 0)
        skipped_pending = result.get("skipped_already_pending", 0)
        self.app.notify(
            f"Added {created} lead(s) to To-Call"
            + (f" ({skipped_pending} already pending)" if skipped_pending else "")
        )
        self.search_offset = 0
        self.run_search("")

    def action_open_mark_menu(self) -> None:
        """``m`` then ``i`` / ``v`` / ``h``. No-op while typing in search."""
        if isinstance(self.app.focused, Input):
            return
        item = self._highlighted_result()
        if item is None or not item.slug:
            self.app.notify("No company selected", severity="warning")
            return
        self.enter_mark_prefix()

    def action_mark_invalid(self) -> None:
        self._apply_list_mark("invalid")

    def action_mark_valid(self) -> None:
        self._apply_list_mark("valid")

    def action_mark_high_value(self) -> None:
        self._apply_list_mark("high-value")

    def _apply_list_mark(self, kind: str) -> None:
        from cocli.application.to_call_disposition_service import (
            REASON_NONCONFORMING,
            mark_to_call_high_value,
            mark_to_call_invalid,
            mark_to_call_valid,
        )
        from cocli.core.config import get_campaign

        item = self._highlighted_result()
        if item is None or not item.slug:
            self.app.notify("No company selected", severity="warning")
            return
        campaign = get_campaign()
        if not campaign:
            self.app.notify("No campaign set", severity="error")
            return
        if kind == "high-value":
            mark_to_call_high_value(
                campaign=campaign, slug=item.slug, domain=item.domain
            )
            self.app.notify(f"Marked {item.slug} high-value")
        elif kind == "valid":
            mark_to_call_valid(
                campaign=campaign, slug=item.slug, domain=item.domain
            )
            self.app.notify(f"Marked {item.slug} valid")
        else:
            mark_to_call_invalid(
                campaign=campaign,
                slug=item.slug,
                domain=item.domain,
                reason=REASON_NONCONFORMING,
            )
            self.app.notify(f"Marked {item.slug} invalid")
        self.search_offset = 0
        self.run_search("")

    async def action_upload_lead_filter(self) -> None:
        """Publish the campaign's current lead-filter exports to the web
        dashboard. Doesn't regenerate anything - just pushes whatever's in
        exports/ right now (see WebService.upload_lead_filter_exports).
        AWS/1Password auth may prompt; offloaded to a thread via
        asyncio.to_thread (same pattern as cluster_view.py's S3 calls) so
        the prompt doesn't freeze the TUI."""
        from cocli.core.config import get_campaign

        campaign = get_campaign()
        if not campaign:
            self.app.notify("No campaign set", severity="error")
            return

        self.app.notify("Uploading lead-filter exports...")

        def _upload() -> list[str]:
            from cocli.application.web_service import WebService
            from cocli.core.reporting import get_boto3_session

            service = WebService(campaign)
            cfg = service.resolve_deployment_config()
            session = get_boto3_session({}, profile_name=cfg["profile"])
            s3 = session.client("s3")
            return service.upload_lead_filter_exports(s3, cfg["bucket_name"])

        try:
            uploaded = await asyncio.to_thread(_upload)
        except Exception as e:
            self.app.notify(f"Upload failed: {e}", severity="error")
            return

        if uploaded:
            self.app.notify(f"Uploaded {len(uploaded)} lead-filter file(s) to web")
        else:
            self.app.notify(
                "Nothing to upload - run the lead-filter script first", severity="warning"
            )
