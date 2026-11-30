# ADR-017: 3-Column Miller Navigation (`Context | Focus | Content`) for CRM Entities and Stations

- **Status:** Accepted
- **Date:** 2026-11-29
- **Deciders:** Mark Stouffer, Antigravity
- **Related:** ADR-010 (Distributed Filesystem Queue), ADR-012 (Distributed Filesystem Index), ADR-014 (Org-Branch-Person Relationships), ADR-016 (W3C ORG Person-Corp Ontology)

## Context

As `cocli` grew across multi-person corporate accounts (`Companies <-> Contacts <-> Activity`) and high-fanout filesystem pipelines (`Stations`: sharded `Queues`, `Indexes`, `WAL` journals, and Frictionless Data `datapackage.json` sidecars), two UI bottlenecks emerged:

1. **Modal Popups Obscured Relational History:** Expanding a contact inside `CompanyDetail` previously opened a small static modal rather than navigating to a first-class workspace showing the person's sovereign profile, `worksFor` organizations, and attributed chronological activity (`calls`, `recordings`, `emails`, `notes`).
2. **Static Summary Panels Could Not Navigate High-Fanout Stations:** `QueueDetail` and `IndexDetail` displayed aggregate counts and static model descriptions, forcing operators out to the shell to inspect phases (`pending/`, `processing/`, `completed/`, `failed/`, `wal/`), shards, USV rows, Pydantic record validity, or Frictionless `datapackage.json` drift.

## Decision

Adopt a composable **3-Column Miller Layout (`Context | Focus | Content`)** (`cocli/tui/widgets/miller.py`) as the standard TUI building block for hierarchical and relational data navigation, and extend/adapt it per domain rather than forcing non-hierarchical forms into it.

### 1. Column Semantics

| Column | Role | Width | Responsibility |
| :--- | :--- | :--- | :--- |
| **Left** | `Context` | Fixed (`28–34` cols) | Anchors *where you are*: segments/filters, sovereign entity identity + `worksFor` links, or Station family/selector + breadcrumb. |
| **Middle** | `Focus` | `1fr – 1.2fr` | Active cursor list/table (`j`/`k`, `/` grep, `l`/`Enter` to slide deeper, `h` to slide up). |
| **Right** | `Content` | `1.5fr – 2fr` | Synchronous live inspector for the highlighted `Focus` item (`1:Data`, `2:Schema`, `3:Lineage`, or full message/call/transcript body). |

### 2. Five Production Textual Invariants (`cocli/tui/widgets/miller.py`)

Validating the pattern on `PeopleSearchView`, `PersonDetail`, and `StationsBrowserView` uncovered five critical Textual invariants:

1. **Synchronous `Content` Rendering (`SyncMarkdown`):** Never call `textual.widgets.Markdown.update()` on `Focus` cursor movement. `Markdown.update()` schedules parsing onto `loop.run_in_executor(None, ...)`, which stalls behind background sync threads (`PiSyncService`, Twilio checks) and drops rapid `j`/`k` updates. `SyncMarkdown(Static)` renders `rich.markdown.Markdown` synchronously on the UI frame in `<0.1ms` and resets `VerticalScroll.scroll_home(animate=False)`.
2. **Preserve `DataTable`'s Reactive `cursor_type` (`MillerFocusTable`):** Never declare `cursor_type = "row"` as a class attribute on a `DataTable` subclass—doing so overwrites Textual's `Reactive` descriptor with a `str` and silently breaks `RowHighlighted`. Pass `kwargs.setdefault("cursor_type", "row")` in `__init__` and emit `CursorRowChanged` from `watch_cursor_coordinate`.
3. **Declare `h` / `l` in Widget `BINDINGS`, Not Only `on_key`:** Because `CocliApp.BINDINGS` binds `h` (`navigate_up`) and `l` (`select_item`) globally and Textual evaluates `BINDINGS` before bubbling `on_key`, Miller workspaces must declare `h` and `l` in their own `BINDINGS` so intra-column sliding runs before app-level navigation.
4. **Explicit Focus Handoff & Async `ListView.clear()` Safety:** Call `app.set_focus(None)` before hiding parent views (`display = False`), and avoid fixed DOM `id=` strings on dynamically rebuilt `ListItem` rows (`ListView.clear()` unmounts asynchronously and raises `DuplicateIds` on rapid re-renders).
5. **Index-First Bounded Scanning (`station_browser_service.py`):** Never run `Path.rglob()` or unbounded `os.walk()` on sharded `queues/` or `companies/`. Bound directory reads with `os.scandir` + `itertools.islice` (`MAX_DIR_SCAN = 250`), stream `.usv` lines up to `MAX_USV_ROWS = 200` on `/` grep, and run Pydantic `validate_record()` / `model_validate()` only on the single highlighted record in `Content`.

### 3. Adopted Workspaces & Intentional Exceptions

- **Adopted on `People` (`Space p` & `CompanyDetail -> Contacts -> Enter/l`):**
  - `PeopleSearchView`: `PersonTemplateList | PersonList | PersonPreview`
  - `PersonDetail`: `Person & Works-For Orgs | PersonActivityTable | ActivityContent`
- **Adopted on `Stations` (`Space s`, `Admin > Stations (Miller)`, or `m` from `Queues`/`Indexes`):**
  - `StationsBrowserView`: `Station Family & Selector | Phases -> Shards -> Files -> USV Rows (/ grep) | 3-Mode Station Inspector (1:Data, 2:Frictionless Schema, 3:Screaming Architecture Lineage)` with `o` jump to `CompanyDetail` / `PersonDetail`.
- **Intentional Exceptions ("Modify or Skip Where Needed"):**
  - Data-entry forms (`CallLogModal`, `EmailComposeModal`, `EditContactModal`) and telemetry dashboards (`ClusterView`, `StatusView`, `Operations` runner) retain specialized layouts rather than artificial 3-column splits.

## Consequences

- **Positive:** Operators can traverse `Queues -> Phase -> Shard -> Task/USV Row`, grep USV streams in-place, verify Frictionless `datapackage.json` hashes and `StationDecl` phase conformance side-by-side with raw data, and jump straight to sovereign `Company` or `Person` records (`o`) without leaving the TUI.
- **Positive:** Shared `MillerColumns`, `MillerPane`, `MillerFocusTable`, and `SyncMarkdown` primitives eliminate duplicated boilerplate across `people_search.py`, `person_detail.py`, and `stations_browser.py`.
- **Neutral:** Existing `Admin > Queues` (`gm-list` inline HTML audit) and `Admin > Indexes` views remain intact and link into `StationsBrowserView` via `m`.
