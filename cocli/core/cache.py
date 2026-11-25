from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

from ..models.companies.cache import CompanyCacheItem
from .config import get_cocli_base_dir, get_companies_dir, get_people_dir

logger = logging.getLogger(__name__)

CACHE_FILE_NAME = "company_cache.usv"


def get_cache_path(campaign: Optional[str] = None) -> Path:
    """Returns the directory where the company cache index is stored."""
    base = get_cocli_base_dir()
    if campaign:
        safe_name = campaign.replace("/", "_").replace("\\", "_")
        return base / "campaigns" / safe_name / "indexes" / "company_cache"
    return base / "indexes" / "company_cache"


def _get_most_recent_mtime(directory: Path) -> Optional[float]:
    """Fast approach to check if any source files changed."""
    if not directory.exists():
        return None
    max_mtime = directory.stat().st_mtime
    try:
        with os.scandir(directory) as it:
            for entry in it:
                mtime = entry.stat().st_mtime
                max_mtime = max(max_mtime, mtime)
    except Exception:
        pass
    return max_mtime


def is_cache_valid(campaign: Optional[str] = None) -> bool:
    """Checks if the USV cache is valid compared to source folders."""
    cache_dir = get_cache_path(campaign=campaign)
    cache_file = cache_dir / CACHE_FILE_NAME
    if not cache_file.exists():
        return False

    # 1. Check Schema Version (column count and header presence)
    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            first_line = f.readline()
            if first_line:
                from cocli.core.constants import UNIT_SEP

                # If first line contains 'slug', it's a header - we don't use headers anymore
                if "slug" in first_line:
                    logger.info("Cache contains header. Invalidating.")
                    return False

                cols = first_line.split(UNIT_SEP)
                from cocli.models.companies.cache import CompanyCacheItem

                expected_cols = len(CompanyCacheItem.get_datapackage_fields())
                if len(cols) != expected_cols:
                    logger.info(
                        f"Cache schema mismatch (found {len(cols)} cols, "
                        f"expected {expected_cols}). Invalidating."
                    )
                    return False
    except Exception:
        return False

    # 2. Check MTime
    cache_mtime = cache_file.stat().st_mtime
    companies_mtime = _get_most_recent_mtime(get_companies_dir())
    people_mtime = _get_most_recent_mtime(get_people_dir())

    if companies_mtime is not None and companies_mtime > cache_mtime:
        return False
    if people_mtime is not None and people_mtime > cache_mtime:
        return False

    return True


def _fast_extract_metadata(index_path: Path) -> dict[str, Any]:
    """Regex-based frontmatter extraction."""
    data = {}
    try:
        with open(index_path, "r", encoding="utf-8") as f:
            content = f.read(2048)

        m = re.search(r"^name:\s*(.*)$", content, re.MULTILINE)
        if m:
            data["name"] = m.group(1).strip().strip('"').strip("'")

        m = re.search(r"^domain:\s*(.*)$", content, re.MULTILINE)
        if m:
            data["domain"] = m.group(1).strip()

        m = re.search(r"^email:\s*(.*)$", content, re.MULTILINE)
        if m:
            data["email"] = m.group(1).strip()

        for phone_key in ("phone(?:_number)?", "work_phone", "mobile_phone"):
            m = re.search(rf"^{phone_key}:\s*(.*)$", content, re.MULTILINE)
            if m:
                val = m.group(1).strip().strip('"').strip("'")
                if val and val.lower() not in ("null", "none"):
                    data["phone"] = val
                    break

        m = re.search(r"^average_rating:\s*(.*)$", content, re.MULTILINE)
        if m and m.group(1).strip().lower() not in ("", "null", "none"):
            data["average_rating"] = m.group(1).strip()

        m = re.search(r"^reviews_count:\s*(.*)$", content, re.MULTILINE)
        if m and m.group(1).strip().lower() not in ("", "null", "none"):
            data["reviews_count"] = m.group(1).strip()

        tags = []
        if "tags:" in content:
            # Match either [tag1, tag2] or bulleted list
            flow_match = re.search(r"^tags:\s*\[(.*)\]", content, re.MULTILINE)
            if flow_match:
                tags = [
                    t.strip().strip('"').strip("'")
                    for t in flow_match.group(1).split(",")
                ]
            else:
                tags_section = content.split("tags:")[1].split("\n\n")[0]
                for line in tags_section.split("\n"):
                    line = line.strip()
                    if line.startswith("- "):
                        tags.append(line[2:].strip())

        if "campaigns:" in content:
            camp_flow = re.search(r"^campaigns:\s*\[(.*)\]", content, re.MULTILINE)
            if camp_flow:
                tags.extend([
                    t.strip().strip('"').strip("'")
                    for t in camp_flow.group(1).split(",")
                    if t.strip()
                ])
            else:
                camp_section = content.split("campaigns:")[1].split("\n\n")[0]
                for line in camp_section.split("\n"):
                    line = line.strip()
                    if line.startswith("- "):
                        tags.append(line[2:].strip())

        data["tags"] = tags
    except Exception:
        pass
    return data


