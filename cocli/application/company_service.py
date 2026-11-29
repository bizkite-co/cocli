from __future__ import annotations

import datetime
import logging
import re
from pathlib import Path
from typing import Any, Optional

from ..core.s3_company_manager import S3CompanyManager
from ..core.website_cache import WebsiteCache  # Corrected import
from ..models.companies.activity import CompanyActivity
from ..models.companies.company import Company
from ..models.companies.meeting import Meeting
from ..models.companies.note import Note
from ..models.companies.website import Website
from ..models.people.person import Person

logger = logging.getLogger(__name__)


def _read_maps_enrichment_row(path: Path) -> Optional[dict[str, str]]:
    """Parse companies/<slug>/enrichments/google_maps.usv (header or headerless)."""
    from io import StringIO

    from cocli.models.campaigns.indexes.google_maps_prospect import GoogleMapsProspect
    from cocli.utils.usv_utils import USVDictReader

    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return None
    first = text.splitlines()[0]
    buf = StringIO(text)
    if first.startswith("ChIJ"):
        reader = USVDictReader(buf, fieldnames=list(GoogleMapsProspect.model_fields.keys()))
    else:
        reader = USVDictReader(buf)
    return next(iter(reader), None)


def _load_website_md(path: Path) -> Optional[Website]:
    data = Website.read_existing_frontmatter(path)
    if not data:
        return None
    try:
        return Website.model_validate(data)
    except Exception as e:
        logger.warning("Could not load website enrichment %s: %s", path, e)
        return None


