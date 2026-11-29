from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from textual.widgets import Markdown

from cocli.application.company_service import (
    get_company_details_for_view,
    untangle_person_company_activity,
)
from cocli.application.relationship_present import publish_relationship_journal
from cocli.core.paths import paths
from cocli.models.companies.call_note import CallNote
from cocli.models.companies.company import Company
from cocli.models.companies.email_note import EmailNote
from cocli.models.company_name import CompanyName
from cocli.models.email_address import EmailAddress
from cocli.models.people.person import Person
from cocli.models.phone import PhoneNumber
from cocli.models.search import SearchResult
from cocli.tui.app import CocliApp
from cocli.tui.widgets.company_detail import CompanyDetail
from cocli.tui.widgets.edit_contact_modal import EditContactModal
from cocli.tui.widgets.people_search import PeopleSearchView, PreviewMarkdown
from cocli.tui.widgets.person_detail import ActivityContent, PersonDetail


def _seed_higginbotham_and_matt_woodard(tmp_path: Path) -> None:
    # Create sovereign HQ
    Company(
        name=CompanyName("Higginbotham"),
        slug="higginbotham",
        domain="higginbotham.com",
        org_class="formalOrganization",
        tags=["client", "hq", "roadmap"],
    ).save()

    # Create sovereign Person (initially missing rta_metrics, pointing to pseudo-company)
    Person(
        name=CompanyName("Matt Woodard, CFP, CLU"),
        slug="matt-woodard-cfp-clu",
        email=EmailAddress("mwoodard@higginbotham.com"),
        phone=PhoneNumber.validate("17277762353"),
        company_name=CompanyName("Higginbotham Financial - Matt Woodard"),
        role="Advisor / Producer",
        tags=["client", "roadmap"],
    ).save()

    # Create misaligned pseudo-company with rta_metrics, address, email note, and call note
    pseudo_dir = tmp_path / "companies" / "higginbotham-financial-matt-woodard"
    pseudo_dir.mkdir(parents=True)
    (pseudo_dir / "_index.md").write_text(
        "---\n"
        "name: Higginbotham Financial - Matt Woodard\n"
        "domain: higginbotham.com\n"
        "email: mwoodard@higginbotham.net\n"
        "phone_number: '17277762353'\n"
        "street_address: 3939 Tampa Road\n"
        "city: Oldsmar\n"
        "state: FL\n"
        "zip_code: '34677'\n"
        "rta_metrics:\n"
        "  rank: 10\n"
        "  login_count: 52\n"
        "  active_minutes: 640\n"
        "tags:\n"
        "- client\n"
        "- rta-rank-10\n"
        "- testimonial-target\n"
        "---\n",
        encoding="utf-8",
    )

    EmailNote(
        timestamp=datetime(2026, 10, 15, 14, 0, 0, tzinfo=UTC),
        title="Testimonial Follow-Up",
        direction="sent",
        from_address="mark@bizkite.co",
        to_addresses=["mwoodard@higginbotham.com"],
        content="Hi Matt, thanks for being a top Roadmap user!",
    ).to_file(pseudo_dir / "notes")

    CallNote(
        timestamp=datetime(2026, 10, 18, 16, 30, 0, tzinfo=UTC),
        title="Call Log: Reached",
        disposition="Interested",
        phone="17277762353",
        content="Spoke with Matt about Oldsmar advisory team.",
    ).to_file(pseudo_dir / "notes")

    # Untangle into Higginbotham HQ and publish relationship symlinks
    res = untangle_person_company_activity(
        source_company_slug="higginbotham-financial-matt-woodard",
        target_company_slug="higginbotham",
        person_slug="matt-woodard-cfp-clu",
        contact_name="Matt Woodard, CFP, CLU",
        retire_source=True,
    )
    assert res["source_removed"] is True
    assert res["notes_moved"] == 2
    publish_relationship_journal(data_root=tmp_path)


