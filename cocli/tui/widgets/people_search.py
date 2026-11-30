from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional, cast

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, VerticalScroll
from textual.message import Message
from textual.widgets import Input, Label, ListItem, ListView

from cocli.application.company_service import (
    get_person_activity,
    resolve_company_slugs_for_person,
)
from cocli.application.roadmap_usage import rank_from_tags, usage_plain
from cocli.core.paths import paths
from cocli.models.people.person import Person
from cocli.models.phone import render_phone

from ..breadcrumb import format_locator
from .miller import MillerColumns, SyncMarkdown
from .person_list import PersonList

if TYPE_CHECKING:
    from ..app import CocliApp


PEOPLE_FILTER_TEMPLATES: list[tuple[str, str, Optional[str]]] = [
    ("ppl_all", "All People", None),
    ("ppl_clients", "Clients & Roadmap", "client"),
    ("ppl_it", "IT Department", "it"),
    ("ppl_advisors", "Advisors / Producers", "advisor"),
    ("ppl_targets", "Testimonial Targets", "testimonial-target"),
]


class PersonFilterTemplateItem(ListItem):
    def __init__(self, template_id: str, label: str, query_hint: Optional[str]) -> None:
        super().__init__(id=template_id)
        self.template_id = template_id
        self.template_label = label
        self.query_hint = query_hint

    def compose(self) -> ComposeResult:
        yield Label(self.template_label)


class PersonTemplateList(Container):
    """Left Miller column (Context): preset filters/segments for People."""

    class FilterSelected(Message):
        def __init__(self, template_id: str, label: str, query_hint: Optional[str]) -> None:
            super().__init__()
            self.template_id = template_id
            self.label = label
            self.query_hint = query_hint

    def compose(self) -> ComposeResult:
        yield Label("CONTEXT · SEGMENTS", classes="pane-header")
        yield ListView(
            *[
                PersonFilterTemplateItem(tid, label, hint)
                for tid, label, hint in PEOPLE_FILTER_TEMPLATES
            ],
            id="people_template_list",
        )

    def on_mount(self) -> None:
        lv = self.query_one("#people_template_list", ListView)
        if lv.children and lv.index is None:
            lv.index = 0

    def focus_list(self) -> None:
        self.query_one("#people_template_list", ListView).focus()

    @on(ListView.Selected, "#people_template_list")
    def _on_selected(self, event: ListView.Selected) -> None:
        event.stop()
        if isinstance(event.item, PersonFilterTemplateItem):
            self.post_message(
                self.FilterSelected(
                    event.item.template_id,
                    event.item.template_label,
                    event.item.query_hint,
                )
            )


class PreviewMarkdown(SyncMarkdown):
    """Synchronous Rich Markdown block for live People preview."""


class PersonPreview(Container):
    """Right Miller column (Content): live dossier and recent activity preview."""

    def compose(self) -> ComposeResult:
        yield Label("CONTENT · PERSON PREVIEW", id="person_preview_header", classes="pane-header")
        yield VerticalScroll(
            PreviewMarkdown("Select a person to preview details and activity.", id="person_preview_md"),
            id="person_preview_scroll",
        )

    def update_person(self, person_slug: Optional[str]) -> None:
        md_widget = self.query_one("#person_preview_md", PreviewMarkdown)
        if not person_slug:
            md_widget.set_markdown("Select a person to preview details and activity.")
            return

        person = Person.get(person_slug)
        if not person:
            md_widget.set_markdown(f"*{person_slug}*")
            return

        blocks: list[str] = [f"# {person.name or person.slug}"]
        org_slugs = resolve_company_slugs_for_person(person_slug)
        if org_slugs:
            blocks.append(f"**Works For (Org):** {', '.join(org_slugs)}")
        elif person.company_name:
            blocks.append(f"**Company:** {person.company_name}")

        role_parts = []
        if person.department:
            role_parts.append(f"[{person.department}]")
        if person.role:
            role_parts.append(person.role)
        if role_parts:
            blocks.append(f"**Unit / Role:** {' '.join(role_parts)}")

        if person.email:
            blocks.append(f"**Email:** {person.email}")
        if person.alternate_emails:
            blocks.append(
                f"**Alt Emails:** {', '.join(str(e) for e in person.alternate_emails)}"
            )
        if person.phone:
            blocks.append(f"**Phone:** {render_phone(person.phone)}")
        if person.work_phone:
            blocks.append(f"**Work Phone:** {render_phone(person.work_phone)}")
        if person.mobile_phone:
            blocks.append(f"**Mobile Phone:** {render_phone(person.mobile_phone)}")

        usage = usage_plain(person.rta_metrics, rank_from_tags(person.tags))
        if usage:
            blocks.append(f"**Roadmap Usage:** {usage}")

        csz = " ".join(
            p for p in [f"{person.city}," if person.city else "", person.state or "", person.zip_code or ""] if p
        ).strip(", ")
        if person.street_address or csz:
            addr = ", ".join(p for p in [str(person.street_address or ""), csz] if p)
            blocks.append(f"**Location:** {addr}")

        activities = get_person_activity(person_slug)
        if activities:
            act_lines = [f"## Recent Activity ({len(activities)})"]
            for act in activities[:8]:
                ts_str = act.timestamp.strftime("%Y-%m-%d %H:%M")
                preview = (act.preview or act.title).replace("\n", " ").strip()
                act_lines.append(f"- {act.icon} **{ts_str}** — {preview[:90]}")
            blocks.append("\n".join(act_lines))
        else:
            blocks.append("*No recorded activity yet. Press Enter / l to open full workspace.*")

        md_widget.set_markdown("\n\n".join(blocks))


