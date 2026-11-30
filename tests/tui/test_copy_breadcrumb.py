from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cocli.application.company_service import get_company_details_for_view
from cocli.application.services import ServiceContainer
from cocli.core.paths import paths
from cocli.models.campaigns.indexes.google_maps_prospect import GoogleMapsProspect
from cocli.models.campaigns.queues.enrichment import EnrichmentTask
from cocli.models.companies.call_note import CallNote
from cocli.models.companies.company import Company
from cocli.models.company_name import CompanyName
from cocli.models.email_address import EmailAddress
from cocli.models.people.person import Person
from cocli.models.phone import PhoneNumber
from cocli.tui.app import CocliApp
from cocli.tui.widgets.company_detail import CompanyDetail
from cocli.tui.widgets.person_detail import PersonDetail
from cocli.tui.widgets.stations_browser import StationsBrowserView


def _seed_breadcrumb_world(tmp_path: Path) -> None:
    Company(
        name=CompanyName("Higginbotham"),
        slug="higginbotham",
        domain="higginbotham.com",
        org_class="formalOrganization",
        tags=["client", "hq"],
    ).save()

    Person(
        name=CompanyName("Matt Woodard"),
        slug="matt-woodard",
        email=EmailAddress("mwoodard@higginbotham.com"),
        phone=PhoneNumber.validate("17277762353"),
        company_name=CompanyName("Higginbotham"),
        role="Advisor",
    ).save()

    contacts_dir = tmp_path / "companies" / "higginbotham" / "contacts"
    contacts_dir.mkdir(parents=True, exist_ok=True)
    (contacts_dir / "matt-woodard").symlink_to(
        tmp_path / "people" / "matt-woodard"
    )

    CallNote(
        timestamp=datetime(2026, 11, 20, 15, 0, 0, tzinfo=UTC),
        title="Call Log: Reached",
        disposition="Interested",
        phone="17277762353",
        person_slug="matt-woodard",
        content="Discussed Q4 renewal.",
    ).to_file(tmp_path / "companies" / "higginbotham" / "notes")

    idx_dir = tmp_path / "campaigns" / "roadmap" / "indexes" / "google_maps_prospects"
    idx_dir.mkdir(parents=True, exist_ok=True)
    p1 = GoogleMapsProspect(
        place_id="ChIJ1111111111111111111111",
        company_slug="higginbotham",
        company_hash=None,
        name=CompanyName("Higginbotham"),
        domain="higginbotham.com",
        email=None,
        phone_1=PhoneNumber.validate("17277762353"),
    )
    GoogleMapsProspect.save_usv_with_datapackage(
        [p1], idx_dir / "prospects.usv", resource_name="google_maps_prospects"
    )

    enr_task = EnrichmentTask(
        domain="higginbotham.com",
        company_slug="higginbotham",
        campaign_name="roadmap",
    )
    shard_dir = (
        tmp_path
        / "campaigns"
        / "roadmap"
        / "queues"
        / "enrichment"
        / "pending"
        / "a1"
        / "higginbotham.com"
    )
    shard_dir.mkdir(parents=True, exist_ok=True)
    (shard_dir / "task.json").write_text(
        json.dumps(enr_task.model_dump(mode="json")), encoding="utf-8"
    )


