"""Person model: profile_url field (Mark, 2026-10-09 - a bio/team-page
URL like https://www.higginbotham.com/team/mitchell-gaylord/) and the
get_file_path()/save() contract an editor needs to not duplicate files
on rename."""

from __future__ import annotations

from typing import Any

from cocli.models.company_name import CompanyName
from cocli.models.people.person import Person
from cocli.models.phone import PhoneNumber


def test_profile_url_round_trips_through_save_and_from_file(
    tmp_path: Any, monkeypatch: Any
) -> None:
    from cocli.core.paths import paths

    monkeypatch.setattr(paths, "root", tmp_path)

    person = Person(
        name="Mitch Gaylord",
        slug="mitch-gaylord",
        profile_url="https://www.higginbotham.com/team/mitchell-gaylord/",
    )
    person.save()

    loaded = Person.get("mitch-gaylord")
    assert loaded is not None
    assert loaded.profile_url == "https://www.higginbotham.com/team/mitchell-gaylord/"


def test_get_file_path_returns_the_existing_md_file(tmp_path: Any, monkeypatch: Any) -> None:
    from cocli.core.paths import paths

    monkeypatch.setattr(paths, "root", tmp_path)

    person = Person(name="Mitch Gaylord", slug="mitch-gaylord")
    person.save()

    found = person.get_file_path()
    assert found is not None
    assert found.name == "mitch-gaylord.md"


def test_social_urls_round_trip_and_the_profile_renders_them(
    tmp_path: Any, monkeypatch: Any
) -> None:
    from cocli.core.paths import paths
    from cocli.tui.widgets.person_detail import PersonDetail

    monkeypatch.setattr(paths, "root", tmp_path)
    person = Person(
        name=CompanyName("Richard Bendes"),
        slug="richard-bendes",
        phone=PhoneNumber.validate("15124574000"),
        linkedin_url="https://www.linkedin.com/in/richard-bendes-36630462/",
    )
    person.save()

    loaded = Person.get("richard-bendes")
    assert loaded is not None
    assert loaded.linkedin_url == "https://www.linkedin.com/in/richard-bendes-36630462/"

    detail = PersonDetail(person_slug="richard-bendes")
    detail.person = loaded
    text = detail._get_person_description()
    assert "**Phone:** +1 (512) 457-4000" in text
    assert "https://www.linkedin.com/in/richard-bendes-36630462/" in text
    assert "\n\n**Phone:**" in text
    assert "\n\n**LinkedIn:**" in text


def test_get_file_path_returns_none_before_first_save(tmp_path: Any, monkeypatch: Any) -> None:
    from cocli.core.paths import paths

    monkeypatch.setattr(paths, "root", tmp_path)

    person = Person(name="Nobody Yet", slug="nobody-yet")
    assert person.get_file_path() is None


def test_saving_with_person_file_after_a_name_change_does_not_duplicate_the_file(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """The exact bug an editor would hit without get_file_path(): save()
    with no person_file derives a filename from self.name, so renaming
    then re-saving without pinning the original path leaves both the
    old and new .md files on disk."""
    from cocli.core.paths import paths

    monkeypatch.setattr(paths, "root", tmp_path)

    person = Person(name="Mitch Gaylord", slug="mitch-gaylord")
    person.save()
    original_file = person.get_file_path()
    assert original_file is not None

    renamed = Person(name="Mitchell Gaylord", slug="mitch-gaylord", profile_url="https://x.test")
    renamed.save(person_file=original_file)

    md_files = list(person.get_local_path().glob("*.md"))
    assert len(md_files) == 1

    loaded = Person.get("mitch-gaylord")
    assert loaded is not None
    assert str(loaded.name) == "Mitchell Gaylord"
    assert loaded.profile_url == "https://x.test"


def test_person_department_and_signature_contact_points_round_trip(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """ADR-016: department is distinct from role (job title), and work/mobile
    phones plus alternate_emails round-trip and render in PersonDetail."""
    from cocli.core.paths import paths
    from cocli.tui.widgets.person_detail import PersonDetail

    monkeypatch.setattr(paths, "root", tmp_path)

    person = Person(
        name=CompanyName("Kenny Melton"),
        slug="kenny-melton",
        email="KMelton@higginbotham.com",
        alternate_emails=["KMelton@higginbotham.net"],
        phone=PhoneNumber.validate("817-349-2202"),
        work_phone=PhoneNumber.validate("817-349-2202"),
        mobile_phone=PhoneNumber.validate("817-360-0327"),
        company_name=CompanyName("Higginbotham"),
        department="IT",
        role="Director of Data and Development",
    )
    person.save()

    loaded = Person.get("kenny-melton")
    assert loaded is not None
    assert loaded.department == "IT"
    assert loaded.role == "Director of Data and Development"
    assert str(loaded.email) == "kmelton@higginbotham.com"
    assert [str(e) for e in loaded.alternate_emails] == ["kmelton@higginbotham.net"]
    assert str(loaded.work_phone) == "18173492202"
    assert str(loaded.mobile_phone) == "18173600327"

    detail = PersonDetail(person_slug="kenny-melton")
    detail.person = loaded
    text = detail._get_person_description()
    assert "**Department:** IT" in text
    assert "**Role:** Director of Data and Development" in text
    assert "**Work Phone:** +1 (817) 349-2202" in text
    assert "**Mobile Phone:** +1 (817) 360-0327" in text
    assert "**Alternate Emails:** kmelton@higginbotham.net" in text


def test_org_person_corp_json_schema_is_valid_and_matches_models() -> None:
    """Validate docs/_schema/ontology/org-person-corp.schema.json against ADR-016."""
    import json
    from pathlib import Path

    from cocli.application.relationships import Predicate
    from cocli.models.companies.company import Company
    from cocli.models.people.person import Person
    from cocli.models.wal.relationship import RelationshipRecord

    schema_path = (
        Path(__file__).resolve().parents[2]
        / "docs"
        / "_schema"
        / "ontology"
        / "org-person-corp.schema.json"
    )
    assert schema_path.is_file()
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"

    defs = schema["$defs"]
    assert set(defs["OrgClassification"]["enum"]) == {
        "formalOrganization",
        "organizationalUnit",
        "department",
    }
    assert set(defs["RelationshipPredicate"]["enum"]) == {
        p.value for p in Predicate
    }

    org_props = set(defs["Organization"]["properties"])
    assert org_props.issubset(set(Company.model_fields))

    person_props = set(defs["Person"]["properties"])
    assert person_props.issubset(set(Person.model_fields))

    rel_props = set(defs["RelationshipRecord"]["properties"])
    assert rel_props.issubset(set(RelationshipRecord.model_fields))

