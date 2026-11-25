# Distributed Data Update Propagation

## Overview
This document describes the **Tiered Distributed Data Paradigm** implemented in `cocli`. This system handles high-availability scraping and real-time coordination across a heterogeneous cluster (Raspberry Pi nodes, cloud workers, and laptop hubs) while ensuring eventual consistency via S3.

**Stations disposition (2026-07-23):** Concurrent field updates (e.g. one user sets
company `phone`, another sets `address`) are **first-class stations log facts** —
decision [0009](https://github.com/bizkite-co/stations/blob/main/decisions/0009-field-update-records-as-log-facts.md).
Product code: `cocli/core/wal.py` (document-and-keep until LogEdge + Compactor cutover).
This is *not* the same instance as campaign index WALs (`docs/wal-strategy.md`).

## 1. The Tiered Strategy

The system prioritizes local, sub-second coordination while maintaining a durable, consolidated cloud record.

### Tier 1: Real-Time Gossip (Unicast UDP)
- **Mechanism**: UDP Unicast datagrams (Port 9999).
- **Discovery**: Triple-layered (mDNS, Static Config, Hardcoded Fallbacks).
- **Networking**: Containers use `--network host`.
- **Storage**: Centralized Journaling in `data/wal/{YYYYMMDD}_{node_id}.usv`.
- **Scope**: Used for **Mutable Field State** (phone, email, tags, last_enriched).
- **Conflict Resolution**: **Last-Write-Wins (LWW)** based on ISO-8601 timestamps.

### Tier 2: Large-Blob Durability (Worker -> S3)
- **Mechanism**: Worker nodes upload large, structured results directly to S3.
- **Path**: `s3://{bucket}/companies/{slug}/enrichments/{source}.md` (GLOBAL SHARED)
- **Scope**: Used for **Large Results** (website scrape dumps, head.html).
- **Consolidation**: Propagated via `aws s3 sync` to the Hub for local compilation.

### Tier 3: Consolidation & Hub Compaction (Hub -> S3)
- **Mechanism**: The **Laptop Hub** node pulls raw datagrams and blobs, merges them into monolithic `_index.md` files (FIMC pattern).
- **Persistence**: Hub uploads consolidated `_index.md` back to S3.
- **Shared Data**: Companies and People are stored at the S3 root (non-namespaced) to ensure cross-campaign accessibility.

---

## 2. Architecture Diagrams

### 2.1 Standard Update Propagation
When a worker (e.g., `coclipi`) completes a scrape:

```mermaid
sequenceDiagram
    participant W as Worker (coclipi)
    participant G as Gossip Bridge
    participant L as Laptop (Hub)
    participant S3 as AWS S3 (Global Pool)

    W->>W: 1. Save website.md locally
    W->>S3: 2. Upload website.md to global companies/ (Blob)
    W->>W: 3. Append field updates to data/wal/ (Journal)
    W->G: 4. Watchdog triggers change
    G-->>L: 5. UDP Unicast broadcast (Instant)
    L->>L: 6. Write USV to local data/wal/
```

### 2.2 Hub Compaction & Master Update
Periodically, the Hub node consolidates the cluster's work:

```mermaid
flowchart TD
    S3_BLOBS["S3 Global Blobs (companies/*/enrichments/*.md)"]
    S3_WAL["S3 Raw WALs (wal/*.usv)"]
    HUB["Laptop Hub"]
    COMPACT["Compaction Service (DuckDB)"]
    COMPILE["Website Compiler (Markdown Parsing)"]
    MASTER["Local _index.md (Consolidated)"]
    S3_MASTER["S3 Master Index (companies/*/_index.md)"]

    S3_BLOBS -->|1. Sync| HUB
    S3_WAL -->|1. Pull| HUB
    HUB -->|2. Ingest WAL| COMPACT
    HUB -->|2. Parse Blobs| COMPILE
    COMPACT -->|3. Merge Fields| MASTER
    COMPILE -->|3. Merge Content| MASTER
    MASTER -->|4. Push| S3_MASTER
```

---

## 3. Scenarios & Conflict Resolution

### Scenario A: Real-time Coordination
Worker A and Worker B update different fields for the same company (e.g., `phone` and `email`).
- **Resolution**: Both broadcast datagrams. Both nodes receive both updates and apply them to their local state.

### Scenario B: Field-Level Collision
Worker A and Worker B both find different `website_url` values for the same company at the same time.
- **Resolution**: **Last-Write-Wins (LWW)**. During compaction, the record with the latest ISO-8601 timestamp in the USV datagram wins.

### Scenario C: Laptop Catch-up
The laptop has been offline for 4 hours while the Pi cluster continued working.
1. **Sync**: Laptop runs `aws s3 sync s3://{bucket}/wal/ data/wal/`.
2. **Replay**: Laptop replays company WAL updates into entity files (historical note: `compact_all_companies` / `compact_wal.py` removed in stations strangler Phase 4; use product save/load paths).
3. **Reconnect**: Laptop rejoins the Gossip Bridge and starts receiving real-time updates again.

---

## 4. Implementation Details

- **USV Format**: `timestamp|node_id|target|field|value|causality` (using `\x1f` and `\x1e`).
- **Location**: `companies/{slug}/updates/{YYYYMMDD}_{node_id}.usv`.
- **Deduplication**: Handled by the `DatagramRecord` logic using field-level granularity.

---

## 5. AWS S3 Sync Operational Rules

All humans and AI agents operating on `cocli` data must adhere to these three canonical S3 synchronization rules:

1. **FOCUSSED SYNC ONLY**: Only run S3 sync on the smallest path branch folder that you have made changes on (for example, `companies/higginbotham/`, `people/richard-bendes/`, or `wal/relationships/`). Never run an unscoped root `aws s3 sync` during targeted data migrations.
2. **SYNC INDEX/QUEUE SCHEMAS AFTER CHANGES**: Change the code and deploy it first, then change the schemas/data locally, **and then push changes**.
3. **SYNC PUSH DELETE**: Whenever you clean up a data migration locally (such as retiring a `<company>-<person>` pseudo-company directory or removing a phantom company folder), push that deletion to S3 ASAP (`aws s3 rm --recursive s3://<bucket>/companies/<retired-slug>/`). The code must already be updated to handle the change and deployed.

---

## 6. Distributed Propagation for Person-Corp Untangling & Migration (ADR-014 / ADR-016)

When untangling a `<Company> - <Person>` pseudo-company into a sovereign `Company` (`companies/<org-slug>/_index.md`) and a sovereign `Person` (`people/<person-slug>/<person-slug>.md`), four storage layers must propagate across the Hub, S3, and Raspberry Pi nodes without resurrecting retired directories:

### 6.1 The Four Propagation Layers

1. **Layer 1 — Entity Field Updates (`wal/*.usv` -> `_index.md` / `<person>.md`)**:
   - Field changes on `Company` (`org_class`, `website_url`, `phone_number`) and `Person` (`department`, `role`, `work_phone`, `mobile_phone`, `alternate_emails`) are written to `companies/<slug>/_index.md` and `people/<slug>/<slug>.md` (and journaled via `wal/`).
2. **Layer 2 — Retained Relationship Journal (`wal/relationships/{YYYYMMDD}_{node_id}.usv`)**:
   - `worksFor`, `membership`, `parentOrganization`, and `department` facts are appended to node-sharded USV segments (`RELATIONSHIP_JOURNAL`).
   - Because each node writes to its own `{period}_{node_id}.usv` file, segments sync additively via `aws s3 sync data/wal/relationships/ s3://<bucket>/wal/relationships/` with zero write contention.
   - Because `aws s3 sync` does not preserve POSIX symlinks reliably, every node materializes `companies/<slug>/org.md`, `units/`, and `contacts/` locally by running `publish_relationship_journal(data_root=...)` after pulling `wal/relationships/`.
3. **Layer 3 — Activity Files (`notes/`, `meetings/`, `recordings/`)**:
   - Activity files are immutable timestamped files (`{timestamp}-call-{slug}.md`, `{timestamp}-email-{dir}-{slug}.md`, `recordings/{recording_sid}.wav`).
   - Before moving activity files from `companies/<pseudo-slug>/` into `companies/<org-slug>/`, stamp `person_slug: <person-slug>` (and `contact_name` on `CallNote`) in their YAML frontmatter so multi-person corporate activity timelines retain per-person attribution.
4. **Layer 4 — Zombie-Resurrection Prevention (`FOCUSSED SYNC ONLY` + `SYNC PUSH DELETE`)**:
   - `cocli smart-sync companies` (`cocli/services/sync_service.py`) pulls any S3 object whose key is missing locally. If a retired pseudo-company (`companies/higginbotham-richard-bendes/`) or phantom directory (`companies/richard-bendes/`, `companies/ChIJ.../`) is deleted only on local disk, the next `smart-sync` will re-download it from S3.
   - Therefore, every untangling operation must execute in strict sequence:
     1. Deploy updated code (`find_company_and_person_by_phone`, `person_slug` attribution).
     2. Stamp `person_slug` and merge `notes/`, `meetings/`, and `recordings/` into `companies/<org-slug>/`.
     3. Focused push of updated target prefixes:
        - `aws s3 sync data/wal/relationships/ s3://<bucket>/wal/relationships/`
        - `aws s3 sync data/people/<person-slug>/ s3://<bucket>/people/<person-slug>/`
        - `aws s3 sync data/companies/<org-slug>/ s3://<bucket>/companies/<org-slug>/`
     4. Explicit remote delete (`SYNC PUSH DELETE`) of retired prefixes:
        - `aws s3 rm --recursive s3://<bucket>/companies/<retired-slug>/`
     5. Rebuild local search cache (`build_cache()`).

---

## 7. Test Strategy for Person-Corp Untangling & Distributed Propagation

To guarantee that activity untangling, reverse-phone lookup, and distributed S3 propagation remain regression-free without hitting live S3 or Twilio APIs during `make test`, verification is structured into four tiers:

### Tier 1: Activity Model `person_slug` Round-Trip Unit Tests
- **Scope**: `CallNote`, `EmailNote`, `Meeting`, and `Note` (`cocli/models/companies/`).
- **Assertions**:
  - Saving a model with `person_slug="richard-bendes"` writes `person_slug: richard-bendes` into YAML frontmatter and reloads it identically via `.from_file()` and polymorphic `Note.from_file()`.
  - Legacy markdown files without `person_slug` load cleanly with `person_slug is None` and do not emit `person_slug: null` when re-saved.

### Tier 2: Reverse-Phone Lookup & Recording Ingestion Guard Tests
- **Scope**: `find_company_and_person_by_phone()`, `find_company_by_phone()` (`cocli/application/company_service.py`), and `sync_twilio_recordings()` (`cocli/application/call_recording_service.py`).
- **Assertions**:
  - **No Person-Slug-as-Company-Slug Bug**: When `company_cache.usv` contains a `type="person"` row matching the phone number (or when a `Person` has matching `phone`, `work_phone`, or `mobile_phone`), `find_company_and_person_by_phone()` resolves the person's open `worksFor` company slug from `wal/relationships/` (or `companies/*/contacts/<person_slug>`) and returns `(company_slug, person_slug)`. If a person has no linked company, it returns `(None, person_slug)`—never returning a `person_slug` as a `company_slug`.
  - **No Place-ID-as-Company-Slug Bug**: When falling back to `prospects.usv`, the lookup returns column `1` (`slug`), never column `0` (`place_id`, e.g., `ChIJ...`).
  - **Automatic Call Attribution**: `sync_twilio_recordings()` files recordings under `companies/<company_slug>/recordings/` and writes `CallNote`s with `person_slug` and `contact_name` populated when a person's phone number is matched.

### Tier 3: Idempotent Activity Untangling & Person Activity View Tests
- **Scope**: `get_company_activity()`, `get_person_activity()`, and `PersonDetail` TUI rendering.
- **Assertions**:
  - Activities merged from a `<company>-<person>` folder into `companies/<org-slug>/` carry `metadata["person_slug"]` in `get_company_activity()`.
  - `get_person_activity(person_slug)` returns all calls, recordings, emails, meetings, and notes across the person's `worksFor` organization(s) attributed to that person via `person_slug`, `contact_name`, email address (`email` + `alternate_emails`), or phone number (`phone` + `work_phone` + `mobile_phone`).
  - `PersonDetail` renders the person's open `worksFor` relationship(s) and attributed activity history.

### Tier 4: Live Data Audit Invariant Checks
- **Scope**: Repository / data-home audit verification.
- **Assertions**:
  - Zero phantom company directories (directories in `companies/` lacking `_index.md` that contain `notes/` or `recordings/`) exist.
  - All `contacts/<person-slug>` symlinks under `companies/<org-slug>/contacts/` resolve to existing `people/<person-slug>/` directories and match open `worksFor` / `membership` records in `wal/relationships/`.