def _record_contact_tags(
    company_dir: Path,
    tags: list[str],
    inherited: dict[str, list[str]],
) -> None:
    """Copy this company's tags onto each person named by a contacts/ symlink.

    The link name is the person slug. The person file is not read or written.
    """
    contacts = company_dir / "contacts"
    if not contacts.is_dir():
        return
    try:
        with os.scandir(contacts) as it:
            for entry in it:
                if not entry.is_symlink():
                    continue
                bucket = inherited.setdefault(entry.name, [])
                for tag in tags:
                    if tag and tag not in bucket:
                        bucket.append(tag)
    except OSError as exc:
        logger.warning("cannot read contacts for %s: %s", company_dir.name, exc)


def _has_child_units(company_dir: Path) -> bool:
    """True when this company has open child organizational units (units/ symlinks)."""
    units = company_dir / "units"
    if not units.is_dir():
        return False
    try:
        with os.scandir(units) as it:
            return any(entry.is_symlink() for entry in it)
    except OSError:
        return False


def _tags_with_inheritance(own: list[str], inherited: list[str]) -> list[str]:
    """Union of tags stored on the person and tags of linked companies."""
    merged = list(own)
    for tag in inherited:
        if tag and tag not in merged:
            merged.append(tag)
    return merged


def build_cache(campaign: Optional[str] = None) -> None:
    """Builds the USV search cache and its datapackage.json."""
    from .paths import paths

    logger.info(f"Building high-performance search cache for {campaign or 'global'}...")
    items: list[CompanyCacheItem] = []
    companies_dir = paths.companies.path
    people_dir = paths.people.path
    inherited_tags: dict[str, list[str]] = {}

    if companies_dir.exists():
        with os.scandir(companies_dir) as it:
            for entry in it:
                if entry.is_dir():
                    idx_path = Path(entry.path) / "_index.md"
                    if not idx_path.exists():
                        continue

                    meta = _fast_extract_metadata(idx_path)
                    tags = list(meta.get("tags", []))
                    _record_contact_tags(Path(entry.path), tags, inherited_tags)
                    if _has_child_units(Path(entry.path)) and "hq" not in tags:
                        tags.append("hq")
                    if campaign and campaign not in tags:
                        continue

                    name = meta.get("name", entry.name)
                    items.append(
                        CompanyCacheItem(
                            slug=entry.name,
                            name=name,
                            type="company",
                            domain=meta.get("domain"),
                            email=meta.get("email"),
                            phone_number=meta.get("phone"),
                            average_rating=float(meta["average_rating"])
                            if meta.get("average_rating")
                            else None,
                            reviews_count=int(meta["reviews_count"])
                            if meta.get("reviews_count")
                            else None,
                            tags=tags,
                            display=f"COMPANY:{name} -- {entry.name}",
                        )
                    )

    if people_dir.exists():
        with os.scandir(people_dir) as it:
            for entry in it:
                if not entry.is_dir():
                    continue
                person_md_files = list(Path(entry.path).glob("*.md"))
                if not person_md_files:
                    continue

                meta = _fast_extract_metadata(person_md_files[0])
                tags = _tags_with_inheritance(
                    list(meta.get("tags", [])),
                    inherited_tags.get(entry.name, []),
                )
                if campaign and campaign not in tags:
                    continue

                name = meta.get("name", entry.name)
                items.append(
                    CompanyCacheItem(
                        slug=entry.name,
                        name=name,
                        type="person",
                        phone_number=meta.get("phone"),
                        tags=tags,
                        display=f"PERSON:{name}",
                    )
                )

    cache_dir = get_cache_path(campaign=campaign)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / CACHE_FILE_NAME
    tmp_cache_file = cache_file.with_suffix(".tmp")

    # Tiny sleep to ensure mtime > source files in fast tests
    import time

    time.sleep(0.01)

    try:
        with open(tmp_cache_file, "w", encoding="utf-8") as f:
            f.writelines(item.to_usv() for item in items)

        # Atomic rename to ensure search never sees a partial file
        tmp_cache_file.replace(cache_file)

        # Save Frictionless schema
        CompanyCacheItem.save_datapackage(cache_dir)
        logger.info(f"Cache build complete. Saved {len(items)} items to {cache_file}")
    except Exception as e:
        logger.error(f"Failed to build cache: {e}")
        if tmp_cache_file.exists():
            tmp_cache_file.unlink()


def get_cached_items(
    filter_str: Optional[str] = None,
    campaign: Optional[str] = None,
    force_rebuild: bool = False,
) -> list[dict[str, Any]]:
    """LEGACY ADAPTER: Still used by some CLI commands. Rebuilds USV if needed."""
    if force_rebuild or not is_cache_valid(campaign=campaign):
        build_cache(campaign=campaign)

    # Simple JSON-like list for legacy compatibility
    # In the future, we'll remove this entirely in favor of DuckDB queries.
    return []
