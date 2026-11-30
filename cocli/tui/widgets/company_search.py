from typing import TYPE_CHECKING, cast

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal
from textual.widgets import Input, ListView

from cocli.core.paths import paths

from ..breadcrumb import format_locator
from .company_list import CompanyList
from .company_preview import CompanyPreview
from .template_list import TemplateList

if TYPE_CHECKING:
    from ..app import CocliApp


class CompanySearchView(Container):
    """
    A three-column view for company search.
    Column 1: Templates
    Column 2: Search/Company List
    Column 3: Company Preview
    """

    BINDINGS = [
        ("t", "focus_template", "Focus Templates"),
        ("c", "focus_companies", "Focus Companies"),
        Binding("s", "focus_search", "Search", show=False),
        ("w", "open_website", "Website"),
    ]

    def __init__(
        self, 
        template_list: TemplateList, 
        company_list: CompanyList, 
        company_preview: CompanyPreview,
        name: str | None = None, 
        id: str | None = None, 
        classes: str | None = None
    ):
        super().__init__(name=name, id=id, classes=classes)
        self.template_list = template_list
        self.company_list = company_list
        self.company_preview = company_preview

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield self.template_list
            yield self.company_list
            yield self.company_preview

    @on(TemplateList.TemplateSelected)
    def on_template_selected(self, message: TemplateList.TemplateSelected) -> None:
        self.company_list.apply_template(message.template_id)
        # Use call_after_refresh to ensure focus happens AFTER the company_list 
        # has reacted to the template change (e.g. started loading)
        self.call_after_refresh(self.action_focus_companies)

    @on(CompanyList.CompanyHighlighted)
    async def on_company_highlighted(
        self, message: CompanyList.CompanyHighlighted
    ) -> None:
        await self.company_preview.update_preview(message.company)

    def get_breadcrumb_locator(self) -> str:
        tpl_lv = self.template_list.query_one(ListView)
        tpl_item = tpl_lv.highlighted_child
        tpl_label = str(getattr(tpl_item, "id", None) or "all").replace("tpl_", "")

        comp_lv = self.company_list.query_one("#company_list_view", ListView)
        idx = comp_lv.index
        if isinstance(idx, int) and 0 <= idx < len(self.company_list.filtered_fz_items):
            item = self.company_list.filtered_fz_items[idx]
            slug = item.slug
            if slug:
                comp_file = paths.companies.entry(slug).index
                if comp_file.exists():
                    return format_locator(["Companies", tpl_label, slug], comp_file)
                app = cast("CocliApp", self.app)
                campaign = app.services.campaign_name or "roadmap"
                return format_locator(
                    ["Companies", tpl_label, f"{slug} (unmaterialized prospect)"],
                    paths.campaign(campaign).index("google_maps_prospects").checkpoint,
                )
        return format_locator(
            ["Companies", tpl_label], paths.companies.path, is_dir_hint=True
        )

    def action_focus_template(self) -> None:
        self.template_list.focus_list()

    def action_reset_view(self) -> None:
        """Fully resets the search view and returns to template selection."""
        # Suppress input-changed events during reset to prevent focus stealing
        self.company_list._ignoring_input_change = True
        try:
            from textual.widgets import Input
            search_input = self.company_list.query_one("#company_search_input", Input)
            search_input.value = ""
        finally:
            self.company_list._ignoring_input_change = False
        
        self.template_list.focus_list()

    def action_focus_companies(self) -> None:
        self.company_list.query_one("#company_list_view").focus()

    def action_focus_search(self) -> None:
        self.company_list.action_focus_search()

    def action_open_website(self) -> None:
        """Open the previewed company's website (same as detail view `w`)."""
        self.company_list.action_open_website()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        # Don't steal "w" while the user is typing in the search box.
        if action == "open_website" and isinstance(self.app.focused, Input):
            return False
        return True

    def on_key(self, event: events.Key) -> None:
        if event.key == "h":
            if self.company_list.query_one("#company_list_view").has_focus:
                self.template_list.focus_list()
                event.stop()
                event.prevent_default()
                return
            elif self.template_list.query_one("#template_list").has_focus:
                # Already at the trunk of this view, let it bubble if needed
                pass
        elif event.key == "l":
            if self.template_list.has_focus_within:
                from textual.widgets import ListView

                self.template_list.query_one(ListView).action_select_cursor()
                event.prevent_default()
                event.stop()
            elif (
                self.company_list.query_one("#company_list_view").has_focus
                or self.company_list.has_focus_within
            ):
                self.company_list.action_open_highlighted()
                event.prevent_default()
                event.stop()
