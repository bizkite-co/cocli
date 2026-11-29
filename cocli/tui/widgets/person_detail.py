from __future__ import annotations

import logging
import re
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, cast

from rich.markdown import Markdown as RichMarkdown
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.message import Message
from textual.widgets import DataTable, Input, Label, ListItem, ListView, Markdown, Static

from cocli.application.company_service import (
    get_person_activity,
    resolve_company_slugs_for_person,
)
from cocli.application.roadmap_usage import rank_from_tags, usage_plain
from cocli.core.config import get_editor_command
from cocli.core.paths import paths
from cocli.models.companies.activity import CompanyActivity
from cocli.models.companies.company import Company
from cocli.models.companies.note import Note
from cocli.models.people.person import Person
from cocli.models.phone import format_us_phone, render_phone
from cocli.models.social import SOCIAL_URL_FIELDS
from cocli.utils.open_url import open_local_path, open_url

from ..base import CocliPanel
from .company_detail import (
    PREVIEW_MAX_LINES,
    format_activity_datetime,
    format_activity_preview,
)

if TYPE_CHECKING:
    from ..app import CocliApp

logger = logging.getLogger(__name__)


class PersonOrgItem(ListItem):
    """Organization link row in the left Context column."""

    def __init__(self, company_slug: str, label: str) -> None:
        super().__init__()
        self.company_slug = company_slug
        self.org_label = label

    def compose(self) -> ComposeResult:
        yield Label(self.org_label)


class ActivityContent(Static):
    """Synchronous Rich Markdown renderer for the right-hand Miller Content column.

    Avoids Textual's async Markdown.update() threadpool executor + DOM block
    churn so navigating j/k or Up/Down in the Focus table updates Content on
    the exact same UI frame.
    """

    def __init__(self, source: str = "", *args: Any, **kwargs: Any) -> None:
        self.source = source
        super().__init__(RichMarkdown(source), *args, **kwargs)

    def set_markdown(self, source: str) -> None:
        self.source = source
        self.update(RichMarkdown(source))


class PersonActivityTable(DataTable[Any]):
    """Middle Focus column table: chronological activity timeline for this person."""

    class CursorRowChanged(Message):
        """Posted synchronously whenever the highlighted row index changes."""

        def __init__(self, row: int) -> None:
            super().__init__()
            self.row = row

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
            self.post_message(self.CursorRowChanged(new_coordinate.row))


