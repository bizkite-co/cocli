from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from textual.reactive import Reactive
from textual.widgets import DataTable

from cocli.application.services import ServiceContainer
from cocli.core.paths import paths
from cocli.models.campaigns.indexes.google_maps_prospect import GoogleMapsProspect
from cocli.models.campaigns.queues.enrichment import EnrichmentTask
from cocli.models.companies.company import Company
from cocli.models.company_name import CompanyName
from cocli.models.phone import PhoneNumber
from cocli.tui.app import CocliApp
from cocli.tui.widgets.application_view import ApplicationView
from cocli.tui.widgets.company_detail import CompanyDetail
from cocli.tui.widgets.miller import MillerFocusTable, SyncMarkdown
from cocli.tui.widgets.queues_view import QueueDetail
from cocli.tui.widgets.stations_browser import StationsBrowserView


def _seed_stations_fixture(tmp_path: Path) -> None:
    # 1. Sovereign Company for 'o' entity jump
    Company(
        name=CompanyName("Acme Flooring"),
        slug="acme-flooring",
        domain="acmeflooring.com",
        org_class="formalOrganization",
        tags=["prospect"],
    ).save()

    # 2. Campaign Queue: enrichment/pending/<shard>/<domain>/task.json
    enr_task = EnrichmentTask(
        domain="acmeflooring.com",
        company_slug="acme-flooring",
        campaign_name="roadmap",
    )
    shard_dir = (
        tmp_path
        / "campaigns"
        / "roadmap"
        / "queues"
        / "enrichment"
        / "pending"
        / "2b"
        / "acmeflooring.com"
    )
    shard_dir.mkdir(parents=True, exist_ok=True)
    (shard_dir / "task.json").write_text(
        json.dumps(enr_task.model_dump(mode="json")), encoding="utf-8"
    )

    # 3. Campaign Index: google_maps_prospects/prospects.usv + datapackage.json + undeclared dir
    idx_dir = tmp_path / "campaigns" / "roadmap" / "indexes" / "google_maps_prospects"
    idx_dir.mkdir(parents=True, exist_ok=True)
    (idx_dir / "wal").mkdir(exist_ok=True)
    (idx_dir / "legacy_drift").mkdir(exist_ok=True)

    p1 = GoogleMapsProspect(
        place_id="ChIJ1111111111111111111111",
        company_slug="acme-flooring",
        company_hash=None,
        name=CompanyName("Acme Flooring"),
        domain="acmeflooring.com",
        email=None,
        phone_1=PhoneNumber.validate("15125550101"),
    )
    p2 = GoogleMapsProspect(
        place_id="ChIJ2222222222222222222222",
        company_slug="zenith-tile",
        company_hash=None,
        name=CompanyName("Zenith Tile Co"),
        domain="zenithtile.com",
        email=None,
        phone_1=PhoneNumber.validate("15125550199"),
    )
    GoogleMapsProspect.save_usv_with_datapackage(
        [p1, p2], idx_dir / "prospects.usv", resource_name="google_maps_prospects"
    )


def test_miller_focus_table_preserves_reactive_cursor_type() -> None:
    """Guard against class-attribute shadowing of Textual DataTable.cursor_type Reactive."""
    assert isinstance(DataTable.__dict__.get("cursor_type"), Reactive)
    assert "cursor_type" not in MillerFocusTable.__dict__
    tbl = MillerFocusTable()
    assert tbl.cursor_type == "row"