@pytest.mark.asyncio
async def test_copy_breadcrumb_across_stations_usv_schema_and_grep_input_safety(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Pressing 'Y' and 'Space y' copies accurate breadcrumbs + relative data paths
    (including #L1 for USV rows and datapackage.json in Schema mode), without
    stealing uppercase 'Y' inside an open Input."""
    monkeypatch.setattr(paths, "root", tmp_path)
    monkeypatch.setenv("COCLI_DATA_HOME", str(tmp_path))
    _seed_breadcrumb_world(tmp_path)

    services = ServiceContainer(campaign_name="roadmap", sync_search=True)
    app = CocliApp(services=services, auto_show=False)
    copied: list[str] = []

    async with app.run_test(size=(150, 42)) as pilot:
        with patch.object(app, "copy_to_clipboard", side_effect=copied.append):
            await app.action_show_stations()
            await pilot.pause(0.1)

            sb = app.query_one("#view_stations", StationsBrowserView)
            sb.select_station_by_identity("indexes", "google_maps_prospects")
            await pilot.pause(0.05)

            # 1. Mode 2 (Schema): 'Y' copies schema breadcrumb pointing at datapackage.json
            await pilot.press("2")
            await pilot.press("Y")
            await pilot.pause(0.05)
            assert copied[-1] == (
                "Stations > indexes:google_maps_prospects (schema) "
                "[data/campaigns/roadmap/indexes/google_maps_prospects/datapackage.json]"
            )

            # 2. Mode 1 (Data): drill into prospects.usv and press 'Y' on Row #1
            await pilot.press("1")
            usv_idx = next(
                i
                for i, n in enumerate(sb._focus_nodes)
                if n.path.name == "prospects.usv"
            )
            sb.focus_table.move_cursor(row=usv_idx)
            sb.focus_table.focus()
            await pilot.press("l")
            await pilot.pause(0.05)

            await pilot.press("Y")
            await pilot.pause(0.05)
            assert copied[-1] == (
                "Stations > indexes:google_maps_prospects > prospects.usv#L1 (higginbotham) "
                "[data/campaigns/roadmap/indexes/google_maps_prospects/prospects.usv#L1]"
            )

            # 3. Open '/' grep Input and type 'Y' -> must type into Input, NOT trigger copy!
            prev_count = len(copied)
            await pilot.press("slash")
            await pilot.pause(0.05)
            await pilot.press("Y")
            await pilot.pause(0.05)
            assert sb.grep_input.value == "Y"
            assert len(copied) == prev_count
            await pilot.press("escape")
            await pilot.pause(0.05)

            # 4. 'Space y' leader shortcut also copies the breadcrumb
            await pilot.press("space")
            await pilot.press("y")
            await pilot.pause(0.05)
            assert len(copied) == prev_count + 1
            assert copied[-1].endswith("prospects.usv#L1]")


@pytest.mark.asyncio
async def test_copy_breadcrumb_company_contacts_and_person_activity(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Pressing 'Y' on CompanyDetail Contacts and inside PersonDetail copies the
    focused contact/activity trail and underlying markdown file path."""
    monkeypatch.setattr(paths, "root", tmp_path)
    monkeypatch.setenv("COCLI_DATA_HOME", str(tmp_path))
    _seed_breadcrumb_world(tmp_path)

    company_data = get_company_details_for_view("higginbotham")
    assert company_data is not None

    services = ServiceContainer(campaign_name="roadmap", sync_search=True)
    app = CocliApp(services=services, auto_show=False)
    copied: list[str] = []

    async with app.run_test(size=(150, 42)) as pilot:
        with patch.object(app, "copy_to_clipboard", side_effect=copied.append):
            detail = CompanyDetail(company_data)
            await app.query_one("#app_content").mount(detail)
            await pilot.pause(0.05)

            # Focus Contacts table -> 'Y' copies Company > Contacts > matt-woodard
            detail.contacts_table.focus()
            await pilot.pause(0.05)
            await pilot.press("Y")
            await pilot.pause(0.05)
            assert copied[-1] == (
                "Companies > higginbotham > Contacts > matt-woodard "
                "[data/people/matt-woodard/matt-woodard.md]"
            )

            # Drill into PersonDetail -> 'Y' copies People > matt-woodard > Activity + note file path
            await pilot.press("enter")
            await pilot.pause(0.1)
            assert app.query_one(PersonDetail).person_slug == "matt-woodard"

            await pilot.press("Y")
            await pilot.pause(0.05)
            assert copied[-1].startswith(
                "People > matt-woodard > Activity: 2026-11-20 Call Log: Reached "
                "[data/companies/higginbotham/notes/"
            )
            assert copied[-1].endswith(".md]")