class PersonDetail(CocliPanel, can_focus=True):
    """3-Column Miller Person Workspace:
    - Left (Context): Sovereign Person profile & linked Works-For Organizations
    - Middle (Focus): Chronological Person Activity Timeline (calls, recordings, emails, notes)
    - Right (Content): Live full-content inspector (email body, call log, recording/transcript)
    """

    DEFAULT_CSS = """
    PersonDetail {
        width: 100%;
        height: 1fr;
    }
    """

    BINDINGS = [
        Binding("h", "miller_left", "Back", show=True, priority=True),
        Binding("escape", "miller_escape", "Back", show=False),
        Binding("alt+s", "navigate_up", "Navigate Up", show=False),
        Binding("l", "miller_right", "Content / Open", show=True),
        Binding("[", "focus_orgs", "Focus Orgs", show=False),
        Binding("]", "focus_timeline", "Focus Activity", show=False),
        Binding("o", "focus_orgs", "Orgs"),
        Binding("O", "open_primary_org", "Open HQ/Org"),
        Binding("i", "edit_person", "Edit Person"),
        Binding("p", "call_person", "Call"),
        Binding("C", "compose_email", "Email"),
        Binding("r", "reply_email", "Reply"),
        Binding("L", "play_recording", "Listen"),
        Binding("T", "transcribe_recording", "Transcript"),
        Binding("a", "add_note", "Add Note"),
        Binding("e", "edit_activity_file", "Edit Note"),
        Binding("w", "open_profile", "Profile URL"),
    ]

    def __init__(
        self,
        person_slug: str,
        name: str | None = None,
        id: str | None = None,
        classes: str | None = None,
    ):
        super().__init__(panel_title="PERSON WORKSPACE", name=name, id=id, classes=classes)
        self.person_slug = person_slug
        self.person: Person | None = Person.get(person_slug)
        self._linked_orgs: list[str] = resolve_company_slugs_for_person(person_slug)
        self._activities: list[CompanyActivity] = get_person_activity(person_slug)
        self.activity_table = PersonActivityTable(id="person-activity-table")

    def compose(self) -> ComposeResult:
        with Horizontal(id="person-miller-container"):
            # Column 1: Context (Person Profile + Employing Organizations)
            with Vertical(id="person-context-col", classes="search-pane"):
                yield Label("CONTEXT · PERSON & ORG", classes="pane-header")
                with VerticalScroll(id="person-context-scroll"):
                    yield Markdown(
                        self._get_person_description(), id="person-description"
                    )
                yield Label("WORKS FOR (o / Enter)", classes="panel-header")
                yield ListView(*self._build_org_items(), id="person-orgs-list")

            # Column 2: Focus (Person Activity Timeline)
            with Vertical(id="person-focus-col", classes="search-pane"):
                yield Label(
                    f"FOCUS · ACTIVITY ({len(self._activities)})",
                    id="person-focus-header",
                    classes="pane-header",
                )
                yield self.activity_table

            # Column 3: Content (Live Full Message / Recording / Transcript Inspector)
            with Vertical(id="person-content-col", classes="search-pane"):
                yield Label(
                    "CONTENT · ACTIVITY INSPECTOR",
                    id="person-content-header",
                    classes="pane-header",
                )
                with VerticalScroll(id="person-content-scroll", can_focus=True):
                    yield ActivityContent(
                        self._initial_content_markdown(),
                        id="person-activity-content",
                    )

    def on_mount(self) -> None:
        self.activity_table.add_column("Date", width=7)
        self.activity_table.add_column("Preview", width=48)
        self._populate_activity_table()
        if self._activities:
            self._render_activity_into_content(self._activities[0])
        self.activity_table.focus()
        self.call_after_refresh(self.activity_table.focus)

    def _build_org_items(self) -> list[PersonOrgItem]:
        items: list[PersonOrgItem] = []
        for slug in self._linked_orgs:
            comp = Company.get(slug)
            if comp and comp.name:
                badge = " (HQ)" if comp.org_class == "formalOrganization" or "hq" in (comp.tags or []) else ""
                label = f"🏢 {comp.name}{badge}"
            else:
                label = f"🏢 {slug}"
            items.append(PersonOrgItem(slug, label))
        return items

    def _populate_activity_table(self) -> None:
        self.activity_table.clear()
        for act in self._activities:
            dt_text = format_activity_datetime(
                act.timestamp, is_scheduled=act.is_scheduled, is_overdue=False
            )
            preview_text = format_activity_preview(act)
            self.activity_table.add_row(
                dt_text, preview_text, height=PREVIEW_MAX_LINES
            )

    def reload(self) -> None:
        """Reread person, relationships, and attributed activities from disk."""
        self.person = Person.get(self.person_slug)
        self._linked_orgs = resolve_company_slugs_for_person(self.person_slug)
        self._activities = get_person_activity(self.person_slug)

        self.query_one("#person-description", Markdown).update(
            self._get_person_description()
        )
        orgs_lv = self.query_one("#person-orgs-list", ListView)
        orgs_lv.clear()
        org_items = self._build_org_items()
        if org_items:
            orgs_lv.extend(org_items)
            orgs_lv.index = 0

        self.query_one("#person-focus-header", Label).update(
            f"FOCUS · ACTIVITY ({len(self._activities)})"
        )
        self._populate_activity_table()
        selected = self._selected_activity()
        if selected:
            self._render_activity_into_content(selected)
        else:
            self.query_one("#person-activity-content", ActivityContent).set_markdown(
                self._initial_content_markdown()
            )

    def _selected_activity(self) -> Optional[CompanyActivity]:
        row = self.activity_table.cursor_row
        if isinstance(row, int) and 0 <= row < len(self._activities):
            return self._activities[row]
        return None

    def _company_slug_for_activity(self, item: Optional[CompanyActivity] = None) -> Optional[str]:
        if item and item.file_path:
            # companies/<slug>/{notes,meetings}/<file>.md
            try:
                return item.file_path.parent.parent.name
            except Exception:
                pass
        if self._linked_orgs:
            return self._linked_orgs[0]
        return None

    def _initial_content_markdown(self) -> str:
        if self._activities:
            return self._format_activity_markdown(self._activities[0])
        if not self.person:
            return "Person not found."
        return (
            f"## {self.person.name or self.person_slug}\n\n"
            "*No activity items recorded yet for this contact.*\n\n"
            "- Press **`p`** to place & log a phone call\n"
            "- Press **`C`** to compose an email\n"
            "- Press **`a`** to add a note\n"
            "- Press **`i`** to edit contact fields\n"
            "- Press **`O`** to open their employing organization"
        )

    def _format_activity_markdown(self, act: CompanyActivity) -> str:
        meta = act.metadata or {}
        ts_str = act.timestamp.strftime("%Y-%m-%d %H:%M:%S UTC")
        comp_slug = self._company_slug_for_activity(act)
        lines: list[str] = [
            f"## {act.icon} {act.title}",
            f"**Timestamp:** {ts_str}",
        ]
        if comp_slug:
            lines.append(f"**Organization:** `{comp_slug}`")

        if act.activity_type == "email":
            direction = str(meta.get("direction") or "email").upper()
            lines.append(f"**Direction:** {direction}")
            if meta.get("from_address"):
                lines.append(f"**From:** `{meta['from_address']}`")
            to_list = meta.get("to_addresses") or []
            if to_list:
                lines.append(f"**To:** {', '.join(f'`{t}`' for t in to_list)}")
        elif act.activity_type == "call":
            if meta.get("disposition"):
                lines.append(f"**Disposition:** {meta['disposition']}")
            if meta.get("phone"):
                lines.append(
                    f"**Phone:** {format_us_phone(str(meta['phone'])) or meta['phone']}"
                )
            if meta.get("contact_name"):
                lines.append(f"**Contact:** {meta['contact_name']}")
            if meta.get("duration_seconds") is not None:
                lines.append(f"**Duration:** {meta['duration_seconds']}s")
            if meta.get("recording_path"):
                lines.append(
                    f"**Recording:** `{meta['recording_path']}` *(press `L` to listen, `T` for transcript)*"
                )

        body = (act.content or "").strip()
        if body:
            lines.append("---\n\n" + body)
        elif meta.get("transcript_path") and comp_slug:
            t_path = paths.companies.entry(comp_slug).path / str(meta["transcript_path"])
            if t_path.exists():
                lines.append("---\n\n### Transcript\n\n" + t_path.read_text(encoding="utf-8").strip())
        else:
            lines.append("---\n\n*(No body text)*")

        return "\n\n".join(lines)

    def _render_activity_into_content(self, act: CompanyActivity) -> None:
        header = self.query_one("#person-content-header", Label)
        header.update(
            f"CONTENT · {act.activity_type.upper()} ({act.timestamp.strftime('%Y-%m-%d %H:%M')})"
        )
        self.query_one("#person-activity-content", ActivityContent).set_markdown(
            self._format_activity_markdown(act)
        )
        self.query_one("#person-content-scroll", VerticalScroll).scroll_home(
            animate=False
        )

    def _sync_content_to_row(self, row: Optional[int]) -> None:
        if isinstance(row, int) and 0 <= row < len(self._activities):
            self._render_activity_into_content(self._activities[row])

    @on(PersonActivityTable.CursorRowChanged)
    def _on_cursor_row_changed(self, event: PersonActivityTable.CursorRowChanged) -> None:
        self._sync_content_to_row(event.row)

    @on(DataTable.RowHighlighted, "#person-activity-table")
    def _on_activity_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self._sync_content_to_row(event.cursor_row)

    @on(DataTable.CellHighlighted, "#person-activity-table")
    def _on_activity_cell_highlighted(self, event: DataTable.CellHighlighted) -> None:
        self._sync_content_to_row(event.coordinate.row)

    @on(DataTable.RowSelected, "#person-activity-table")
    def _on_activity_selected(self, event: DataTable.RowSelected) -> None:
        self.action_miller_right()

    @on(ListView.Selected, "#person-orgs-list")
    def _on_org_selected(self, event: ListView.Selected) -> None:
        event.stop()
        if isinstance(event.item, PersonOrgItem):
            app = cast("CocliApp", self.app)
            app.open_company_detail(event.item.company_slug)

    def action_navigate_up(self) -> None:
        navigate_up = getattr(self.app, "action_navigate_up", None)
        if callable(navigate_up):
            navigate_up()

    def action_miller_left(self) -> None:
        """Miller column left ('h'): Content -> Focus -> Parent screen."""
        content_scroll = self.query_one("#person-content-scroll", VerticalScroll)
        if content_scroll.has_focus or content_scroll.has_focus_within:
            self.activity_table.focus()
            return
        self.action_navigate_up()

    def action_miller_escape(self) -> None:
        content_scroll = self.query_one("#person-content-scroll", VerticalScroll)
        orgs_lv = self.query_one("#person-orgs-list", ListView)
        if content_scroll.has_focus or content_scroll.has_focus_within or orgs_lv.has_focus:
            self.activity_table.focus()
            return
        self.action_navigate_up()

    def action_miller_right(self) -> None:
        """Miller column right ('l'): Context -> open Org; Focus -> focus Content scroll."""
        orgs_lv = self.query_one("#person-orgs-list", ListView)
        if orgs_lv.has_focus:
            orgs_lv.action_select_cursor()
            return
        self.query_one("#person-content-scroll", VerticalScroll).focus()

    def action_focus_orgs(self) -> None:
        orgs_lv = self.query_one("#person-orgs-list", ListView)
        if orgs_lv.children:
            if orgs_lv.index is None:
                orgs_lv.index = 0
            orgs_lv.focus()
        else:
            self.app.notify("No linked organizations for this person", severity="warning")

    def action_focus_timeline(self) -> None:
        self.activity_table.focus()

    def action_open_primary_org(self) -> None:
        if not self._linked_orgs:
            self.app.notify("No linked organization on file", severity="warning")
            return
        app = cast("CocliApp", self.app)
        app.open_company_detail(self._linked_orgs[0])

    def action_edit_person(self) -> None:
        from .edit_contact_modal import EditContactModal

        def _on_dismiss(saved: bool | None) -> None:
            if saved:
                self.reload()

        self.app.push_screen(EditContactModal(person_slug=self.person_slug), _on_dismiss)

    def action_open_profile(self) -> None:
        if not self.person:
            return
        target = self.person.profile_url or self.person.linkedin_url
        if not target:
            self.app.notify("No profile or LinkedIn URL on file", severity="warning")
            return
        if open_url(str(target)):
            self.app.notify(f"Opening {target}")
        else:
            self.app.notify(f"Could not open browser for {target}", severity="error")

    def action_call_person(self) -> None:
        if not self.person:
            return
        phone = self.person.phone or self.person.work_phone or self.person.mobile_phone
        comp_slug = self._company_slug_for_activity()
        if not phone:
            self.app.notify("No phone number on file for this person", severity="warning")
            return
        if not comp_slug:
            self.app.notify("Person must be linked to an organization to log calls", severity="warning")
            return

        async def _run_call() -> None:
            from cocli.core.config import get_campaign
            from cocli.utils.calling_provider import get_calling_provider

            from .call_log_modal import CallLogModal

            cleaned = re.sub(r"\D", "", str(phone))
            if not cleaned.startswith("1") and len(cleaned) == 10:
                cleaned = "1" + cleaned

            provider = get_calling_provider(get_campaign())
            voice_opened = provider.dial(str(phone), get_campaign())
            caller_id = getattr(provider, "caller_id", None)
            call_error = None if voice_opened else getattr(provider, "last_error", None)

            await self.app.push_screen_wait(
                CallLogModal(
                    company_slug=comp_slug,
                    phone=str(phone),
                    caller_id=caller_id,
                    call_error=call_error,
                    person_slug=self.person_slug,
                    contact_name=str(self.person.name or self.person_slug) if self.person else self.person_slug,
                )
            )
            self.reload()

        self.app.run_worker(_run_call())

    def action_compose_email(self) -> None:
        if not self.person:
            return
        comp_slug = self._company_slug_for_activity()
        if not comp_slug:
            self.app.notify("No linked organization for email archival", severity="warning")
            return
        from .email_compose_modal import EmailComposeModal

        to_addr = str(self.person.email or "")
        self.app.push_screen(
            EmailComposeModal(company_slug=comp_slug, to_address=to_addr),
            lambda sent: self.reload() if sent else None,
        )

    def action_reply_email(self) -> None:
        act = self._selected_activity()
        if not act or act.activity_type != "email":
            self.app.notify("Select an email item in Focus to reply", severity="warning")
            return
        comp_slug = self._company_slug_for_activity(act)
        if not comp_slug:
            return
        meta = act.metadata or {}
        to_addr = str(meta.get("from_address") or (self.person.email if self.person else "") or "")
        subject = act.title
        for pfx in ("Email (received):", "Email (sent):", "email received:", "email sent:"):
            if subject.lower().startswith(pfx.lower()):
                subject = subject[len(pfx) :].strip()
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        quoted = "\n".join(f"> {line}" if line else ">" for line in (act.content or "").splitlines())
        from .email_compose_modal import EmailComposeModal

        self.app.push_screen(
            EmailComposeModal(
                company_slug=comp_slug,
                to_address=to_addr,
                subject=subject,
                body=f"\n\n{quoted}" if quoted else "",
            ),
            lambda sent: self.reload() if sent else None,
        )

    def action_play_recording(self) -> None:
        act = self._selected_activity()
        meta = (act.metadata or {}) if act else {}
        rec_rel = meta.get("recording_path")
        comp_slug = self._company_slug_for_activity(act)
        if not rec_rel or not comp_slug:
            self.app.notify("Selected item has no call recording", severity="warning")
            return
        audio_path = paths.companies.entry(comp_slug).path / str(rec_rel)
        if not audio_path.exists():
            self.app.notify(f"Recording file not found: {audio_path}", severity="error")
            return
        if open_local_path(audio_path):
            self.app.notify(f"Playing {audio_path.name}...")
        else:
            self.app.notify("Could not launch audio player", severity="error")

    def action_transcribe_recording(self) -> None:
        act = self._selected_activity()
        meta = (act.metadata or {}) if act else {}
        rec_rel = meta.get("recording_path")
        comp_slug = self._company_slug_for_activity(act)
        if not act or not rec_rel or not comp_slug or not act.file_path:
            self.app.notify("Selected item has no call recording to transcribe", severity="warning")
            return
        company_dir = paths.companies.entry(comp_slug).path
        transcript_rel = meta.get("transcript_path")
        if transcript_rel:
            t_path = company_dir / str(transcript_rel)
            if t_path.exists():
                self.query_one("#person-activity-content", ActivityContent).set_markdown(
                    f"## Transcript — {act.title}\n\n" + t_path.read_text(encoding="utf-8")
                )
                return
        audio_path = company_dir / str(rec_rel)
        if not audio_path.exists():
            self.app.notify(f"Recording file not found: {audio_path}", severity="error")
            return
        self.app.notify("Transcribing recording...")
        self.app.run_worker(self._transcribe_worker(act.file_path, audio_path, company_dir, act))

    async def _transcribe_worker(
        self, note_path: Path, audio_path: Path, company_dir: Path, act: CompanyActivity
    ) -> None:
        import asyncio

        import yaml

        from cocli.application.call_recording_service import save_transcript_activity_note
        from cocli.core.config import get_campaign
        from cocli.core.video.transcriber import WhisperTranscriber

        campaign = get_campaign() or "default"
        try:
            res = await asyncio.to_thread(WhisperTranscriber().transcribe, audio_path, campaign)
        except Exception as exc:
            self.app.notify(f"Transcription failed: {exc}", severity="error")
            return
        text = res.get("whisper") or ""
        if not text:
            self.app.notify("Transcription produced no text", severity="warning")
            return
        rel_transcript = f"recordings/{audio_path.stem}.transcript.md"
        (company_dir / rel_transcript).write_text(text, encoding="utf-8")
        if note_path.exists():
            raw = note_path.read_text(encoding="utf-8")
            if raw.startswith("---") and "---" in raw[3:]:
                parts = raw.split("---", 2)
                fm = yaml.safe_load(parts[1]) or {}
                fm["transcript_path"] = rel_transcript
                fm_s = yaml.dump(fm, sort_keys=False, default_flow_style=False, allow_unicode=True)
                note_path.write_text(f"---\n{fm_s}---\n{parts[2].lstrip()}", encoding="utf-8")
        t_note = save_transcript_activity_note(
            company_dir / "notes",
            act.timestamp,
            str((act.metadata or {}).get("phone") or ""),
            text,
        )
        # Stamp person_slug on transcript note too
        loaded = Note.from_file(t_note)
        if isinstance(loaded, Note):
            loaded.person_slug = self.person_slug
            loaded.to_file(company_dir / "notes")
        self.reload()

    def action_add_note(self) -> None:
        comp_slug = self._company_slug_for_activity()
        if not comp_slug:
            self.app.notify("No linked organization to store note", severity="warning")
            return
        notes_dir = paths.companies.entry(comp_slug).path / "notes"
        note = Note(title=f"Note: {self.person.name if self.person else self.person_slug}", content="", person_slug=self.person_slug)
        note_path = note.to_file(notes_dir)
        self._open_editor(note_path)

    def action_edit_activity_file(self) -> None:
        act = self._selected_activity()
        if not act or not act.file_path or not act.file_path.exists():
            self.app.notify("No editable activity file selected", severity="warning")
            return
        self._open_editor(act.file_path)

    def _open_editor(self, path: Path) -> None:
        editor = get_editor_command() or "nvim"
        try:
            with self.app.suspend():
                subprocess.run([editor, str(path)], check=False)
            self.app.refresh()
            time.sleep(0.05)
            self.reload()
        except Exception as exc:
            self.app.notify(f"Editor failed: {exc}", severity="error")

    def on_key(self, event: events.Key) -> None:
        if getattr(self.app, "leader_mode", False) or isinstance(self.app.focused, Input):
            return
        content_scroll = self.query_one("#person-content-scroll", VerticalScroll)
        orgs_lv = self.query_one("#person-orgs-list", ListView)
        if content_scroll.has_focus:
            if event.key == "j":
                content_scroll.scroll_down()
                event.prevent_default()
                event.stop()
            elif event.key == "k":
                content_scroll.scroll_up()
                event.prevent_default()
                event.stop()
        elif orgs_lv.has_focus:
            if event.key == "j":
                orgs_lv.action_cursor_down()
                event.prevent_default()
                event.stop()
            elif event.key == "k":
                orgs_lv.action_cursor_up()
                event.prevent_default()
                event.stop()
        elif not self.activity_table.has_focus:
            if event.key == "j":
                self.activity_table.focus()
                self.activity_table.action_cursor_down()
                event.prevent_default()
                event.stop()
            elif event.key == "k":
                self.activity_table.focus()
                self.activity_table.action_cursor_up()
                event.prevent_default()
                event.stop()

    def _get_person_description(self) -> str:
        if not self.person:
            return "Person not found."

        description_parts = [f"# {self.person.name}"]
        if self.person.email:
            description_parts.append(f"**Email:** {self.person.email}")
        if self.person.alternate_emails:
            description_parts.append(
                f"**Alternate Emails:** {', '.join(str(e) for e in self.person.alternate_emails)}"
            )
        if self.person.phone:
            description_parts.append(f"**Phone:** {render_phone(self.person.phone)}")
        if self.person.work_phone:
            description_parts.append(f"**Work Phone:** {render_phone(self.person.work_phone)}")
        if self.person.mobile_phone:
            description_parts.append(f"**Mobile Phone:** {render_phone(self.person.mobile_phone)}")
        if self.person.company_name:
            description_parts.append(f"**Company:** {self.person.company_name}")
        if self.person.department:
            description_parts.append(f"**Department:** {self.person.department}")
        if self.person.role:
            description_parts.append(f"**Role:** {self.person.role}")

        usage = usage_plain(self.person.rta_metrics, rank_from_tags(self.person.tags))
        if usage:
            description_parts.append(f"**Roadmap Usage:** {usage}")

        csz = " ".join(
            p
            for p in [
                f"{self.person.city}," if self.person.city else "",
                self.person.state or "",
                self.person.zip_code or "",
            ]
            if p
        ).strip(", ")
        if self.person.street_address or csz:
            addr = ", ".join(p for p in [str(self.person.street_address or ""), csz] if p)
            description_parts.append(f"**Address:** {addr}")

        if self.person.profile_url:
            description_parts.append(f"**Profile:** {self.person.profile_url}")
        for field_name, label in SOCIAL_URL_FIELDS:
            url = getattr(self.person, field_name, None)
            if url:
                description_parts.append(f"**{label}:** {url}")
        if self.person.tags:
            description_parts.append(f"**Tags:** {', '.join(self.person.tags)}")

        if self._linked_orgs:
            description_parts.append(
                f"**Works For (Org):** {', '.join(self._linked_orgs)}"
            )

        return "\n\n".join(description_parts)