@pytest.mark.asyncio
async def test_company_contacts_enter_navigates_to_miller_person_workspace_no_popup(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Selecting Matt Woodard in Higginbotham (HQ) Contacts navigates to the 3-column
    Miller PersonDetail workspace (no popup), shows live activity in Content on j/k,
    and returns to CompanyDetail Contacts on h."""
    monkeypatch.setattr(paths, "root", tmp_path)
    monkeypatch.setenv("COCLI_DATA_HOME", str(tmp_path))
    _seed_higginbotham_and_matt_woodard(tmp_path)

    # Verify lossless Person migration (rta_metrics, alternate_emails, address, company_name)
    migrated = Person.get("matt-woodard-cfp-clu")
    assert migrated is not None
    assert str(migrated.company_name) == "Higginbotham"
    assert migrated.rta_metrics is not None
    assert migrated.rta_metrics["rank"] == 10
    assert "mwoodard@higginbotham.net" in [str(e) for e in migrated.alternate_emails]
    assert migrated.city == "Oldsmar"

    company_data = get_company_details_for_view("higginbotham")
    assert company_data is not None

    app = CocliApp(auto_show=False)
    async with app.run_test(size=(140, 40)) as pilot:
        detail = CompanyDetail(company_data)
        await app.query_one("#app_content").mount(detail)
        await pilot.pause()

        # Focus Contacts quadrant and press Enter on Matt Woodard
        detail.contacts_table.focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        # Must NOT open EditContactModal popup; must mount 3-column Miller PersonDetail
        assert not isinstance(app.screen, EditContactModal)
        person_detail = app.query_one(PersonDetail)
        assert person_detail.display is True
        assert person_detail.person_slug == "matt-woodard-cfp-clu"

        # Column 1 (Context): Person description + Roadmap Usage + Works For org (no duplicate Activity History)
        ctx_md = person_detail.query_one("#person-description", Markdown).source
        assert "Matt Woodard, CFP, CLU" in ctx_md
        assert "Rank #10" in ctx_md
        assert "**Works For (Org):** higginbotham" in ctx_md
        assert "## Activity History" not in ctx_md

        # Column 2 (Focus): 2 activity items; Column 3 (Content): newest call shown first
        assert person_detail.activity_table.row_count == 2
        content_md_1 = person_detail.query_one(
            "#person-activity-content", ActivityContent
        ).source
        assert "Spoke with Matt about Oldsmar advisory team." in content_md_1

        # Move down ('j') in Focus -> Content column live-updates synchronously to the email body!
        await pilot.press("j")
        await pilot.pause()
        content_md_2 = person_detail.query_one(
            "#person-activity-content", ActivityContent
        ).source
        assert "Hi Matt, thanks for being a top Roadmap user!" in content_md_2

        # Move back up ('up' arrow) -> Content column live-updates back to the call note!
        await pilot.press("up")
        await pilot.pause()
        content_md_3 = person_detail.query_one(
            "#person-activity-content", ActivityContent
        ).source
        assert "Spoke with Matt about Oldsmar advisory team." in content_md_3

        # Press 'h' -> returns cleanly to Higginbotham (HQ) CompanyDetail Contacts table
        await pilot.press("h")
        await pilot.pause()
        assert not list(app.query(PersonDetail))
        assert detail.display is True
        assert detail.contacts_table.has_focus


@pytest.mark.asyncio
async def test_people_miller_browser_and_jump_to_org(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Space p opens the 3-column PeopleSearchView (Context | Focus | Content) with live preview,
    drills into PersonDetail on 'l', and jumps to employing CompanyDetail on 'O'."""
    from cocli.application.services import ServiceContainer

    monkeypatch.setattr(paths, "root", tmp_path)
    monkeypatch.setenv("COCLI_DATA_HOME", str(tmp_path))
    _seed_higginbotham_and_matt_woodard(tmp_path)

    services = ServiceContainer(
        search_service=MagicMock(
            return_value=[
                SearchResult(
                    name=CompanyName("Matt Woodard, CFP, CLU"),
                    slug="matt-woodard-cfp-clu",
                    type="person",
                    unique_id="matt-woodard-cfp-clu",
                    tags=["client", "roadmap"],
                    display="PERSON:Matt Woodard, CFP, CLU",
                )
            ]
        ),
        sync_search=True,
    )
    app = CocliApp(services=services, auto_show=False)
    async with app.run_test(size=(140, 40)) as pilot:
        await app.action_show_people()
        await pilot.pause(0.2)

        people_view = app.query_one(PeopleSearchView)
        assert people_view.display is True
        preview_md = people_view.query_one("#person_preview_md", PreviewMarkdown).source
        assert "Matt Woodard, CFP, CLU" in preview_md
        assert "Recent Activity (2)" in preview_md

        # Drill into PersonDetail with 'l'
        await pilot.press("l")
        await pilot.pause(0.2)
        person_detail = app.query_one(PersonDetail)
        assert person_detail.display is True

        # Jump from PersonDetail to employing CompanyDetail ('O')
        await pilot.press("O")
        await pilot.pause(0.2)
        comp_detail = app.query_one(CompanyDetail)
        assert comp_detail.display is True
        assert comp_detail.company_data["company"]["slug"] == "higginbotham"
