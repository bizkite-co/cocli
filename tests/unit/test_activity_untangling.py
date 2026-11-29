from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from cocli.application.call_recording_service import sync_twilio_recordings
from cocli.application.company_service import (
    find_company_and_person_by_phone,
    find_company_by_phone,
    get_company_activity,
    get_person_activity,
    untangle_person_company_activity,
)
from cocli.application.relationship_present import publish_relationship_journal
from cocli.application.relationships import Predicate
from cocli.core.cache import build_cache
from cocli.core.constants import UNIT_SEP
from cocli.core.paths import paths
from cocli.core.relationship_log import open_relationship_log
from cocli.models.companies.call_note import CallNote
from cocli.models.companies.company import Company
from cocli.models.companies.email_note import EmailNote
from cocli.models.companies.meeting import Meeting
from cocli.models.companies.note import Note
from cocli.models.company_name import CompanyName
from cocli.models.email_address import EmailAddress
from cocli.models.people.person import Person
from cocli.models.phone import PhoneNumber
from cocli.models.wal.relationship import RelationshipRecord
from cocli.tui.widgets.person_detail import PersonDetail


def test_tier1_activity_models_person_slug_roundtrip(tmp_path: Path) -> None:
    """Tier 1: Verify person_slug round-trips through CallNote, EmailNote, Meeting, and Note."""
    notes_dir = tmp_path / "notes"
    meetings_dir = tmp_path / "meetings"
    ts = datetime(2026, 10, 12, 16, 15, 0, tzinfo=UTC)

    # 1. CallNote with person_slug
    call = CallNote(
        timestamp=ts,
        title="Call Log: No Answer",
        disposition="No Answer",
        phone="15124574000",
        contact_name="Richard Bendes",
        person_slug="richard-bendes",
        content="Left voicemail.",
    )
    call_path = call.to_file(notes_dir)
    loaded_call = CallNote.from_file(call_path)
    assert loaded_call is not None
    assert loaded_call.person_slug == "richard-bendes"
    assert loaded_call.contact_name == "Richard Bendes"

    poly_call = Note.from_file(call_path)
    assert isinstance(poly_call, CallNote)
    assert poly_call.person_slug == "richard-bendes"

    # 2. EmailNote with person_slug
    email = EmailNote(
        timestamp=ts,
        title="Roadmap Inquiry",
        direction="sent",
        from_address="mark@bizkite.co",
        to_addresses=["rbendes@higginbotham.net"],
        person_slug="richard-bendes",
        content="Checking in on roadmap.",
    )
    email_path = email.to_file(notes_dir)
    loaded_email = EmailNote.from_file(email_path)
    assert loaded_email is not None
    assert loaded_email.person_slug == "richard-bendes"

    poly_email = Note.from_file(email_path)
    assert isinstance(poly_email, EmailNote)
    assert poly_email.person_slug == "richard-bendes"

    # 3. General Note with person_slug
    note = Note(
        timestamp=ts,
        title="Transcript: (512) 457-4000",
        content="Automated voicemail greeting.",
        person_slug="richard-bendes",
    )
    note_path = note.to_file(notes_dir)
    loaded_note = Note.from_file(note_path)
    assert isinstance(loaded_note, Note)
    assert loaded_note.person_slug == "richard-bendes"

    # 4. Meeting with person_slug
    mtg = Meeting(
        timestamp=ts,
        title="Logged Call: No Answer",
        type="phone-call",
        person_slug="richard-bendes",
        content="Phone: 15124574000",
    )
    mtg_path = mtg.to_file(meetings_dir)
    loaded_mtg = Meeting.from_file(mtg_path)
    assert loaded_mtg is not None
    assert loaded_mtg.person_slug == "richard-bendes"

    # 5. Legacy note without person_slug loads with person_slug=None and omits it on save
    legacy_call = CallNote(
        timestamp= datetime(2026, 10, 11, 12, 0, 0, tzinfo=UTC),
        title="Legacy Call",
        disposition="Voicemail",
        phone="18173476956",
    )
    legacy_path = legacy_call.to_file(notes_dir)
    assert "person_slug" not in legacy_path.read_text(encoding="utf-8")
    reloaded_legacy = CallNote.from_file(legacy_path)
    assert reloaded_legacy is not None
    assert reloaded_legacy.person_slug is None