@pytest.mark.asyncio
async def test_stations_miller_browser_indexes_usv_grep_schema_and_lineage(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Space s opens the 3-column Stations Miller Browser, drills into google_maps_prospects
    -> prospects.usv, zips USV columns with datapackage.json in Mode 1 (Data), filters rows
    with '/' grep, checks schema hash & conformance in Mode 2 (Schema), and inspects
    StationDecl in Mode 3 (Lineage)."""
    monkeypatch.setattr(paths, "root", tmp_path)
    monkeypatch.setenv("COCLI_DATA_HOME", str(tmp_path))
    _seed_stations_fixture(tmp_path)

    services = ServiceContainer(campaign_name="roadmap", sync_search=True)
    app = CocliApp(services=services, auto_show=False)

    async with app.run_test(size=(150, 42)) as pilot:
        await app.action_show_stations()
        await pilot.pause(0.1)

        sb = app.query_one("#view_stations", StationsBrowserView)
        assert sb.display is True

        # Jump to google_maps_prospects index station
        sb.select_station_by_identity("indexes", "google_maps_prospects")
        await pilot.pause(0.1)

        # Root shows declared phases (wal/, processing/) + prospects.usv + legacy_drift/
        labels = [n.label for n in sb._focus_nodes]
        assert any("wal/" in lbl for lbl in labels)
        assert any("prospects.usv" in lbl for lbl in labels)
        assert any("legacy_drift/" in lbl for lbl in labels)

        # Mode 2 (Schema) reports IN SYNC hash + undeclared-child conformance finding for legacy_drift
        await pilot.press("2")
        await pilot.pause(0.05)
        schema_md = sb.query_one("#stations-inspector-md", SyncMarkdown).source
        assert "Frictionless Data Schema" in schema_md
        assert "IN SYNC" in schema_md
        assert "undeclared-child" in schema_md
        assert "legacy_drift" in schema_md

        # Mode 3 (Lineage) shows Screaming Architecture module & StationDecl
        await pilot.press("3")
        await pilot.pause(0.05)
        lineage_md = sb.query_one("#stations-inspector-md", SyncMarkdown).source
        assert "cocli/station_defs/campaigns/indexes/google_maps_prospects.py" in lineage_md
        assert "prospects-index" in lineage_md
        assert "GoogleMapsProspect" in lineage_md

        # Switch back to Mode 1 (Data), highlight prospects.usv, and drill in with 'l'
        await pilot.press("1")
        usv_idx = next(
            i for i, n in enumerate(sb._focus_nodes) if n.path.name == "prospects.usv"
        )
        sb.focus_table.move_cursor(row=usv_idx)
        sb.focus_table.focus()
        await pilot.pause(0.05)
        await pilot.press("l")
        await pilot.pause(0.1)

        # Focus now lists the 2 streamed USV rows; Content shows Record #1 (Acme Flooring) validated
        assert len(sb._focus_nodes) == 2
        data_md_1 = sb.query_one("#stations-inspector-md", SyncMarkdown).source
        assert "USV Record #1" in data_md_1
        assert "VALID `GoogleMapsProspect`" in data_md_1
        assert "acme-flooring" in data_md_1

        # Move down ('j') -> Content updates synchronously on the UI frame to Record #2 (Zenith Tile)
        await pilot.press("j")
        await pilot.pause(0.05)
        data_md_2 = sb.query_one("#stations-inspector-md", SyncMarkdown).source
        assert "USV Record #2" in data_md_2
        assert "zenith-tile" in data_md_2

        # Grep ('/') for 'acme' -> narrows Focus to 1 row
        await pilot.press("slash")
        await pilot.pause(0.05)
        sb.grep_input.value = "acme"
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert len(sb._focus_nodes) == 1
        assert "acme-flooring" in sb._focus_nodes[0].label

        # Press 'h' once -> clears active grep filter; press 'h' again -> pops back to station root
        await pilot.press("h")
        await pilot.pause(0.05)
        assert len(sb._focus_nodes) == 2
        await pilot.press("h")
        await pilot.pause(0.05)
        assert any("prospects.usv" in n.label for n in sb._focus_nodes)


@pytest.mark.asyncio
async def test_stations_queue_drilldown_and_jump_to_company_detail(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """From QueueDetail ('m') -> opens enrichment queue in StationsBrowserView, drills
    pending/ -> 2b/ -> acmeflooring.com/task.json, validates EnrichmentTask, and jumps
    to CompanyDetail on 'o'."""
    monkeypatch.setattr(paths, "root", tmp_path)
    monkeypatch.setenv("COCLI_DATA_HOME", str(tmp_path))
    _seed_stations_fixture(tmp_path)

    services = ServiceContainer(campaign_name="roadmap", sync_search=True)
    app = CocliApp(services=services, auto_show=False)

    async with app.run_test(size=(150, 42)) as pilot:
        await app.action_show_admin()
        await pilot.pause(0.1)

        app_view = app.query_one(ApplicationView)
        app_view.show_category("queues", focus=False)
        q_detail = app.query_one("#queue_detail", QueueDetail)
        q_detail.update_detail("enrichment")
        q_detail.focus()
        await pilot.pause(0.05)

        # Press 'm' in QueueDetail -> switches to Miller Stations Browser on queues:enrichment
        await pilot.press("m")
        await pilot.pause(0.1)

        sb = app.query_one("#view_stations", StationsBrowserView)
        assert sb.display is True
        assert sb._active_station is not None
        assert sb._active_station.station_id == "queues:enrichment"

        # Drill into pending/ -> 2b/ -> acmeflooring.com/task.json
        await pilot.press("l")  # into pending/
        await pilot.pause(0.05)
        await pilot.press("l")  # into 2b/ (DFQ task.json surfaced directly!)
        await pilot.pause(0.05)

        md = sb.query_one("#stations-inspector-md", SyncMarkdown).source
        assert "VALID `EnrichmentTask`" in md
        assert "acme-flooring" in md

        # Press 'o' -> opens Acme Flooring in CompanyDetail!
        await pilot.press("o")
        await pilot.pause(0.1)
        comp_detail = app.query_one(CompanyDetail)
        assert comp_detail.display is True
        assert comp_detail.company_data["company"]["slug"] == "acme-flooring"