def _website_emails_as_contacts(website: Website) -> list[dict[str, Any]]:
    """Website scrape emails/personnel as contact rows (not Person records)."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    contexts = website.email_contexts or {}

    from ..core.suspicious_email import classify_scraped_email

    for person in website.personnel or []:
        if not isinstance(person, dict):
            continue
        email = str(person.get("email") or "").strip()
        key = email.lower()
        if email and classify_scraped_email(email):
            continue
        if key:
            seen.add(key)
        rows.append(
            {
                "name": str(person.get("name") or "").strip(),
                "role": str(
                    person.get("title")
                    or person.get("role")
                    or contexts.get(email)
                    or "website"
                ).strip(),
                "email": email,
                "source": "website",
            }
        )

    for raw in website.all_emails or []:
        email = str(raw).strip()
        key = email.lower()
        if not email or key in seen or classify_scraped_email(email):
            continue
        seen.add(key)
        rows.append(
            {
                "name": "",
                "role": str(contexts.get(email) or contexts.get(key) or "website"),
                "email": email,
                "source": "website",
            }
        )

    primary = str(website.email or "").strip()
    if primary and classify_scraped_email(primary):
        primary = ""
    if primary and primary.lower() not in seen:
        rows.append(
            {
                "name": "",
                "role": str(contexts.get(primary) or "website"),
                "email": primary,
                "source": "website",
            }
        )
    return rows


async def update_company_from_website_data(
    company: Company, website_data: Website, campaign: Optional[Any] = None
) -> bool:
    """
    Updates a Company record with data from a website scrape.
    Handles redirects by updating website_url and ensures clean emails.
    Returns True if the company was modified and saved.
    """
    modified = False

    # 1. Handle Redirects / Website URL
    final_url = str(website_data.url) if website_data.url else None
    if final_url and company.website_url != final_url:
        logger.info(
            f"Updating website_url for {company.slug}: {company.website_url} -> {final_url}"
        )
        company.website_url = final_url
        modified = True

    # 2. Handle Email
    from ..core.suspicious_email import classify_scraped_email

    if (
        website_data.email
        and company.email != website_data.email
        and not classify_scraped_email(str(website_data.email))
    ):
        logger.info(
            f"Updating email for {company.slug}: {company.email} -> {website_data.email}"
        )
        company.email = website_data.email
        modified = True

    # 3. Handle All Emails
    if website_data.all_emails:
        scraped = [
            e
            for e in website_data.all_emails
            if not classify_scraped_email(str(e))
        ]
        new_emails = sorted(list(set(list(company.all_emails or []) + scraped)))
        if new_emails != company.all_emails:
            company.all_emails = new_emails
            modified = True

    # 4. Handle Tech Stack
    if website_data.tech_stack:
        new_tech = sorted(list(set(company.tech_stack + website_data.tech_stack)))
        if new_tech != company.tech_stack:
            company.tech_stack = new_tech
            modified = True

    # 4b. Handle Email Provider (MX lookup, independent of the website
    # scrape's success/failure - so a bot-blocked or down site still gets
    # classified. Prefer the actual on-file email's domain over the
    # website domain - a contact using a personal gmail.com address
    # would otherwise get classified by their COMPANY's mail hosting,
    # not the address we'd actually be sending to (e.g. Jimmy Jean
    # Insurance's own domain has no mail hosting at all - he uses a
    # personal Gmail address). Detected once and kept (MX providers
    # rarely change); clear the field manually to force a re-check.
    if not company.email_provider:
        email_domain = str(company.email).split("@")[-1] if company.email else None
        lookup_domain = email_domain or (str(company.domain) if company.domain else None)
        if lookup_domain:
            from ..utils.email_provider import detect_email_provider_async

            provider = await detect_email_provider_async(lookup_domain)
            if provider:
                company.email_provider = provider
                modified = True

    # 5. Handle Email Contexts
    if website_data.email_contexts:
        for email, label in website_data.email_contexts.items():
            if label and company.email_contexts.get(email) != label:
                company.email_contexts[email] = label
                modified = True

    # 6. Always save the full Website enrichment locally if we have a slug
    if company.slug:
        try:
            website_data.save(company.slug)
            # Local modification for the company index is already tracked by 'modified' flag,
            # but we always want the enrichment file to be fresh.
        except Exception as e:
            logger.warning(
                f"Failed to save website enrichment locally for {company.slug}: {e}"
            )

    if modified:
        # Save Company Index locally
        company.save()

        # Sync both to S3 if campaign context is provided
        if campaign:
            try:
                s3_manager = S3CompanyManager(campaign=campaign)
                # Sync _index.md
                await s3_manager.save_company_index(company)
                # Sync website.md
                await s3_manager.save_website_enrichment(company.slug, website_data)
                logger.info(
                    f"Synced updated company {company.slug} and enrichment to S3"
                )
            except Exception as e:
                logger.warning(f"Failed to sync company update to S3: {e}")

    return modified


def list_known_contacts(company_slug: str) -> list[dict[str, Any]]:
    """People and emails already on file for a live call — no full-tree scan.

    Combines companies/<slug>/contacts/ (Person records) with website.md
    personnel/emails and the company's own email / all_emails fields.
    """
    from ..core.paths import paths

    entry = paths.companies.entry(company_slug)
    contacts: list[dict[str, Any]] = []
    if not entry.exists():
        return contacts

    contacts_dir = entry.path / "contacts"
    if contacts_dir.exists():
        for contact_symlink in sorted(contacts_dir.iterdir()):
            if contact_symlink.is_symlink():
                person = Person.from_directory(contact_symlink.resolve())
                if person:
                    contacts.append(person.model_dump())

    known_emails = {
        str(c.get("email") or "").strip().lower()
        for c in contacts
        if c.get("email")
    }

    website_path = entry.path / "enrichments" / "website.md"
    website = _load_website_md(website_path)
    if website:
        for row in _website_emails_as_contacts(website):
            key = str(row.get("email") or "").strip().lower()
            if key and key in known_emails:
                continue
            if key:
                known_emails.add(key)
            contacts.append(row)

    company = Company.from_directory(entry.path)
    if company:
        contexts = company.email_contexts or {}
        extras = [company.email, *(company.all_emails or [])]
        for raw in extras:
            email = str(raw or "").strip()
            key = email.lower()
            if not email or key in known_emails:
                continue
            known_emails.add(key)
            contacts.append(
                {
                    "name": "",
                    "role": str(contexts.get(email) or contexts.get(key) or ""),
                    "email": email,
                    "source": "company",
                }
            )

    return contacts


def format_contact_line(contact: dict[str, Any]) -> str:
    name = str(contact.get("name") or "").strip()
    role = str(contact.get("role") or contact.get("title") or "").strip()
    if role.lower() in {"website", "email"}:
        role = ""
    email = str(contact.get("email") or "").strip()
    parts = [p for p in (name, role, email) if p]
    return " — ".join(parts)


def get_company_details_for_view(company_slug: str) -> Optional[dict[str, Any]]:
    """
    Retrieves all necessary data for displaying a company's detailed view.

    Args:
        company_slug: The slug of the company to retrieve details for.

    Returns:
        A dictionary containing company details, contacts, meetings, notes,
        and website data, or None if the company is not found.
    """
    from ..core.paths import paths

    entry = paths.companies.entry(company_slug)

    if not entry.exists():
        return None

    company = Company.from_directory(entry.path)
    if not company:
        return None

    index_path = entry.index
    tags_path = entry.tags
    meetings_dir = entry / "meetings"
    contacts_dir = entry / "contacts"
    notes_dir = entry / "notes"

    # Load tags
    tags = []
    if tags_path.exists():
        tags = tags_path.read_text().strip().splitlines()

    # Load markdown content from _index.md
    content = ""
    if index_path.exists():
        file_content = index_path.read_text()
        if file_content.startswith("---") and "---" in file_content[3:]:
            _, _, content = file_content.split("---", 2)
        else:
            content = file_content

    # Load website data (enrichment)
    enrichment_path = entry.enrichment("website")
    enrichment_mtime = None
    if enrichment_path.exists():
        enrichment_mtime = datetime.datetime.fromtimestamp(
            enrichment_path.stat().st_mtime, tz=datetime.timezone.utc
        )

    maps_receipt = entry / "enrichments" / "google_maps.usv"
    maps_row = (
        _read_maps_enrichment_row(maps_receipt) if maps_receipt.exists() else None
    )

    website_from_md = (
        _load_website_md(enrichment_path) if enrichment_path.exists() else None
    )
    website_data = website_from_md
    if website_data is None:
        view_domain = company.domain or (
            (maps_row.get("domain") or "").strip() if maps_row else None
        )
        if view_domain:
            website_cache = WebsiteCache()
            website_data = website_cache.get_by_url(view_domain)

    # Load lifecycle data for status display
    lifecycle_dates: dict[str, Any] = {
        "list_found_at": None,
        "details_found_at": None,
        "enqueued_at": None,
        "average_rating": None,
        "reviews_count": None,
    }
    from ..core.config import get_campaign

    campaign = get_campaign()
    if maps_row:
        try:
            rating_val = (maps_row.get("average_rating") or "").strip()
            reviews_val = (maps_row.get("reviews_count") or "").strip()
            if rating_val:
                lifecycle_dates["average_rating"] = float(rating_val)
            if reviews_val:
                lifecycle_dates["reviews_count"] = int(float(reviews_val))
            details_at = (maps_row.get("updated_at") or "").strip()
            if details_at:
                lifecycle_dates["details_found_at"] = details_at
        except (TypeError, ValueError) as e:
            logger.warning(f"Error parsing maps receipt for {company_slug}: {e}")

    if campaign:
        try:
            from cocli.core.constants import UNIT_SEP

            place_id = ""
            if maps_row:
                place_id = (maps_row.get("place_id") or "").strip()
            if not place_id and company.place_id:
                place_id = str(company.place_id)

            lifecycle_path = paths.campaign(campaign).lifecycle
            if place_id and lifecycle_path.exists():
                with open(lifecycle_path, "r", encoding="utf-8") as lf:
                    lf.readline()  # skip header
                    for line in lf:
                        l_parts = line.split(UNIT_SEP)
                        if len(l_parts) >= 4 and l_parts[0] == place_id:
                            lifecycle_dates["list_found_at"] = (
                                l_parts[1].strip() or None
                            )
                            lifecycle_dates["details_found_at"] = (
                                l_parts[2].strip() or None
                            ) or lifecycle_dates["details_found_at"]
                            lifecycle_dates["enqueued_at"] = (
                                l_parts[3].strip() or None
                            )
                            break

            if (
                place_id
                and (
                    lifecycle_dates["average_rating"] is None
                    or lifecycle_dates["reviews_count"] is None
                )
            ):
                try:
                    from ..core.prospects_csv_manager import (
                        ProspectsIndexManager,
                    )

                    manager = ProspectsIndexManager(campaign)
                    prospect = manager.get_prospect(place_id)
                    if prospect:
                        if (
                            lifecycle_dates["average_rating"] is None
                            and prospect.average_rating is not None
                        ):
                            lifecycle_dates["average_rating"] = (
                                prospect.average_rating
                            )
                        if (
                            lifecycle_dates["reviews_count"] is None
                            and prospect.reviews_count is not None
                        ):
                            lifecycle_dates["reviews_count"] = (
                                prospect.reviews_count
                            )
                except Exception:
                    pass
        except Exception as e:
            logger.warning(f"Error reading maps receipt for {company_slug}: {e}")

    # Load contacts
    contacts = []
    if contacts_dir.exists():
        for contact_symlink in sorted(contacts_dir.iterdir()):
            if contact_symlink.is_symlink():
                person_dir = contact_symlink.resolve()
                person = Person.from_directory(person_dir)
                if person:
                    contacts.append(
                        person.model_dump()
                    )  # Convert to dict for generic return

    known_emails = {
        str(c.get("email") or "").strip().lower()
        for c in contacts
        if c.get("email")
    }
    if website_from_md:
        for row in _website_emails_as_contacts(website_from_md):
            key = str(row.get("email") or "").strip().lower()
            if key and key in known_emails:
                continue
            if key:
                known_emails.add(key)
            contacts.append(row)

    # Load meetings
    meetings = []
    if meetings_dir.exists():
        for meeting_file in sorted(meetings_dir.iterdir()):
            if meeting_file.is_file() and meeting_file.suffix == ".md":
                meeting = Meeting.from_file(meeting_file)
                if meeting:
                    m_data = meeting.model_dump()
                    m_data["datetime_utc"] = meeting.timestamp.isoformat()
                    m_data["file_path"] = str(meeting_file)
                    meetings.append(m_data)

    # Load notes
    notes = []
    if notes_dir.exists():
        for note_file in sorted(notes_dir.iterdir()):
            if note_file.is_file() and note_file.suffix == ".md":
                note = Note.from_file(note_file)
                if note:
                    n_data = note.model_dump()
                    n_data["file_path"] = str(note_file)
                    notes.append(n_data)  # Convert to dict for generic return
        def _note_ts(note: dict[str, Any]) -> datetime.datetime:
            ts = note.get("timestamp")
            if not isinstance(ts, datetime.datetime):
                return datetime.datetime.min.replace(tzinfo=datetime.UTC)
            if ts.tzinfo is None:
                return ts.replace(tzinfo=datetime.UTC)
            return ts

        notes.sort(key=_note_ts, reverse=True)

    comp_dict = company.model_dump()

    # Merge lifecycle data - PRIORITIZE ENRICHMENT over disk/index
    # This ensures manual scrapes are immediately visible in the TUI.
    for key, val in lifecycle_dates.items():
        if val is not None:
            comp_dict[key] = val

    if maps_row:
        enrich_domain = (maps_row.get("domain") or "").strip()
        if enrich_domain and not comp_dict.get("domain"):
            comp_dict["domain"] = enrich_domain
        enrich_website = (maps_row.get("website") or "").strip()
        if enrich_website and not comp_dict.get("website_url"):
            comp_dict["website_url"] = enrich_website
        enrich_gmb = (maps_row.get("gmb_url") or "").strip()
        if enrich_gmb and "google.com/maps" in enrich_gmb and "query=google" not in enrich_gmb:
            comp_dict["gmb_url"] = enrich_gmb
        elif comp_dict.get("gmb_url") and "query=google" in str(comp_dict["gmb_url"]):
            from ..utils.google_maps_url import google_maps_url

            rebuilt = google_maps_url(
                place_id=comp_dict.get("place_id"),
                name=comp_dict.get("name"),
                street_address=comp_dict.get("street_address"),
                city=comp_dict.get("city"),
            )
            if rebuilt:
                comp_dict["gmb_url"] = rebuilt

    if website_from_md:
        from ..core.suspicious_email import classify_scraped_email

        if (
            website_from_md.email
            and not comp_dict.get("email")
            and not classify_scraped_email(str(website_from_md.email))
        ):
            comp_dict["email"] = website_from_md.email
        scraped = [
            str(e)
            for e in (website_from_md.all_emails or [])
            if str(e).strip() and not classify_scraped_email(str(e))
        ]
        if scraped:
            existing = [str(e) for e in (comp_dict.get("all_emails") or [])]
            merged = list(dict.fromkeys(existing + scraped))
            comp_dict["all_emails"] = merged

    return {
        "company": comp_dict,
        "tags": tags,
        "content": content,
        "website_data": website_data.model_dump() if website_data else None,
        "enrichment_path": str(enrichment_path) if enrichment_path.exists() else None,
        "enrichment_mtime": enrichment_mtime.isoformat() if enrichment_mtime else None,
        "contacts": contacts,
        "meetings": meetings,
        "notes": notes,
        "activity": get_company_activity(company_slug),
    }


def backfill_missing_companies_from_prospects(
    campaign_name: str, dry_run: bool = True, min_hours_since_last_run: Optional[float] = None
) -> dict[str, Any]:
    """
    Materializes companies/<slug> directories for prospects that exist in a
    campaign's prospects checkpoint but were never compiled into a company
    record (Mark, 2026-08-31 - ~6,055 of 27,049 roadmap prospect slugs had
    no companies/<slug> dir; the TUI's detail view requires that directory
    to exist, so these leads previewed but wouldn't open). Uses the same
    field mapping as op_compile_to_call's create-from-prospect path
    (name/phone/rating/reviews/address/domain). Tags every created company
    with campaign_name (op_compile_to_call's own create path was found to
    skip this, leaving created companies invisible to
    audit_campaign_integrity) plus a dated backfill marker, since nothing
    else records how a company record was created.

    min_hours_since_last_run (2026-09-01): for a login-triggered scheduled
    run (systemd OnStartupSec=, fires every login) rather than a fixed
    calendar schedule - Mark wants "run shortly after login, but only if
    it's actually been a while," and is fine with it not running for days
    if he isn't logged in. systemd's Persistent= (the disk-backed "catch up
    a missed run" mechanism) explicitly only applies to OnCalendar= timers
    per systemd.timer(5), not the monotonic OnStartupSec=/OnUnitActiveSec=
    needed for login-triggering, and it was unclear whether
    OnUnitActiveSec='s own state survives a full user-manager restart
    (logout with no lingering) - so the staleness check lives here instead,
    against an explicit marker file, rather than relying on systemd
    internals that weren't verifiable. Only checked/updated for a real
    (non-dry-run) execute - a dry-run inspection should always show live
    state.
    """
    import datetime as _datetime
    import time as _time

    from ..core.paths import paths
    from ..core.prospects_csv_manager import ProspectsIndexManager
    from ..core.utils import create_company_files
    from ..models.campaigns.indexes.google_maps_prospect import GoogleMapsProspect
    from ..models.company_name import CompanyName

    marker_path = paths.campaign(campaign_name).path / ".backfill-from-prospects-last-run"
    if not dry_run and min_hours_since_last_run is not None and marker_path.exists():
        hours_since = (_time.time() - marker_path.stat().st_mtime) / 3600
        if hours_since < min_hours_since_last_run:
            return {
                "campaign_name": campaign_name,
                "skipped_stale_check": True,
                "hours_since_last_run": round(hours_since, 2),
                "min_hours_since_last_run": min_hours_since_last_run,
                "dry_run": dry_run,
            }

    companies_dir = paths.companies.path
    # A bare directory isn't a real company record: the enrichment worker's
    # Website.save() creates companies/<slug>/enrichments/ as a side effect
    # of mkdir(parents=True) for slugs that don't have a company yet (126
    # such shells found in production, 2026-08-31), leaving no _index.md.
    # Company.from_directory() already treats that the same as "not found"
    # (get_company_details_for_view -> None), so those slugs need the same
    # backfill as ones with no directory at all.
    existing_slugs = (
        {p.name for p in companies_dir.iterdir() if p.is_dir() and (p / "_index.md").exists()}
        if companies_dir.exists()
        else set()
    )

    manager = ProspectsIndexManager(campaign_name)

    # Last-write-wins per slug: read_all_prospects() yields the cold
    # checkpoint first, then hotter WAL entries - a later entry for the
    # same slug is the fresher record.
    prospects_by_slug: dict[str, GoogleMapsProspect] = {}
    for prospect in manager.read_all_prospects():
        if not prospect.slug or prospect.slug in existing_slugs:
            continue
        prospects_by_slug[prospect.slug] = prospect

    backfill_tag = f"backfilled-from-prospects-{_datetime.date.today().isoformat()}"
    created_slugs = []
    for slug, prospect in prospects_by_slug.items():
        company_name = (
            str(prospect.name).strip("\"'")
            if prospect.name
            else slug.replace("-", " ").title()
        )
        company = Company(
            name=CompanyName(company_name),
            slug=slug,
            phone_1=prospect.phone,
            phone_number=prospect.phone,
            average_rating=prospect.average_rating,
            reviews_count=prospect.reviews_count,
            street_address=prospect.street_address,
            city=prospect.city,
            state=prospect.state,
            zip_code=prospect.zip,
            domain=prospect.domain,
            tags=[backfill_tag],
            campaigns=[campaign_name],
        )
        if not dry_run:
            create_company_files(company, company.get_local_path(), rebuild_cache=False)
        created_slugs.append(slug)

    if not dry_run and created_slugs:
        from ..core.cache import build_cache

        build_cache(campaign=campaign_name)

    if not dry_run:
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(_datetime.datetime.now(_datetime.UTC).isoformat())

    return {
        "campaign_name": campaign_name,
        "skipped_stale_check": False,
        "existing_company_count": len(existing_slugs),
        "missing_count": len(created_slugs),
        "created_count": 0 if dry_run else len(created_slugs),
        "dry_run": dry_run,
        "tag": backfill_tag,
        "slugs": created_slugs,
    }


def backfill_campaigns_from_tags(*, dry_run: bool = True) -> dict[str, Any]:
    """Move known campaign names out of company.tags into company.campaigns.

    A company can belong to more than one campaign; tags stay for labels
    like backfilled-from-prospects-*, not for campaign membership.
    """
    from ..core.config import get_all_campaign_dirs

    known = {d.name for d in get_all_campaign_dirs()}
    moved = 0
    scanned = 0
    slugs: list[str] = []
    by_campaign: dict[str, int] = {name: 0 for name in known}
    for company in Company.get_all():
        scanned += 1
        if scanned % 500 == 0:
            logger.info(
                "backfill_campaigns_from_tags: scanned %s, matched %s",
                scanned,
                moved,
            )
        if company is None:
            continue
        hit = [t for t in (company.tags or []) if t in known]
        if not hit:
            continue
        for name in hit:
            company.add_to_campaign(name)
            by_campaign[name] = by_campaign.get(name, 0) + 1
        if not dry_run:
            company.save(rebuild_cache=False)
        moved += 1
        slugs.append(company.slug)
    return {
        "dry_run": dry_run,
        "known_campaigns": sorted(known),
        "scanned": scanned,
        "companies_updated": moved,
        "by_campaign": {k: v for k, v in sorted(by_campaign.items()) if v},
        "slugs": slugs,
    }


def get_company_activity(
    company_slug: str, include_scheduled: bool = True
) -> list[CompanyActivity]:
    """Return a unified, chronological activity feed (calls, emails, notes, meetings, and scheduled follow-ups)
    for a company, with duplicate calls across notes/ and meetings/ reconciled.
    """
    from ..core.paths import paths
    from ..models.companies.activity import CompanyActivity
    from ..models.companies.call_note import CallNote
    from ..models.companies.email_note import EmailNote
    from ..models.companies.meeting import Meeting
    from ..models.companies.note import Note
    from ..models.companies.sms_note import SmsNote

    entry = paths.companies.entry(company_slug)
    if not entry.exists():
        return []

    activities: list[CompanyActivity] = []
    now = datetime.datetime.now(datetime.timezone.utc)

    # 1. Parse notes (CallNote, EmailNote, general Note)
    notes_dir = entry.path / "notes"
    if notes_dir.exists():
        for note_file in sorted(notes_dir.iterdir()):
            if not (note_file.is_file() and note_file.suffix == ".md"):
                continue
            item = Note.from_file(note_file)
            if item is None:
                continue

            if isinstance(item, CallNote):
                disposition = item.disposition or "Call"
                clean_body = item.content.replace("\n", " ").strip()
                preview = (
                    f"[{disposition}] {clean_body[:80]}"
                    if clean_body
                    else f"[{disposition}]"
                )
                activities.append(
                    CompanyActivity(
                        timestamp=item.timestamp,
                        activity_type="call",
                        icon="📞",
                        title=item.title,
                        preview=preview,
                        content=item.content,
                        file_path=note_file,
                        metadata={
                            "disposition": item.disposition,
                            "phone": item.phone,
                            "call_sid": item.call_sid,
                            "recording_sid": item.recording_sid,
                            "duration_seconds": item.duration_seconds,
                            "recording_path": item.recording_path,
                            "transcript_path": item.transcript_path,
                            "connected": getattr(item, "connected", None),
                            "contact_name": getattr(item, "contact_name", None),
                            "person_slug": getattr(item, "person_slug", None),
                        },
                        is_scheduled=False,
                    )
                )
            elif isinstance(item, EmailNote):
                direction = item.direction or "email"
                clean_body = item.content.replace("\n", " ").strip()
                preview = f"[{direction.upper()}] {item.title}: {clean_body[:80]}"
                activities.append(
                    CompanyActivity(
                        timestamp=item.timestamp,
                        activity_type="email",
                        icon="✉",
                        title=f"Email ({direction}): {item.title}",
                        preview=preview,
                        content=item.content,
                        file_path=note_file,
                        metadata={
                            "direction": item.direction,
                            "from_address": item.from_address,
                            "to_addresses": item.to_addresses,
                            "message_id": item.message_id,
                            "person_slug": getattr(item, "person_slug", None),
                        },
                        is_scheduled=False,
                    )
                )
            elif isinstance(item, SmsNote):
                sms_dir = str(item.direction or "sms")
                clean_body = item.content.replace("\n", " ").strip()
                preview = f"[{sms_dir.upper()}] {clean_body[:80]}" if clean_body else f"[{sms_dir.upper()}]"
                activities.append(
                    CompanyActivity(
                        timestamp=item.timestamp,
                        activity_type="sms",
                        icon="💬",
                        title=item.title,
                        preview=preview,
                        content=item.content,
                        file_path=note_file,
                        metadata={
                            "direction": item.direction,
                            "from_phone": item.from_phone,
                            "to_phone": item.to_phone,
                            "message_sid": item.message_sid,
                        },
                        is_scheduled=False,
                    )
                )
            elif isinstance(item, Note):
                clean_body = item.content.replace("\n", " ").strip()
                preview = clean_body[:80] or item.title
                activities.append(
                    CompanyActivity(
                        timestamp=item.timestamp,
                        activity_type="note",
                        icon="📝",
                        title=item.title,
                        preview=preview,
                        content=item.content,
                        file_path=note_file,
                        metadata={
                            "person_slug": getattr(item, "person_slug", None),
                        },
                        is_scheduled=False,
                    )
                )

    # 2. Parse meetings (calendar meetings and phone-call meetings)
    meetings_dir = entry.path / "meetings"
    if meetings_dir.exists():
        for meeting_file in sorted(meetings_dir.iterdir()):
            if not (meeting_file.is_file() and meeting_file.suffix == ".md"):
                continue
            meeting = Meeting.from_file(meeting_file)
            if meeting is None:
                continue

            meeting_ts = meeting.timestamp
            if meeting_ts.tzinfo is None:
                meeting_ts = meeting_ts.replace(tzinfo=datetime.timezone.utc)

            is_call_meeting = (
                meeting.type == "phone-call"
                or meeting.title.lower().startswith(("logged call:", "call log:"))
            )

            if is_call_meeting:
                # Deduplicate against existing CallNote entries within 120s
                is_dupe = False
                for existing in activities:
                    if existing.activity_type == "call":
                        existing_ts = (
                            existing.timestamp.replace(tzinfo=datetime.timezone.utc)
                            if existing.timestamp.tzinfo is None
                            else existing.timestamp
                        )
                        dt_diff = abs((existing_ts - meeting_ts).total_seconds())
                        if dt_diff < 120:
                            is_dupe = True
                            break
                if not is_dupe:
                    clean_content = meeting.content.replace("\n", " ").strip()
                    activities.append(
                        CompanyActivity(
                            timestamp=meeting.timestamp,
                            activity_type="call",
                            icon="📞",
                            title=meeting.title,
                            preview=f"[Call] {clean_content[:80]}",
                            content=meeting.content,
                            file_path=meeting_file,
                            metadata={
                                "meeting_type": meeting.type,
                                "person_slug": getattr(meeting, "person_slug", None),
                            },
                            is_scheduled=False,
                        )
                    )
            else:
                clean_content = meeting.content.replace("\n", " ").strip()
                is_future = meeting_ts > now
                activities.append(
                    CompanyActivity(
                        timestamp=meeting.timestamp,
                        activity_type="meeting",
                        icon="📅",
                        title=meeting.title,
                        preview=f"[{meeting.type}] {clean_content[:80]}",
                        content=meeting.content,
                        file_path=meeting_file,
                        metadata={
                            "meeting_type": meeting.type,
                            "person_slug": getattr(meeting, "person_slug", None),
                        },
                        is_scheduled=is_future,
                    )
                )

    # 3. Parse scheduled callbacks and follow-ups (if requested)
    if include_scheduled:
        company = Company.from_directory(entry.path)
        if company and company.callback_at:
            cb_dt = company.callback_at
            if cb_dt.tzinfo is None:
                cb_dt = cb_dt.replace(tzinfo=datetime.timezone.utc)
            # Reconcile: check if a call already occurred after or around callback_at
            fulfilled = any(
                a.activity_type == "call"
                and not a.is_scheduled
                and (
                    a.timestamp.replace(tzinfo=datetime.timezone.utc)
                    if a.timestamp.tzinfo is None
                    else a.timestamp
                )
                >= cb_dt - datetime.timedelta(minutes=5)
                for a in activities
            )
            if not fulfilled:
                overdue = cb_dt <= now
                label = "Callback overdue" if overdue else "Callback scheduled"
                activities.append(
                    CompanyActivity(
                        timestamp=cb_dt,
                        activity_type="call",
                        icon="📞",
                        title=label,
                        preview=f"[{label}]",
                        content="",
                        file_path=None,
                        metadata={"overdue": overdue, "scheduled": True},
                        is_scheduled=True,
                    )
                )

        from ..core.config import get_campaign

        campaign_name = get_campaign()
        if campaign_name:
            try:
                from .follow_up_service import FollowUpService

                for task in FollowUpService(campaign_name).list_pending(company_slug):
                    task_dt = task.scheduled_at
                    if task_dt.tzinfo is None:
                        task_dt = task_dt.replace(tzinfo=datetime.timezone.utc)
                    fmt = task.format or "email"
                    icon = "✉" if fmt == "email" else "📞"
                    detail = task.template_id or fmt
                    activities.append(
                        CompanyActivity(
                            timestamp=task_dt,
                            activity_type=fmt,
                            icon=icon,
                            title=f"Follow-up: {fmt}",
                            preview=f"[Follow-up: {fmt}] {detail}",
                            content=task.template_id or "",
                            file_path=None,
                            metadata={
                                "task_id": task.task_id,
                                "scheduled": True,
                                "format": fmt,
                                "template_id": task.template_id,
                            },
                            is_scheduled=True,
                        )
                    )
            except Exception as e:
                logger.debug("Could not load pending follow-ups for %s: %s", company_slug, e)

    # Sort buckets:
    # Bucket 0: future scheduled items (farthest in future first, closest to now last)
    # Bucket 1: overdue scheduled items (closest to now first)
    # Bucket 2: past history items (newest first)
    def _ts_aware(a: CompanyActivity) -> datetime.datetime:
        ts = a.timestamp
        return ts.replace(tzinfo=datetime.timezone.utc) if ts.tzinfo is None else ts

    b0 = sorted([a for a in activities if a.is_scheduled and _ts_aware(a) > now], key=_ts_aware, reverse=True)
    b1 = sorted([a for a in activities if a.is_scheduled and _ts_aware(a) <= now], key=_ts_aware, reverse=True)
    b2 = sorted([a for a in activities if not a.is_scheduled], key=_ts_aware, reverse=True)

    return b0 + b1 + b2


def resolve_company_slugs_for_person(person_slug: str) -> list[str]:
    """Return open worksFor / membership company slugs for a person_slug (primary first)."""
    from ..application.relationships import FoldPolicy, Predicate, fold_policy
    from ..core.paths import paths
    from ..core.relationship_log import fold_relationship_instances, open_relationship_log
    from ..core.text_utils import slugify
    from ..models.people.person import Person

    slugs: list[str] = []
    try:
        edge = open_relationship_log()
        instances = [
            rec
            for rec in edge.iter_beyond()
            if fold_policy(rec.predicate) is FoldPolicy.INSTANCE
        ]
        folded = fold_relationship_instances(instances)
        matching = [
            rec
            for rec in folded
            if not rec.ended_at
            and rec.subject_type == "person"
            and rec.subject == person_slug
            and rec.object_type == "company"
            and rec.predicate in (Predicate.WORKS_FOR.value, Predicate.MEMBERSHIP.value)
        ]
        matching.sort(key=lambda r: (not r.is_primary, r.object_key))
        for rec in matching:
            if (
                rec.object_key not in slugs
                and (paths.companies.entry(rec.object_key).path / "_index.md").exists()
            ):
                slugs.append(rec.object_key)
    except Exception as exc:
        logger.debug("Error reading relationship log for %s: %s", person_slug, exc)

    # Also include Person.company_name slug if an on-disk folder exists (covers unmigrated pseudo-companies)
    person = Person.get(person_slug)
    if person and person.company_name:
        candidate = slugify(str(person.company_name))
        if (
            candidate not in slugs
            and (paths.companies.entry(candidate).path / "_index.md").exists()
        ):
            slugs.append(candidate)

    return slugs


def get_person_activity(person_slug: str) -> list[CompanyActivity]:
    """Return chronological activity items attributed to a person across their linked company(ies)."""
    from ..models.people.person import Person

    person = Person.get(person_slug)
    company_slugs = resolve_company_slugs_for_person(person_slug)
    if not company_slugs:
        return []

    person_emails: set[str] = set()
    person_phones: set[str] = set()
    person_name_lower = person.name.lower().strip() if person and person.name else ""

    if person:
        if person.email:
            person_emails.add(str(person.email).lower().strip())
        for alt in person.alternate_emails:
            if alt:
                person_emails.add(str(alt).lower().strip())
        for raw_p in (person.phone, person.work_phone, person.mobile_phone):
            if raw_p:
                digits = re.sub(r"\D", "", str(raw_p))
                if len(digits) >= 10:
                    person_phones.add(digits[-10:])

    matched: list[CompanyActivity] = []
    for comp_slug in company_slugs:
        for act in get_company_activity(comp_slug, include_scheduled=False):
            meta = act.metadata or {}
            if meta.get("person_slug") == person_slug:
                matched.append(act)
                continue
            contact_name = str(meta.get("contact_name") or "").lower().strip()
            if person_name_lower and contact_name == person_name_lower:
                matched.append(act)
                continue
            act_phone = re.sub(r"\D", "", str(meta.get("phone") or ""))
            if act_phone and len(act_phone) >= 10 and act_phone[-10:] in person_phones:
                matched.append(act)
                continue
            from_addr = str(meta.get("from_address") or "").lower()
            to_addrs = [str(a).lower() for a in (meta.get("to_addresses") or [])]
            if person_emails and any(
                em in from_addr or any(em in t for t in to_addrs)
                for em in person_emails
            ):
                matched.append(act)
                continue

    def _ts_aware(a: CompanyActivity) -> datetime.datetime:
        ts = a.timestamp
        return ts.replace(tzinfo=datetime.timezone.utc) if ts.tzinfo is None else ts

    return sorted(matched, key=_ts_aware, reverse=True)


def find_company_and_person_by_phone(
    phone_input: str, campaign_name: Optional[str] = None
) -> tuple[Optional[str], Optional[str]]:
    """Reverse lookup (company_slug, person_slug) from a phone number using index-first search.

    Guarantees:
    - Never returns a person_slug as a company_slug when matching a type='person' row in company_cache.usv.
    - Resolves type='person' hits to their open worksFor / membership company slug.
    - Returns column 1 (slug), never column 0 (place_id), from prospects.usv.
    """
    if not phone_input or not phone_input.strip():
        return (None, None)

    raw_digits = re.sub(r"\D", "", phone_input)
    if not raw_digits:
        return (None, None)

    # Determine match keys: 10-digit national number and full digits
    match_keys: set[str] = {raw_digits}
    if len(raw_digits) >= 10:
        match_keys.add(raw_digits[-10:])
    if raw_digits.startswith("1") and len(raw_digits) == 11:
        match_keys.add(raw_digits[1:])

    # 1. Index-First: Search company_cache.usv
    from ..core.cache import CACHE_FILE_NAME, get_cache_path
    from ..core.constants import UNIT_SEP
    from ..core.paths import paths

    cache_file = get_cache_path(campaign=campaign_name) / CACHE_FILE_NAME
    if cache_file.exists():
        try:
            person_hit: Optional[str] = None
            with open(cache_file, "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split(UNIT_SEP)
                    # CompanyCacheItem fields: slug(0), name(1), type(2), domain(3), email(4), phone_number(5)
                    if len(parts) > 5:
                        cached_phone = re.sub(r"\D", "", parts[5])
                        if cached_phone and len(cached_phone) >= 7:
                            for mk in match_keys:
                                if cached_phone.endswith(mk) or mk.endswith(cached_phone):
                                    row_type = parts[2].strip()
                                    if row_type == "company":
                                        return (parts[0], None)
                                    if row_type == "person" and person_hit is None:
                                        person_hit = parts[0]
            if person_hit:
                linked_companies = resolve_company_slugs_for_person(person_hit)
                return (linked_companies[0] if linked_companies else None, person_hit)
        except Exception as e:
            logger.debug(f"Error searching company cache for phone {phone_input}: {e}")

    # 2. Search prospects index if campaign is active
    if campaign_name:
        from ..core.ordinant import IndexIdentity

        prospects_usv = (
            paths.campaign(campaign_name).index(IndexIdentity.PROSPECTS).path
            / "prospects.usv"
        )
        if prospects_usv.exists():
            try:
                with open(prospects_usv, "r", encoding="utf-8") as f:
                    for line in f:
                        parts = line.split(UNIT_SEP)
                        # GoogleMapsProspect fields: place_id(0), slug(1), name(2), ...
                        if len(parts) < 2 or not parts[1].strip():
                            continue
                        for part in parts[2:]:
                            part_digits = re.sub(r"\D", "", part)
                            if len(part_digits) >= 10:
                                for mk in match_keys:
                                    if part_digits.endswith(mk):
                                        return (parts[1].strip(), None)
            except Exception as e:
                logger.debug(
                    f"Error searching prospects index for phone {phone_input}: {e}"
                )

    # 3. Fallback: Check company directories on disk
    companies_dir = paths.companies.path
    if companies_dir.exists():
        for comp_dir in sorted(companies_dir.iterdir()):
            if not comp_dir.is_dir():
                continue
            idx_file = comp_dir / "_index.md"
            if not idx_file.exists():
                continue
            try:
                with open(idx_file, "r", encoding="utf-8") as f:
                    header = f.read(2048)
                for line in header.splitlines():
                    lower = line.lower()
                    if any(
                        lower.startswith(k)
                        for k in ("phone:", "phone_1:", "phone_number:")
                    ):
                        line_digits = re.sub(r"\D", "", line)
                        if len(line_digits) >= 7:
                            for mk in match_keys:
                                if mk in line_digits or line_digits.endswith(mk):
                                    return (comp_dir.name, None)
            except Exception:
                continue

    # 4. Fallback: Check people directories on disk (including work_phone and mobile_phone)
    people_dir = paths.people.path
    if people_dir.exists():
        for person_dir in sorted(people_dir.iterdir()):
            if not person_dir.is_dir():
                continue
            md_files = list(person_dir.glob("*.md"))
            if not md_files:
                continue
            try:
                with open(md_files[0], "r", encoding="utf-8") as f:
                    header = f.read(2048)
                for line in header.splitlines():
                    lower = line.lower()
                    if any(
                        lower.startswith(k)
                        for k in ("phone:", "work_phone:", "mobile_phone:")
                    ):
                        line_digits = re.sub(r"\D", "", line)
                        if len(line_digits) >= 7:
                            for mk in match_keys:
                                if mk in line_digits or line_digits.endswith(mk):
                                    linked = resolve_company_slugs_for_person(person_dir.name)
                                    return (
                                        linked[0] if linked else None,
                                        person_dir.name,
                                    )
            except Exception:
                continue

    return (None, None)


def find_company_by_phone(
    phone_input: str, campaign_name: Optional[str] = None
) -> Optional[str]:
    """Reverse lookup a company slug from a phone number using index-first search."""
    company_slug, _ = find_company_and_person_by_phone(
        phone_input, campaign_name=campaign_name
    )
    return company_slug


def stamp_activity_person_attribution(
    company_dir: Path,
    person_slug: str,
    contact_name: Optional[str] = None,
    phone_filter: Optional[str] = None,
) -> int:
    """Stamp person_slug (and contact_name on CallNote) onto notes and meetings in company_dir.

    If phone_filter is provided, only stamps CallNotes matching that 10-digit phone or meetings
    at the same timestamp. Otherwise stamps all unattributed notes and meetings in company_dir.
    Returns the number of files updated.
    """
    import yaml

    filter_digits = re.sub(r"\D", "", phone_filter)[-10:] if phone_filter else None
    stamped_timestamps: set[str] = set()
    updated = 0

    notes_dir = company_dir / "notes"
    if notes_dir.exists():
        for note_path in sorted(notes_dir.glob("*.md")):
            content = note_path.read_text(encoding="utf-8")
            if not (content.startswith("---") and "---" in content[3:]):
                continue
            parts = content.split("---", 2)
            fm: dict[str, Any] = yaml.safe_load(parts[1]) or {}
            body = parts[2] if len(parts) > 2 else ""

            if filter_digits:
                note_phone = re.sub(r"\D", "", str(fm.get("phone") or ""))
                title_digits = re.sub(r"\D", "", str(fm.get("title") or ""))
                body_digits = re.sub(r"\D", "", body)
                if not (
                    (len(note_phone) >= 10 and note_phone[-10:] == filter_digits)
                    or filter_digits in title_digits
                    or filter_digits in body_digits
                ):
                    continue

            changed = False
            if fm.get("person_slug") != person_slug:
                fm["person_slug"] = person_slug
                changed = True
            if (
                contact_name
                and (fm.get("type") == "call" or "disposition" in fm)
                and fm.get("contact_name") != contact_name
            ):
                fm["contact_name"] = contact_name
                changed = True

            ts_val = str(fm.get("timestamp") or "")
            if ts_val:
                stamped_timestamps.add(ts_val[:16])

            if changed:
                fm_str = yaml.dump(
                    fm, sort_keys=False, default_flow_style=False, allow_unicode=True
                )
                note_path.write_text(f"---\n{fm_str}---\n{body.lstrip()}", encoding="utf-8")
                updated += 1

    meetings_dir = company_dir / "meetings"
    if meetings_dir.exists():
        for meeting_path in sorted(meetings_dir.glob("*.md")):
            content = meeting_path.read_text(encoding="utf-8")
            if not (content.startswith("---") and "---" in content[3:]):
                continue
            parts = content.split("---", 2)
            fm = yaml.safe_load(parts[1]) or {}
            body = parts[2] if len(parts) > 2 else ""

            if filter_digits:
                ts_val = str(fm.get("timestamp") or "")
                body_digits = re.sub(r"\D", "", body)
                if not (
                    (ts_val and ts_val[:16] in stamped_timestamps)
                    or filter_digits in body_digits
                ):
                    continue

            if fm.get("person_slug") != person_slug:
                fm["person_slug"] = person_slug
                fm_str = yaml.dump(
                    fm, sort_keys=False, default_flow_style=False, allow_unicode=True
                )
                meeting_path.write_text(
                    f"---\n{fm_str}---\n\n{body.strip()}\n", encoding="utf-8"
                )
                updated += 1

    return updated


def untangle_person_company_activity(
    source_company_slug: str,
    target_company_slug: str,
    person_slug: Optional[str] = None,
    contact_name: Optional[str] = None,
    retire_source: bool = False,
) -> dict[str, Any]:
    """Untangle activity history from a pseudo-company or phantom directory into target_company_slug.

    1. Optionally stamps person_slug and contact_name onto source notes and meetings.
    2. Moves notes, meetings, and recordings from source_company_slug into target_company_slug,
       deduplicating recordings by filename and CallNotes by recording_sid.
    3. If retire_source is True (or source is a phantom directory without _index.md), deletes the
       source directory and records its S3 prefix in s3_delete_prefixes for SYNC PUSH DELETE.
    """
    import shutil

    from ..core.paths import paths
    from .call_recording_service import is_recording_ingested

    source_dir = paths.companies.entry(source_company_slug).path
    target_dir = paths.companies.entry(target_company_slug).path

    if not source_dir.exists():
        return {
            "stamped_files": 0,
            "notes_moved": 0,
            "notes_deduped": 0,
            "meetings_moved": 0,
            "recordings_moved": 0,
            "recordings_deduped": 0,
            "source_removed": False,
            "s3_push_prefixes": [],
            "s3_delete_prefixes": [],
        }

    stamped = 0
    if person_slug:
        stamped = stamp_activity_person_attribution(
            source_dir, person_slug=person_slug, contact_name=contact_name
        )

    # Losslessly migrate person-level fields (phone, alternate email, address, rta_metrics, tags)
    # from a retiring pseudo-company onto the sovereign Person record and ensure worksFor link.
    if (
        person_slug
        and source_company_slug != target_company_slug
        and (source_dir / "_index.md").exists()
    ):
        import platform

        import yaml

        from ..application.relationships import Predicate
        from ..core.config import get_campaign
        from ..core.relationship_log import (
            fold_relationship_instances,
            open_relationship_log,
        )
        from ..models.company_name import CompanyName
        from ..models.email_address import EmailAddress
        from ..models.people.person import Person
        from ..models.phone import PhoneNumber
        from ..models.wal.relationship import RelationshipRecord

        person = Person.get(person_slug)
        target_company = Company.get(target_company_slug)
        raw_source_idx = (source_dir / "_index.md").read_text(encoding="utf-8")
        source_fm: dict[str, Any] = {}
        if raw_source_idx.startswith("---") and "---" in raw_source_idx[3:]:
            source_fm = yaml.safe_load(raw_source_idx.split("---", 2)[1]) or {}

        if person is not None:
            person_file = person.get_file_path()
            if target_company and target_company.name:
                person.company_name = CompanyName(str(target_company.name))

            src_phone = str(
                source_fm.get("phone_number") or source_fm.get("phone_1") or ""
            ).strip()
            if src_phone:
                validated_phone = PhoneNumber.validate(src_phone)
                if validated_phone:
                    if not person.phone:
                        person.phone = validated_phone
                    elif str(person.phone) != str(validated_phone) and not person.work_phone:
                        person.work_phone = validated_phone

            src_email = str(source_fm.get("email") or "").strip()
            if src_email and "@" in src_email:
                try:
                    email_obj = EmailAddress(src_email)
                    if not person.email:
                        person.email = email_obj
                    elif str(person.email).lower() != str(email_obj).lower():
                        existing_alts = {str(e).lower() for e in person.alternate_emails}
                        if str(email_obj).lower() not in existing_alts:
                            person.alternate_emails.append(email_obj)
                except Exception:
                    pass

            for addr_field in ("street_address", "city", "state", "zip_code"):
                src_val = source_fm.get(addr_field)
                if src_val and not getattr(person, addr_field, None):
                    setattr(person, addr_field, src_val)

            src_rta = source_fm.get("rta_metrics")
            if isinstance(src_rta, dict) and src_rta and not person.rta_metrics:
                person.rta_metrics = src_rta

            for tag in source_fm.get("tags") or []:
                tag_s = str(tag).strip()
                if (
                    tag_s
                    and not tag_s.startswith("backfilled-from-prospects-")
                    and tag_s not in person.tags
                ):
                    person.tags.append(tag_s)

            person.save(person_file=person_file)

        # Ensure an open worksFor relationship exists in wal/relationships/
        try:
            edge = open_relationship_log()
            existing_rels = fold_relationship_instances(list(edge.iter_beyond()))
            has_open_link = any(
                not r.ended_at
                and r.subject_type == "person"
                and r.subject == person_slug
                and r.object_type == "company"
                and r.object_key == target_company_slug
                and r.predicate in (Predicate.WORKS_FOR.value, Predicate.MEMBERSHIP.value)
                for r in existing_rels
            )
            if not has_open_link:
                now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                edge.append(
                    RelationshipRecord(
                        timestamp=now_iso,
                        node_id=platform.node() or "local",
                        campaign_name=get_campaign() or "roadmap",
                        relationship_id=f"worksfor-{person_slug}-{target_company_slug}",
                        subject_type="person",
                        subject=person_slug,
                        predicate=Predicate.WORKS_FOR.value,
                        object_type="company",
                        object_key=target_company_slug,
                        is_primary=True,
                        source="migration",
                        method="untangle_person_company_activity",
                        observed_at=now_iso[:10],
                    )
                )
        except Exception as exc:
            logger.warning("Could not ensure worksFor relationship for %s: %s", person_slug, exc)

    notes_moved = 0
    notes_deduped = 0
    meetings_moved = 0
    recordings_moved = 0
    recordings_deduped = 0
    source_removed = False

    if source_company_slug != target_company_slug:
        target_notes = target_dir / "notes"
        target_meetings = target_dir / "meetings"
        target_recordings = target_dir / "recordings"

        source_recordings = source_dir / "recordings"
        if source_recordings.exists():
            target_recordings.mkdir(parents=True, exist_ok=True)
            for rec_file in sorted(source_recordings.iterdir()):
                if not rec_file.is_file():
                    continue
                dest_rec = target_recordings / rec_file.name
                if dest_rec.exists():
                    rec_file.unlink()
                    recordings_deduped += 1
                else:
                    shutil.move(str(rec_file), str(dest_rec))
                    recordings_moved += 1

        source_notes = source_dir / "notes"
        if source_notes.exists():
            target_notes.mkdir(parents=True, exist_ok=True)
            for note_file in sorted(source_notes.glob("*.md")):
                text = note_file.read_text(encoding="utf-8")
                m_sid = re.search(r"^recording_sid:\s*(\S+)", text, re.MULTILINE)
                rec_sid = m_sid.group(1).strip() if m_sid else None
                dest_note = target_notes / note_file.name
                if dest_note.exists() or (
                    rec_sid and is_recording_ingested(rec_sid, target_notes)
                ):
                    note_file.unlink()
                    notes_deduped += 1
                else:
                    shutil.move(str(note_file), str(dest_note))
                    notes_moved += 1

        source_meetings = source_dir / "meetings"
        if source_meetings.exists():
            target_meetings.mkdir(parents=True, exist_ok=True)
            for mtg_file in sorted(source_meetings.glob("*.md")):
                dest_mtg = target_meetings / mtg_file.name
                if dest_mtg.exists():
                    mtg_file.unlink()
                else:
                    shutil.move(str(mtg_file), str(dest_mtg))
                    meetings_moved += 1

        is_phantom = not (source_dir / "_index.md").exists()
        if retire_source or is_phantom:
            shutil.rmtree(source_dir)
            source_removed = True

    s3_push = [f"companies/{target_company_slug}/"]
    if person_slug:
        s3_push.append(f"people/{person_slug}/")
        s3_push.append("wal/relationships/")
    s3_delete = (
        [f"companies/{source_company_slug}/"] if source_removed else []
    )

    return {
        "stamped_files": stamped,
        "notes_moved": notes_moved,
        "notes_deduped": notes_deduped,
        "meetings_moved": meetings_moved,
        "recordings_moved": recordings_moved,
        "recordings_deduped": recordings_deduped,
        "source_removed": source_removed,
        "s3_push_prefixes": s3_push,
        "s3_delete_prefixes": s3_delete,
    }