class PeopleSearchView(Container):
    """3-Column Miller People Browser: Context (Segments) | Focus (PersonList) | Content (PersonPreview)."""

    BINDINGS = [
        Binding("[", "focus_context", "Focus Segments", show=False),
        Binding("]", "focus_people", "Focus People", show=False),
        Binding("s", "focus_search", "Search", show=False),
    ]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.template_list = PersonTemplateList(
            id="people-templates-pane", classes="search-pane"
        )
        self.person_list = PersonList(
            id="people-list-pane", classes="search-pane"
        )
        self.person_preview = PersonPreview(
            id="people-preview-pane", classes="search-pane"
        )

    def compose(self) -> ComposeResult:
        with MillerColumns():
            yield self.template_list
            yield self.person_list
            yield self.person_preview

    def action_focus_context(self) -> None:
        self.template_list.focus_list()

    def action_focus_sidebar(self) -> None:
        self.template_list.focus_list()

    def action_focus_people(self) -> None:
        self.person_list.focus_list()

    def action_focus_search(self) -> None:
        self.person_list.action_focus_search()

    def action_reset_view(self) -> None:
        self.person_list.action_reset_view()

    @on(PersonTemplateList.FilterSelected)
    def _on_filter_selected(self, message: PersonTemplateList.FilterSelected) -> None:
        self.person_list.apply_segment_filter(message.template_id, message.query_hint)
        self.call_after_refresh(self.action_focus_people)

    @on(PersonList.PersonHighlighted)
    def _on_person_highlighted(self, message: PersonList.PersonHighlighted) -> None:
        app = cast("CocliApp", self.app)
        if getattr(app.services, "sync_search", False):
            # Avoid disk lookup when unit tests inject synthetic SearchResult mocks without disk files
            self.person_preview.update_person(message.person_slug)
        else:
            self.person_preview.update_person(message.person_slug)

    def get_breadcrumb_locator(self) -> str:
        lv = self.template_list.query_one("#people_template_list", ListView)
        seg = "All People"
        if isinstance(lv.highlighted_child, PersonFilterTemplateItem):
            seg = lv.highlighted_child.template_label

        p_lv = self.person_list.query_one("#person_list_view", ListView)
        idx = p_lv.index
        if isinstance(idx, int) and 0 <= idx < len(self.person_list.filtered_fz_items):
            slug = self.person_list.filtered_fz_items[idx].slug
            if slug:
                return format_locator(
                    ["People", seg, slug],
                    paths.people.entry(slug).path / f"{slug}.md",
                )
        return format_locator(["People", seg], paths.people.path, is_dir_hint=True)

    def on_key(self, event: events.Key) -> None:
        if getattr(self.app, "leader_mode", False) or isinstance(self.app.focused, Input):
            return
        if event.key == "h":
            list_view = self.person_list.query_one("#person_list_view", ListView)
            if list_view.has_focus:
                self.template_list.focus_list()
                event.stop()
                event.prevent_default()
        elif event.key == "l":
            if self.template_list.has_focus_within:
                lv = self.template_list.query_one("#people_template_list", ListView)
                lv.action_select_cursor()
                event.stop()
                event.prevent_default()
