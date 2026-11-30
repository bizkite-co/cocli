"""Index-First Station Explorer service for the 3-column Miller Stations Browser.

Resolves campaign Queues, campaign/global Indexes, and global WAL journals into
bounded Miller column nodes (Phases, Shards, Task JSONs, and USV rows) without
ever performing unbounded recursive directory walks (`rglob` / `os.walk`).

Pairs live records with their Frictionless Data ``datapackage.json`` sidecar,
Pydantic ``BaseUsvModel`` / ``BaseModel`` validator, and ``StationDecl``
Screaming Architecture lineage.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, ValidationError
from stations.segments import collect_phases
from stations.station import StationDecl

from cocli.core.audit.station_conformance import Finding, audit_index_stations
from cocli.core.constants import UNIT_SEP
from cocli.core.ordinant import IndexIdentity, QueueIdentity
from cocli.core.paths import paths
from cocli.models.base import BaseUsvModel
from cocli.models.campaigns.indexes.domains import WebsiteDomainCsv
from cocli.models.campaigns.indexes.email import EmailEntry
from cocli.models.campaigns.indexes.google_maps_prospect import GoogleMapsProspect
from cocli.models.campaigns.indexes.lifecycle import LifecycleItem
from cocli.models.campaigns.queues.enrichment import EnrichmentTask
from cocli.models.campaigns.queues.gm_details import GmItemTask
from cocli.models.campaigns.queues.gm_list import ScrapeTask
from cocli.models.campaigns.queues.metadata import QUEUES_METADATA, QueueMetadata
from cocli.models.campaigns.queues.to_call import ToCallTask
from cocli.models.wal.record import DatagramRecord
from cocli.models.wal.relationship import RelationshipRecord
from cocli.station_defs.campaigns.indexes import station_for_index
from cocli.station_defs.campaigns.indexes.domains import DOMAIN_SHARDS
from cocli.station_defs.campaigns.queues import QUEUE_STATIONS, station_for_queue
from cocli.station_defs.wal.entity_field import ENTITY_FIELD_JOURNAL
from cocli.station_defs.wal.relationship import RELATIONSHIP_JOURNAL

logger = logging.getLogger(__name__)

StationFamily = Literal["queues", "indexes", "wal"]
NodeKind = Literal["phase", "dir", "usv_file", "json_file", "usv_row", "file"]

MAX_DIR_SCAN = 250
MAX_GREP_FILES = 300
MAX_USV_ROWS = 200


_QUEUE_MODELS: dict[str, type[BaseModel]] = {
    "gm-list": ScrapeTask,
    "discovery-gen": ScrapeTask,
    "gm-details": GmItemTask,
    "enrichment": EnrichmentTask,
    "to-call": ToCallTask,
    "to-call-invalid": ToCallTask,
    "to-call-high-value": ToCallTask,
}

_INDEX_MODELS: dict[str, type[BaseModel]] = {
    "google_maps_prospects": GoogleMapsProspect,
    "emails": EmailEntry,
    "domains": WebsiteDomainCsv,
    "lifecycle": LifecycleItem,
}


@dataclass(frozen=True)
class StationDescriptor:
    """Metadata and declaration handle for a navigable Station."""

    station_id: str
    family: StationFamily
    name: str
    label: str
    root_path: Path
    decl: Optional[StationDecl[Any]]
    decl_module: str
    model_class: Optional[type[BaseModel]]
    queue_meta: Optional[QueueMetadata] = None
    declared_phases: tuple[str, ...] = ()
    is_global: bool = False


@dataclass(frozen=True)
class StationFocusNode:
    """Single row inside the middle ``Focus`` Miller column."""

    kind: NodeKind
    label: str
    path: Path
    summary: str
    is_declared_phase: Optional[bool] = None
    exists: bool = True
    row_number: Optional[int] = None
    raw_line: Optional[str] = None
    company_slug: Optional[str] = None
    person_slug: Optional[str] = None


@dataclass
class ResolvedSchema:
    """Resolved Frictionless ``datapackage.json`` sidecar + model comparison."""

    datapackage_path: Optional[Path] = None
    datapackage: Optional[dict[str, Any]] = None
    fields: list[dict[str, Any]] = field(default_factory=list)
    resource_name: str = ""
    resource_path: str = ""
    header: bool = False
    file_hash: Optional[str] = None
    model_hash: Optional[str] = None
    source_kind: Literal["datapackage", "model", "none"] = "none"


def list_station_descriptors(
    campaign_name: str,
    family_filter: Optional[StationFamily] = None,
) -> list[StationDescriptor]:
    """Build the ordered catalog of Queues, Indexes, and Global WAL stations."""
    items: list[StationDescriptor] = []

    if family_filter in (None, "queues"):
        seen_queues: list[str] = [q.value for q in QueueIdentity]
        queues_root = paths.campaign(campaign_name).queues
        if queues_root.is_dir():
            try:
                with os.scandir(queues_root) as it:
                    for entry in itertools.islice(it, MAX_DIR_SCAN):
                        if entry.is_dir() and entry.name not in seen_queues:
                            seen_queues.append(entry.name)
            except OSError:
                pass

        for q_name in seen_queues:
            q_path = paths.campaign(campaign_name).queue(q_name).path
            q_meta = (
                QUEUES_METADATA.get(QueueIdentity(q_name))
                if q_name in QueueIdentity._value2member_map_
                else None
            )
            if not q_path.exists() and q_name not in QUEUE_STATIONS and q_meta is None:
                continue
            decl = station_for_queue(q_name)
            phases_seg = collect_phases(decl.segments)
            declared = phases_seg.names if phases_seg is not None else ()
            model_cls = (
                q_meta.model_class
                if q_meta is not None
                else _QUEUE_MODELS.get(q_name)
            )
            if model_cls is None and isinstance(decl.model, type) and issubclass(decl.model, BaseModel):
                model_cls = decl.model
            items.append(
                StationDescriptor(
                    station_id=f"queues:{q_name}",
                    family="queues",
                    name=q_name,
                    label=f"⇄ {q_name}",
                    root_path=q_path,
                    decl=decl,
                    decl_module="cocli/station_defs/campaigns/queues/__init__.py",
                    model_class=model_cls,
                    queue_meta=q_meta,
                    declared_phases=declared,
                )
            )

    if family_filter in (None, "indexes"):
        idx_names: list[str] = [idx.value for idx in IndexIdentity if idx != IndexIdentity.DOMAINS]
        indexes_root = paths.campaign(campaign_name).indexes
        if indexes_root.is_dir():
            try:
                with os.scandir(indexes_root) as it:
                    for entry in itertools.islice(it, MAX_DIR_SCAN):
                        if entry.is_dir() and entry.name not in idx_names and entry.name != "domains":
                            idx_names.append(entry.name)
            except OSError:
                pass

        for idx_name in idx_names:
            idx_path = paths.campaign(campaign_name).index(idx_name).path
            decl_opt = station_for_index(idx_name)
            if not idx_path.exists() and decl_opt is None:
                continue
            phases_seg = collect_phases(decl_opt.segments) if decl_opt else None
            declared = phases_seg.names if phases_seg is not None else ()
            decl_mod = (
                f"cocli/station_defs/campaigns/indexes/{idx_name}.py"
                if decl_opt is not None
                else "(undeclared — see cocli/station_defs/campaigns/indexes/)"
            )
            items.append(
                StationDescriptor(
                    station_id=f"indexes:{idx_name}",
                    family="indexes",
                    name=idx_name,
                    label=f"◈ {idx_name}",
                    root_path=idx_path,
                    decl=decl_opt,
                    decl_module=decl_mod,
                    model_class=_INDEX_MODELS.get(idx_name),
                    declared_phases=declared,
                )
            )

        # Global shared domains index
        global_domains = paths.indexes / "domains"
        items.append(
            StationDescriptor(
                station_id="indexes:domains",
                family="indexes",
                name="domains",
                label="◈ domains [global]",
                root_path=global_domains,
                decl=DOMAIN_SHARDS,
                decl_module="cocli/station_defs/campaigns/indexes/domains.py",
                model_class=WebsiteDomainCsv,
                declared_phases=("inbox", "shards"),
                is_global=True,
            )
        )

    if family_filter in (None, "wal"):
        items.append(
            StationDescriptor(
                station_id="wal:entity_field",
                family="wal",
                name="entity_field",
                label="☍ wal/entity_field",
                root_path=paths.wal.path,
                decl=ENTITY_FIELD_JOURNAL,
                decl_module="cocli/station_defs/wal/entity_field.py",
                model_class=DatagramRecord,
                is_global=True,
            )
        )
        items.append(
            StationDescriptor(
                station_id="wal:relationships",
                family="wal",
                name="relationships",
                label="☍ wal/relationships",
                root_path=paths.wal.path / "relationships",
                decl=RELATIONSHIP_JOURNAL,
                decl_module="cocli/station_defs/wal/relationship.py",
                model_class=RelationshipRecord,
                is_global=True,
            )
        )

    return items


def _shallow_dir_count_label(directory: Path) -> str:
    """Fast O(1)-bounded count summary using ``os.scandir`` (max ``MAX_DIR_SCAN``)."""
    if not directory.exists():
        return "absent"
    if not directory.is_dir():
        return "file"
    count = 0
    dirs = 0
    files = 0
    capped = False
    try:
        with os.scandir(directory) as it:
            for entry in it:
                count += 1
                if entry.is_dir(follow_symlinks=False):
                    dirs += 1
                else:
                    files += 1
                if count >= MAX_DIR_SCAN:
                    capped = True
                    break
    except OSError:
        return "unreadable"

    suffix = "+" if capped else ""
    if dirs and files:
        return f"{dirs}{suffix} dirs, {files}{suffix} files"
    if dirs:
        return f"{dirs}{suffix} shards/dirs"
    return f"{files}{suffix} files"


def list_focus_nodes(
    station: StationDescriptor,
    target_path: Optional[Path] = None,
    grep_query: str = "",
) -> list[StationFocusNode]:
    """Return bounded ``StationFocusNode`` items for ``target_path`` inside ``station``.

    - Station root: merges declared ``StationDecl`` phases with top-level checkpoints,
      sidecars, and undeclared directories.
    - Subdirectory (phase or shard): lists child shards/files, or greps across bounded
      `.usv`/`.json` files when ``grep_query`` is active.
    - `.usv` file: streams lines (filtering by ``grep_query`` if non-empty) up to
      ``MAX_USV_ROWS`` rows.
    """
    current = target_path if target_path is not None else station.root_path
    query_norm = grep_query.strip().lower()

    if current.is_file() and current.suffix == ".usv":
        return _stream_usv_rows(station, current, query_norm)

    if query_norm and current.is_dir():
        return _grep_directory(station, current, query_norm)

    if current == station.root_path:
        return _list_station_root_nodes(station)

    return _list_directory_children(station, current)


def _list_station_root_nodes(station: StationDescriptor) -> list[StationFocusNode]:
    nodes: list[StationFocusNode] = []
    seen: set[str] = set()
    declared_set = set(station.declared_phases)

    # 1. Declared phases first (in declared order)
    for phase_name in station.declared_phases:
        seen.add(phase_name)
        phase_dir = station.root_path / phase_name
        exists = phase_dir.is_dir()
        summary = f"[declared phase] {_shallow_dir_count_label(phase_dir)}"
        nodes.append(
            StationFocusNode(
                kind="phase",
                label=f"📁 {phase_name}/",
                path=phase_dir,
                summary=summary,
                is_declared_phase=True,
                exists=exists,
            )
        )

    # 2. On-disk top-level entries (checkpoints, sidecars, runs/, or undeclared dirs)
    if station.root_path.is_dir():
        entries = []
        try:
            with os.scandir(station.root_path) as it:
                for entry in itertools.islice(it, MAX_DIR_SCAN):
                    if entry.name not in seen:
                        entries.append(entry)
        except OSError:
            entries = []

        # For entity_field WAL at paths.wal.path, don't mix relationships/ subdir as a child file
        entries.sort(key=lambda e: (not e.is_dir(follow_symlinks=False), e.name))
        for entry in entries:
            if station.station_id == "wal:entity_field" and entry.is_dir(follow_symlinks=False):
                continue
            p = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                is_layout = entry.name in {"runs", "inputs", "tiles", "sources"}
                badge = "[layout]" if is_layout else (
                    "[undeclared]" if declared_set else "[dir]"
                )
                nodes.append(
                    StationFocusNode(
                        kind="dir",
                        label=f"📂 {entry.name}/",
                        path=p,
                        summary=f"{badge} {_shallow_dir_count_label(p)}",
                        is_declared_phase=False if declared_set and not is_layout else None,
                    )
                )
            else:
                nodes.append(_file_to_focus_node(station, p))

    return nodes


def _list_directory_children(
    station: StationDescriptor, directory: Path
) -> list[StationFocusNode]:
    if not directory.is_dir():
        return []
    entries = []
    try:
        with os.scandir(directory) as it:
            for entry in itertools.islice(it, MAX_DIR_SCAN):
                entries.append(entry)
    except OSError:
        return []

    entries.sort(key=lambda e: (not e.is_dir(follow_symlinks=False), e.name))
    nodes: list[StationFocusNode] = []
    for entry in entries:
        p = Path(entry.path)
        if entry.is_dir(follow_symlinks=False):
            # DFQ task directory shortcut: if it holds task.json, note it
            task_json = p / "task.json"
            if task_json.is_file():
                slug, p_slug = _extract_entity_slugs_from_json(task_json)
                nodes.append(
                    StationFocusNode(
                        kind="json_file",
                        label=f"📄 {entry.name}/task.json",
                        path=task_json,
                        summary=f"DFQ task ({slug or entry.name})",
                        company_slug=slug,
                        person_slug=p_slug,
                    )
                )
            else:
                nodes.append(
                    StationFocusNode(
                        kind="dir",
                        label=f"📂 {entry.name}/",
                        path=p,
                        summary=_shallow_dir_count_label(p),
                    )
                )
        else:
            nodes.append(_file_to_focus_node(station, p))
    return nodes


def _file_to_focus_node(station: StationDescriptor, path: Path) -> StationFocusNode:
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    if path.suffix == ".usv":
        return StationFocusNode(
            kind="usv_file",
            label=f"📊 {path.name}",
            path=path,
            summary=f"USV ({_human_bytes(size)}) — Enter/l for rows",
            company_slug=path.stem if station.name.startswith("to-call") else None,
        )
    if path.suffix == ".json":
        slug, p_slug = (
            _extract_entity_slugs_from_json(path)
            if path.name != "datapackage.json" and size < 65536
            else (None, None)
        )
        kind_desc = "Frictionless Schema" if path.name == "datapackage.json" else f"JSON ({_human_bytes(size)})"
        return StationFocusNode(
            kind="json_file",
            label=f"🧾 {path.name}",
            path=path,
            summary=kind_desc,
            company_slug=slug,
            person_slug=p_slug,
        )
    return StationFocusNode(
        kind="file",
        label=f"📄 {path.name}",
        path=path,
        summary=f"{_human_bytes(size)}",
    )


def _grep_directory(
    station: StationDescriptor, directory: Path, query_norm: str
) -> list[StationFocusNode]:
    """Bounded grep across filenames and shallow `.usv`/`.json` files under ``directory``."""
    hits: list[StationFocusNode] = []
    scanned_files = 0

    def _visit_dir(d: Path, depth: int) -> None:
        nonlocal scanned_files
        if len(hits) >= MAX_USV_ROWS or scanned_files >= MAX_GREP_FILES or depth > 2:
            return
        try:
            with os.scandir(d) as it:
                entries = list(itertools.islice(it, MAX_DIR_SCAN))
        except OSError:
            return

        entries.sort(key=lambda e: e.name)
        for entry in entries:
            if len(hits) >= MAX_USV_ROWS or scanned_files >= MAX_GREP_FILES:
                break
            p = Path(entry.path)
            rel = str(p.relative_to(directory))
            if entry.is_dir(follow_symlinks=False):
                if query_norm in entry.name.lower():
                    hits.append(
                        StationFocusNode(
                            kind="dir",
                            label=f"📂 {rel}/",
                            path=p,
                            summary=_shallow_dir_count_label(p),
                        )
                    )
                _visit_dir(p, depth + 1)
            else:
                scanned_files += 1
                if p.suffix == ".usv":
                    row_hits = _stream_usv_rows(
                        station, p, query_norm, label_prefix=f"{rel}:"
                    )
                    hits.extend(row_hits[: MAX_USV_ROWS - len(hits)])
                elif p.suffix == ".json" and p.name != "datapackage.json":
                    try:
                        text = p.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    if query_norm in rel.lower() or query_norm in text.lower():
                        slug, p_slug = _extract_entity_slugs_from_json_text(text)
                        hits.append(
                            StationFocusNode(
                                kind="json_file",
                                label=f"🧾 {rel}",
                                path=p,
                                summary=f"JSON match ({slug or p.stem})",
                                company_slug=slug,
                                person_slug=p_slug,
                            )
                        )
                elif query_norm in rel.lower():
                    hits.append(_file_to_focus_node(station, p))

    _visit_dir(directory, 0)
    return hits


def _stream_usv_rows(
    station: StationDescriptor,
    usv_path: Path,
    query_norm: str = "",
    label_prefix: str = "",
) -> list[StationFocusNode]:
    """Stream `.usv` lines with optional case-insensitive substring grep."""
    schema = resolve_schema_for_path(station, usv_path)
    field_names = [str(f.get("name") or f"col_{i}") for i, f in enumerate(schema.fields)]
    rows: list[StationFocusNode] = []
    if not usv_path.is_file():
        return rows

    try:
        with open(usv_path, "r", encoding="utf-8", errors="replace") as f:
            for idx, raw in enumerate(f, start=1):
                stripped = raw.rstrip("\r\n\x1e")
                if not stripped:
                    continue
                if idx == 1 and schema.header and stripped.split(UNIT_SEP) == field_names:
                    continue
                if query_norm and query_norm not in stripped.lower() and query_norm not in usv_path.name.lower():
                    continue

                cols = stripped.split(UNIT_SEP)
                primary, summary, c_slug, p_slug = _summarize_usv_columns(
                    station, usv_path, field_names, cols
                )
                rows.append(
                    StationFocusNode(
                        kind="usv_row",
                        label=f"{label_prefix}#{idx} {primary}",
                        path=usv_path,
                        summary=summary,
                        row_number=idx,
                        raw_line=stripped,
                        company_slug=c_slug,
                        person_slug=p_slug,
                    )
                )
                if len(rows) >= MAX_USV_ROWS:
                    break
    except OSError as exc:
        logger.debug("Failed reading USV %s: %s", usv_path, exc)

    return rows


def _summarize_usv_columns(
    station: StationDescriptor,
    usv_path: Path,
    field_names: list[str],
    cols: list[str],
) -> tuple[str, str, Optional[str], Optional[str]]:
    mapped: dict[str, str] = {}
    for i, val in enumerate(cols):
        key = field_names[i] if i < len(field_names) else f"col_{i}"
        mapped[key] = val

    c_slug = (
        mapped.get("company_slug")
        or mapped.get("slug")
        or mapped.get("org_slug")
        or (usv_path.stem if station.name.startswith("to-call") else None)
    )
    p_slug = mapped.get("person_slug")
    if mapped.get("subject", "").startswith("person:") and not p_slug:
        p_slug = mapped["subject"].split(":", 1)[1]
    if mapped.get("object", "").startswith("org:") and not c_slug:
        c_slug = mapped["object"].split(":", 1)[1]

    primary = (
        c_slug
        or mapped.get("email")
        or mapped.get("domain")
        or mapped.get("name")
        or mapped.get("place_id")
        or mapped.get("tile_id")
        or (cols[0][:32] if cols else "row")
    )
    preview_bits = [
        f"{k}={v[:28]}"
        for k, v in list(mapped.items())[:4]
        if v and v != primary
    ]
    summary = " · ".join(preview_bits[:3]) if preview_bits else (cols[0][:50] if cols else "")
    return str(primary)[:36], summary[:64], c_slug or None, p_slug or None


def _extract_entity_slugs_from_json(path: Path) -> tuple[Optional[str], Optional[str]]:
    try:
        return _extract_entity_slugs_from_json_text(
            path.read_text(encoding="utf-8", errors="replace")
        )
    except OSError:
        return None, None


def _extract_entity_slugs_from_json_text(
    raw_text: str,
) -> tuple[Optional[str], Optional[str]]:
    try:
        data = json.loads(raw_text)
    except Exception:
        return None, None
    if not isinstance(data, dict):
        return None, None
    c_slug = data.get("company_slug") or data.get("slug")
    p_slug = data.get("person_slug")
    return (
        str(c_slug) if isinstance(c_slug, str) and c_slug else None,
        str(p_slug) if isinstance(p_slug, str) and p_slug else None,
    )


def resolve_schema_for_path(
    station: StationDescriptor, target_path: Optional[Path] = None
) -> ResolvedSchema:
    """Locate ``datapackage.json`` for ``target_path`` (or fall back to ``model_class``)."""
    probe = target_path if target_path is not None else station.root_path
    search_dirs: list[Path] = []
    cur = probe if probe.is_dir() else probe.parent
    for _ in range(5):
        search_dirs.append(cur)
        if cur == station.root_path or cur.parent == cur:
            break
        cur = cur.parent
    if station.root_path not in search_dirs:
        search_dirs.append(station.root_path)

    if station.decl and station.decl.datapackage_path:
        decl_dp = station.root_path / station.decl.datapackage_path
        if decl_dp.parent not in search_dirs:
            search_dirs.insert(0, decl_dp.parent)

    dp_file: Optional[Path] = None
    for d in search_dirs:
        cand = d / "datapackage.json"
        if cand.is_file():
            dp_file = cand
            break

    model_hash: Optional[str] = None
    model_cls = station.model_class
    if model_cls is not None and issubclass(model_cls, BaseUsvModel):
        try:
            model_hash = model_cls.get_schema_hash()
        except Exception:
            model_hash = None

    if dp_file is not None:
        try:
            dp_data = json.loads(dp_file.read_text(encoding="utf-8"))
            resources = dp_data.get("resources") or []
            chosen = resources[0] if resources else {}
            if target_path and target_path.is_file() and len(resources) > 1:
                for r in resources:
                    if r.get("name") == target_path.stem or r.get("path") == target_path.name:
                        chosen = r
                        break
            fields = chosen.get("schema", {}).get("fields") or []
            res_name = str(chosen.get("name") or dp_data.get("name") or station.name)
            raw_hash = dp_data.get("cocli:schema_hash")
            file_hash = (
                raw_hash.get(res_name) or next(iter(raw_hash.values()), None)
                if isinstance(raw_hash, dict)
                else (str(raw_hash) if raw_hash else None)
            )
            header = bool(chosen.get("dialect", {}).get("header", False))
            return ResolvedSchema(
                datapackage_path=dp_file,
                datapackage=dp_data,
                fields=fields,
                resource_name=res_name,
                resource_path=str(chosen.get("path") or ""),
                header=header,
                file_hash=file_hash,
                model_hash=model_hash,
                source_kind="datapackage",
            )
        except Exception as exc:
            logger.debug("Failed parsing datapackage %s: %s", dp_file, exc)

    if model_cls is not None:
        if issubclass(model_cls, BaseUsvModel):
            fields = model_cls.get_datapackage_fields()
            header = bool(getattr(model_cls, "HEADER", False))
        else:
            fields = [
                {
                    "name": fname,
                    "type": str(finfo.annotation),
                    "description": finfo.description or "",
                }
                for fname, finfo in model_cls.model_fields.items()
                if not finfo.exclude
            ]
            header = False
        return ResolvedSchema(
            datapackage_path=None,
            datapackage=None,
            fields=fields,
            resource_name=station.name,
            resource_path="(synthesized from Pydantic model)",
            header=header,
            file_hash=None,
            model_hash=model_hash,
            source_kind="model",
        )

    return ResolvedSchema()


def render_inspector_markdown(
    station: StationDescriptor,
    node: Optional[StationFocusNode],
    mode: Literal["data", "schema", "lineage"],
    campaign_name: str,
) -> str:
    """Format Markdown for the right-hand ``Content`` Station Inspector."""
    if mode == "schema":
        return _render_schema_markdown(station, node, campaign_name)
    if mode == "lineage":
        return _render_lineage_markdown(station, campaign_name)
    return _render_data_markdown(station, node)


def _render_data_markdown(
    station: StationDescriptor, node: Optional[StationFocusNode]
) -> str:
    if node is None:
        return (
            f"## {station.label}\n\n"
            f"**Path:** `{station.root_path}`\n\n"
            "*No items in current Focus slice. Press `2` for Schema or `3` for Lineage.*"
        )

    if node.kind == "usv_row" and node.raw_line is not None:
        schema = resolve_schema_for_path(station, node.path)
        cols = node.raw_line.split(UNIT_SEP)
        lines: list[str] = [
            f"## USV Record #{node.row_number} — `{node.path.name}`",
            f"**File:** `{_rel_path(node.path)}`",
            f"**Schema Source:** `{schema.source_kind}` ({len(schema.fields)} fields, {len(cols)} USV columns)",
        ]

        model_cls = station.model_class
        if model_cls is not None and issubclass(model_cls, BaseUsvModel):
            ok, _, err = model_cls.validate_record(node.raw_line)
            if ok:
                lines.append(f"**Validation:** ✔ VALID `{model_cls.__name__}`")
            else:
                lines.append(f"**Validation:** ✘ INVALID `{model_cls.__name__}` — {err}")

        if node.company_slug or node.person_slug:
            target = node.person_slug or node.company_slug
            lines.append(f"**Entity Link:** `{target}` *(press `o` to open in CRM)*")

        table_lines = [
            "| # | Field | Type | Value |",
            "|---:|:---|:---|:---|",
        ]
        max_len = max(len(cols), len(schema.fields))
        for i in range(max_len):
            f_meta = schema.fields[i] if i < len(schema.fields) else {}
            fname = str(f_meta.get("name") or f"extra_col_{i}")
            ftype = str(f_meta.get("type") or "—")
            val = cols[i] if i < len(cols) else "*(missing)*"
            safe_val = val.replace("|", "\\|").replace("\n", " ")[:120] or "*(empty)*"
            table_lines.append(f"| {i} | `{fname}` | `{ftype}` | {safe_val} |")

        lines.append("\n".join(table_lines))
        return "\n\n".join(lines)

    if node.kind == "json_file" and node.path.is_file():
        lines = [
            f"## JSON Artifact — `{node.path.name}`",
            f"**Path:** `{_rel_path(node.path)}`",
        ]
        if node.company_slug or node.person_slug:
            lines.append(
                f"**Entity Link:** `{node.person_slug or node.company_slug}` *(press `o` to open in CRM)*"
            )
        try:
            raw_text = node.path.read_text(encoding="utf-8", errors="replace")
            payload = json.loads(raw_text)
            model_cls = station.model_class
            if (
                model_cls is not None
                and isinstance(payload, dict)
                and node.path.name != "datapackage.json"
            ):
                try:
                    model_cls.model_validate(payload)
                    lines.append(f"**Validation:** ✔ VALID `{model_cls.__name__}`")
                except ValidationError as exc:
                    errs = exc.errors()
                    detail = (
                        f"{errs[0]['loc']}: {errs[0]['msg']}" if errs else str(exc)
                    )
                    lines.append(
                        f"**Validation:** ✘ INVALID `{model_cls.__name__}` — {detail}"
                    )
            pretty = json.dumps(payload, indent=2)[:4000]
            lines.append(f"```json\n{pretty}\n```")
        except Exception as exc:
            lines.append(f"*Could not parse JSON: {exc}*")
        return "\n\n".join(lines)

    if node.kind == "usv_file":
        schema = resolve_schema_for_path(station, node.path)
        sample_rows = _stream_usv_rows(station, node.path)[:5]
        lines = [
            f"## USV Dataset — `{node.path.name}`",
            f"**Path:** `{_rel_path(node.path)}`",
            f"**Summary:** {node.summary}",
            f"**Schema:** `{schema.resource_name}` ({len(schema.fields)} fields via `{schema.source_kind}`)",
            "*Press **`Enter`** or **`l`** to drill into individual USV rows, or **`/`** to grep.*",
        ]
        if sample_rows:
            preview = ["### First Rows Preview"] + [
                f"- **{r.label}** — {r.summary}" for r in sample_rows
            ]
            lines.append("\n".join(preview))
        return "\n\n".join(lines)

    # Phase or shard directory
    phase_note = ""
    if node.is_declared_phase is True:
        phase_note = "**Station Conformance:** ✔ Declared phase in `StationDecl`"
    elif node.is_declared_phase is False:
        phase_note = "**Station Conformance:** ⚠ Undeclared directory on disk (drift from `StationDecl`)"

    lines = [
        f"## {node.label}",
        f"**Path:** `{_rel_path(node.path)}`",
        f"**Status:** {'Present on disk' if node.exists else 'Declared (not yet materialized on disk)'}",
        f"**Contents:** {node.summary}",
    ]
    if phase_note:
        lines.append(phase_note)
    lines.append(
        "*Press **`Enter`** or **`l`** to slide into this directory, **`/`** to grep across it, **`2`** for Schema, or **`3`** for Station Lineage.*"
    )
    return "\n\n".join(lines)


def _render_schema_markdown(
    station: StationDescriptor,
    node: Optional[StationFocusNode],
    campaign_name: str,
) -> str:
    target = node.path if node is not None else station.root_path
    schema = resolve_schema_for_path(station, target)
    lines: list[str] = [f"## Frictionless Data Schema — `{station.name}`"]

    if schema.datapackage_path is not None:
        lines.append(f"**Sidecar File:** `{_rel_path(schema.datapackage_path)}`")
    else:
        lines.append(
            "**Sidecar File:** *(No `datapackage.json` on disk — showing live Pydantic model schema)*"
        )

    lines.append(f"**Resource:** `{schema.resource_name}` (`{schema.resource_path}`)")
    lines.append(f"**Dialect:** USV (`U+001F` delimiter, `header={schema.header}`)")

    if schema.file_hash or schema.model_hash:
        match_badge = ""
        if schema.file_hash and schema.model_hash:
            match_badge = (
                " ✔ IN SYNC"
                if schema.file_hash == schema.model_hash
                else " ⚠ HASH DRIFT"
            )
        lines.append(
            f"**Schema Hash:** file=`{schema.file_hash or 'none'}` | model=`{schema.model_hash or 'n/a'}`{match_badge}"
        )

    if schema.fields:
        tbl = [
            "| Pos | Field | Type | Constraints | Description |",
            "|---:|:---|:---|:---|:---|",
        ]
        for idx, f in enumerate(schema.fields):
            constraints = json.dumps(f.get("constraints") or {}) if f.get("constraints") else "—"
            desc = str(f.get("description") or "").replace("|", "\\|").replace("\n", " ")[:70]
            tbl.append(
                f"| {idx} | `{f.get('name')}` | `{f.get('type', 'string')}` | `{constraints}` | {desc} |"
            )
        lines.append("\n".join(tbl))
    else:
        lines.append("*No tabular field definitions declared for this station.*")

    # Include station conformance audit findings for campaign indexes
    if station.family == "indexes" and not station.is_global:
        audit = audit_index_stations(campaign=campaign_name)
        station_findings: list[Finding] = [
            f for f in audit.findings if f.index_name == station.name
        ]
        if station_findings:
            f_lines = ["### Station Conformance Findings"]
            for finding in station_findings:
                f_lines.append(f"- **`{finding.kind.value}`**: {finding.detail}")
            lines.append("\n".join(f_lines))
        elif station.decl is not None:
            lines.append("### Station Conformance\n\n✔ Live directory tree matches `StationDecl`.")

    return "\n\n".join(lines)


def _render_lineage_markdown(station: StationDescriptor, campaign_name: str) -> str:
    decl = station.decl
    lines: list[str] = [
        f"## Screaming Architecture & Lineage — `{station.name}`",
        f"**Declaration Module:** `{station.decl_module}`",
        f"**Data Root:** `{_rel_path(station.root_path)}`",
    ]
    if decl is not None:
        seg_desc = ", ".join(type(s).__name__ for s in decl.segments) or "(root / unsegmented)"
        lines.extend(
            [
                f"**StationDecl Name:** `{decl.name}`",
                f"**Path Template:** `{decl.path_template}`",
                f"**Serialization:** `{decl.serialization}`",
                f"**Combinator Segments:** `{seg_desc}`",
                f"**Declared Phases:** `{', '.join(station.declared_phases) or '(none)'}`",
            ]
        )
    else:
        lines.append("**StationDecl:** *(Undeclared family)*")

    if station.model_class is not None:
        lines.append(
            f"**Canonical Model:** `{station.model_class.__module__}.{station.model_class.__name__}`"
        )

    if station.queue_meta is not None:
        qm = station.queue_meta
        lines.extend(
            [
                "### Pipeline Topology (`From -> Station -> To`)",
                f"**Purpose:** {qm.description}",
                f"**Sharding Strategy:** `{qm.sharding_strategy}`",
                f"**Upstream Producers:** {', '.join(f'`{m}`' for m in qm.from_models)}",
                f"**Downstream Consumers:** {', '.join(f'`{m}`' for m in qm.to_models)}",
            ]
        )

    # Check latest compaction/execution run journal if present under runs/
    runs_dir = station.root_path / "runs"
    if runs_dir.is_dir():
        try:
            run_files = sorted(runs_dir.glob("*.usv"), key=lambda p: p.name, reverse=True)[:3]
        except OSError:
            run_files = []
        if run_files:
            r_lines = ["### Recent Execution / Compaction Journals (`runs/`)"]
            for rf in run_files:
                r_lines.append(f"- `{rf.name}`")
            lines.append("\n".join(r_lines))

    return "\n\n".join(lines)


def _rel_path(path: Path) -> str:
    try:
        return f"data/{path.relative_to(paths.root)}"
    except ValueError:
        return str(path)


def _human_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"