def test_tier2_find_company_by_phone_guards_person_and_place_id(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Tier 2: Verify find_company_by_phone never returns a person_slug or place_id as company_slug."""
    monkeypatch.setattr(paths, "root", tmp_path)
    monkeypatch.setenv("COCLI_DATA_HOME", str(tmp_path))

    # Create sovereign company Higginbotham
    comp_dir = tmp_path / "companies" / "higginbotham"
    comp = Company(
        name=CompanyName("Higginbotham"),
        slug="higginbotham",
        domain="higginbotham.com",
        org_class="formalOrganization",
        phone_number=PhoneNumber.validate("18173476956"),
        tags=["roadmap"],
    )
    comp.save()

    # Create sovereign person Richard Bendes with work_phone and mobile_phone
    person = Person(
        name=CompanyName("Richard Bendes"),
        slug="richard-bendes",
        email=EmailAddress("rbendes@higginbotham.net"),
        company_name=CompanyName("Higginbotham"),
        department="IT",
        role="IT Infrastructure",
        phone=PhoneNumber.validate("15125831503"),
        work_phone=PhoneNumber.validate("15124574000"),
        mobile_phone=PhoneNumber.validate("15125831503"),
        tags=["roadmap"],
    )
    person.save()

    # Create an unlinked person to ensure unlinked person never returns person_slug as company_slug
    solo = Person(
        name=CompanyName("Solo Contact"),
        slug="solo-contact",
        phone=PhoneNumber.validate("19995550199"),
        tags=["roadmap"],
    )
    solo.save()

    # Record worksFor relationship in wal/relationships/ and publish symlinks
    log = open_relationship_log()
    log.append(
        RelationshipRecord(
            timestamp="2026-10-10T22:55:27Z",
            node_id="test-node",
            relationship_id="rel_rb_higginbotham",
            subject_type="person",
            subject="richard-bendes",
            predicate=Predicate.WORKS_FOR.value,
            object_type="company",
            object_key="higginbotham",
            is_primary=True,
            source="manual",
            method="cli_person_add",
            observed_at="2026-10-10T22:55:27Z",
            campaign_name="roadmap",
        )
    )
    publish_relationship_journal(data_root=tmp_path)
    build_cache(campaign="roadmap")

    # 1. Lookup by Richard Bendes' cached phone (15125831503) resolves to ('higginbotham', 'richard-bendes')
    comp_slug, person_slug = find_company_and_person_by_phone(
        "+15125831503", campaign_name="roadmap"
    )
    assert comp_slug == "higginbotham"
    assert person_slug == "richard-bendes"
    assert find_company_by_phone("+15125831503", campaign_name="roadmap") == "higginbotham"

    # 2. Lookup by Richard Bendes' work_phone (15124574000) resolves to ('higginbotham', 'richard-bendes')
    comp_slug2, person_slug2 = find_company_and_person_by_phone(
        "+15124574000", campaign_name="roadmap"
    )
    assert comp_slug2 == "higginbotham"
    assert person_slug2 == "richard-bendes"

    # 3. Lookup by unlinked person's phone returns (None, 'solo-contact'), NEVER 'solo-contact' as company_slug
    solo_comp, solo_person = find_company_and_person_by_phone(
        "+19995550199", campaign_name="roadmap"
    )
    assert solo_comp is None
    assert solo_person == "solo-contact"
    assert find_company_by_phone("+19995550199", campaign_name="roadmap") is None

    # 4. Lookup in prospects.usv returns column 1 (slug), never column 0 (ChIJ... place_id)
    prospects_dir = (
        tmp_path / "campaigns" / "roadmap" / "indexes" / "google_maps_prospects"
    )
    prospects_dir.mkdir(parents=True, exist_ok=True)
    prospects_row = UNIT_SEP.join(
        [
            "ChIJ1234567890abcdef",
            "acme-branch-austin",
            "Acme Branch Austin",
            "office",
            "",
            "100 Congress Ave",
            "Austin",
            "TX",
            "78701",
            "15129998877",
        ]
    )
    (prospects_dir / "prospects.usv").write_text(prospects_row + "\n", encoding="utf-8")

    p_comp, p_person = find_company_and_person_by_phone(
        "+15129998877", campaign_name="roadmap"
    )
    assert p_comp == "acme-branch-austin"
    assert p_comp != "ChIJ1234567890abcdef"
    assert p_person is None

    # 5. sync_twilio_recordings attributes CallNote to Richard Bendes under companies/higginbotham/
    mock_provider = MagicMock()
    mock_provider.is_configured.return_value = True
    mock_provider.fetch_calls.side_effect = lambda limit=50, parent_call_sid=None: (
        [{"sid": "CA_PARENT_1", "parent_call_sid": None, "start_time": "2026-10-12T16:15:39Z"}]
        if parent_call_sid is None
        else [{"sid": "CA_CHILD_1", "to": "+15124574000"}]
    )
    mock_provider.fetch_recordings.return_value = [
        {"sid": "RE_TEST_123", "duration": "24", "date_created": "2026-10-12T16:15:39Z"}
    ]

    def _fake_download(rec_sid: str, dest: Path) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"RIFF....WAVE")
        return True

    mock_provider.download_recording.side_effect = _fake_download

    sync_res = sync_twilio_recordings(provider=mock_provider, campaign_name="roadmap")
    assert sync_res.synced_count == 1
    assert not (tmp_path / "companies" / "richard-bendes").exists()
    assert (comp_dir / "recordings" / "RE_TEST_123.wav").exists()

    created_note = CallNote.from_file(sync_res.notes_created[0])
    assert created_note is not None
    assert created_note.person_slug == "richard-bendes"
    assert created_note.contact_name == "Richard Bendes"


def test_tier3_untangle_person_company_activity_and_person_detail(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Tier 3: Verify untangle_person_company_activity merges & attributes history and emits S3 sync keys."""
    monkeypatch.setattr(paths, "root", tmp_path)
    monkeypatch.setenv("COCLI_DATA_HOME", str(tmp_path))

    # Create target company Higginbotham
    Company(
        name=CompanyName("Higginbotham"),
        slug="higginbotham",
        domain="higginbotham.com",
        org_class="formalOrganization",
    ).save()

    # Create person Richard Bendes and link to Higginbotham
    Person(
        name=CompanyName("Richard Bendes"),
        slug="richard-bendes",
        email=EmailAddress("rbendes@higginbotham.net"),
        company_name=CompanyName("Higginbotham"),
        department="IT",
        phone=PhoneNumber.validate("15125831503"),
        work_phone=PhoneNumber.validate("15124574000"),
    ).save()

    log = open_relationship_log()
    log.append(
        RelationshipRecord(
            timestamp="2026-10-10T22:55:27Z",
            node_id="test-node",
            relationship_id="rel_rb_hq",
            subject_type="person",
            subject="richard-bendes",
            predicate=Predicate.WORKS_FOR.value,
            object_type="company",
            object_key="higginbotham",
            is_primary=True,
            source="manual",
            method="cli_person_add",
            observed_at="2026-10-10T22:55:27Z",
            campaign_name="roadmap",
        )
    )
    publish_relationship_journal(data_root=tmp_path)

    # Create pseudo-company higginbotham-richard-bendes with notes, meetings, and recordings
    pseudo_dir = tmp_path / "companies" / "higginbotham-richard-bendes"
    (pseudo_dir / "recordings").mkdir(parents=True)
    (pseudo_dir / "_index.md").write_text("---\nname: Higginbotham - Richard Bendes\n---\n")
    (pseudo_dir / "recordings" / "RE_DUP_1.wav").write_bytes(b"WAV1")

    ts = datetime(2026, 10, 12, 16, 15, 39, tzinfo=UTC)
    CallNote(
        timestamp=ts,
        title="Call Recording: (512) 457-4000",
        disposition="Recorded",
        phone="+15124574000",
        call_sid="CA_1",
        recording_sid="RE_DUP_1",
        recording_path="recordings/RE_DUP_1.wav",
    ).to_file(pseudo_dir / "notes")
    Meeting(
        timestamp=ts,
        title="Logged Call: No Answer",
        type="phone-call",
        content="Phone: 15124574000",
    ).to_file(pseudo_dir / "meetings")

    # Create phantom company richard-bendes (no _index.md) with duplicate recording
    phantom_dir = tmp_path / "companies" / "richard-bendes"
    (phantom_dir / "recordings").mkdir(parents=True)
    (phantom_dir / "recordings" / "RE_DUP_1.wav").write_bytes(b"WAV1")
    CallNote(
        timestamp=ts,
        title="Call Recording: (512) 457-4000",
        disposition="Recorded",
        phone="+15124574000",
        call_sid="CA_1",
        recording_sid="RE_DUP_1",
        recording_path="recordings/RE_DUP_1.wav",
    ).to_file(phantom_dir / "notes")

    # Untangle pseudo-company into higginbotham and retire pseudo-company
    res1 = untangle_person_company_activity(
        source_company_slug="higginbotham-richard-bendes",
        target_company_slug="higginbotham",
        person_slug="richard-bendes",
        contact_name="Richard Bendes",
        retire_source=True,
    )
    assert res1["notes_moved"] == 1
    assert res1["meetings_moved"] == 1
    assert res1["recordings_moved"] == 1
    assert res1["source_removed"] is True
    assert "companies/higginbotham/" in res1["s3_push_prefixes"]
    assert "companies/higginbotham-richard-bendes/" in res1["s3_delete_prefixes"]
    assert not pseudo_dir.exists()

    # Untangle phantom directory into higginbotham (should deduplicate recording and note, and remove phantom)
    res2 = untangle_person_company_activity(
        source_company_slug="richard-bendes",
        target_company_slug="higginbotham",
        person_slug="richard-bendes",
        contact_name="Richard Bendes",
    )
    assert res2["notes_deduped"] == 1
    assert res2["recordings_deduped"] == 1
    assert res2["source_removed"] is True
    assert "companies/richard-bendes/" in res2["s3_delete_prefixes"]
    assert not phantom_dir.exists()

    # Verify get_company_activity and get_person_activity
    comp_acts = get_company_activity("higginbotham", include_scheduled=False)
    assert len(comp_acts) == 1
    assert comp_acts[0].metadata["person_slug"] == "richard-bendes"
    assert comp_acts[0].metadata["contact_name"] == "Richard Bendes"

    person_acts = get_person_activity("richard-bendes")
    assert len(person_acts) == 1
    assert person_acts[0].title == "Call Recording: (512) 457-4000"

    # Verify PersonDetail renders Works For in Context without duplicating Activity History,
    # and populates activities in the Focus/Content columns
    detail = PersonDetail("richard-bendes")
    md_text = detail._get_person_description()
    assert "**Works For (Org):** higginbotham" in md_text
    assert "## Activity History" not in md_text
    assert len(detail._activities) == 1
    assert "Call Recording: (512) 457-4000" in detail._initial_content_markdown()
