# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**cocli** is a Python CLI tool for managing a plain-text CRM system. It enables importing, querying, enriching, and managing company and person data while supporting distributed scraping across multiple worker types (Raspberry Pi, AWS Fargate, local).

**Core stack:**
- Python 3.9+, managed with `uv` (faster pip replacement)
- Typer for CLI framework with subcommand architecture
- Pydantic for data validation and models
- Pytest + pytest-bdd for BDD-style testing
- Mypy (strict mode) + Ruff for type checking and linting
- Playwright for web automation/scraping
- Textual for terminal UI (TUI)
- FastAPI + Uvicorn for enrichment services

## Getting Started

```bash
# Install dependencies (creates .venv)
make install

# Run any cocli command
uv run cocli --help
# Or after activating: source .venv/bin/activate && cocli --help

# Run tests
make test

# Run specific test file
make test-file FILE=tests/test_example.py

# Type check and lint (incremental with caching)
make lint

# Build distributables
make build

# Run TUI in dev mode with auto-reload
make dev
```

## Architecture and Key Patterns

### "From-Model-to-Model" Transformation (ADR-001)

The core philosophy: treat every CLI command as an explicit data transformation from one Pydantic model to another. This ensures:
- Clear, composable logic
- Testable business logic independent of CLI
- Explicit data flows

See `docs/adr/from-model-to-model.md` for details.

### Directory Structure

```
cocli/
├── main.py                # Entry point, registers all command groups
├── commands/              # Thin Typer adapters (leaf layer; no business logic)
│   ├── enrich.py
│   ├── audit.py
│   ├── query.py
│   ├── companies.py
│   ├── data.py
│   └── campaign/
├── core/                  # Substrate primitives (queue/WAL/index, config, paths)
│   ├── config.py          # Campaign/environment configuration
│   ├── paths.py           # Data directory paths
│   ├── models.py          # Shared Pydantic models
│   ├── bootstrap.py       # Environment initialization
│   ├── cache.py           # Website/domain caching
│   ├── queue/             # Filesystem/S3 queue + claim/lease protocol
│   └── audit/             # Schema validation and auditing
├── application/           # Domain/orchestration services (product-specific)
├── services/              # Low-level infra drivers: SSH, Docker, S3, WAL ops
├── scrapers/              # Web scrapers (Google Maps, general sites)
├── enrichment/            # Data enrichment services
├── importers/             # CSV/data importers
├── models/                # Domain-specific Pydantic models
├── compilers/             # Data compilation/indexing
├── renderers/             # Output formatters (KML, CSV, etc.)
├── tui/                   # Textual TUI implementation
├── web/                   # FastAPI enrichment service
└── utils/                 # Utilities (formatting, file ops, etc.)
```

### Three-tier layering (do not collapse these axes)

Two orthogonal boundaries — do not treat them as one:

**Axis 1 — library extraction (stations substrate vs cocli product)**

| Layer | Role | Library extraction? |
| :--- | :--- | :--- |
| `cocli/core/` | Queue, WAL, index, claim/lease, path grammar, schema/audit machinery | **Yes** — candidates for the reusable stations/file-path-queue library |
| `cocli/application/` + `cocli/services/` | Everything product-specific to the CRM/ops platform | **No** — stays in cocli regardless of which of those two dirs a module lives in |

**Axis 2 — intra-product split (only among non-extraction code)**

| Layer | Role | Examples |
| :--- | :--- | :--- |
| `cocli/application/` | Domain and orchestration services | MeetingService, TaskService, WorkerService, CompanyService |
| `cocli/services/` | Low-level infrastructure drivers | ClusterService (SSH/Docker on Pi nodes), S3/WAL drivers, deployment helpers |
| `cocli/commands/` | Thin CLI adapters over application/services | Typer option parsing, exit codes, user-facing messages |

`application/` vs `services/` is orchestration-vs-infra-driver *inside* cocli. It is not the
stations extraction cut line. Placing `ClusterService` under `services/` (SSH + docker exec)
follows Axis 2 correctly; it was never an extraction candidate. When in doubt: if it is typed
path-queue / WAL / index substrate, it belongs in `core/`; if it is cocli product logic, choose
`application/` (domain) or `services/` (infra driver) — never invent a third story about
extraction from those two.

Enforced by import-linter contracts in `pyproject.toml` (`core`/`models` must not import
`application`, `services`, `commands`, or `tui`). Detail: `docs/cli/target-tree.md`.

### Campaign Configuration

Commands operate in the context of a **campaign** (a named workspace with its own data directory and AWS profile). Configure in `cocli_config.toml`:

```toml
[campaigns.my-campaign]
data_home = "/path/to/data"
aws = { profile = "my-profile", region = "us-east-1" }
```

Campaigns are resolved in order:
1. `--campaign` CLI flag
2. Default campaign from config
3. Error if neither exists

### Frictionless Data Standards

Data integrity is enforced via Frictionless Data schemas:
- Sharded `.usv` files (headerless, using `\x1f` UNIT_SEP delimiter)
- Schemas defined in `datapackage.json`
- Validation via `scripts/audit_*.py` and `cocli audit fs` commands
- Identity traceability from Discovery → Enrichment

See `docs/data-management/DIRECTORY-DATA-STRUCTURE.md` and `docs/_schema/traceability.md`.

### Known Issues and Architectural Constraints

#### AWS S3 Sync Rules
- **FOCUSSED SYNC ONLY**: Only run S3 sync on the smallest path branch folder that you have made changes on (e.g., `aws s3 sync data/companies/higginbotham/ s3://<bucket>/companies/higginbotham/` and `aws s3 sync data/wal/relationships/ s3://<bucket>/wal/relationships/`). Never run an unscoped root `aws s3 sync` during targeted migrations.
- **SYNC INDEX/QUEUE SCHEMAS AFTER CHANGES**: Change the code and deploy it, then change the schemas locally, AND THEN PUSH CHANGES.
- **SYNC PUSH DELETE**: If you clean up a data migration locally (such as retiring a `<company>-<person>` pseudo-company directory or purging a phantom company directory), push that cleanup/deletion to S3 ASAP (`aws s3 rm --recursive s3://<bucket>/companies/<retired-slug>/`). The code must already be updated to handle the change and deployed; otherwise `cocli smart-sync companies` will resurrect deleted folders from S3 as zombies.

**AWS Fargate + Google Maps Scraping:** Google Maps conclusively blocks Fargate IP ranges. Use Raspberry Pi workers for Google Maps detail tasks; Fargate is suitable for general website enrichment only.

**Tailscale dependency (Pi cluster LAN sync):** the Pi-to-dev-machine background file sync (`rsync --daemon` over `tailscale0`, replacing periodic full-tree `rsync` pulls for `pending/`/`completed/` queue state - see task-agent ticket `set-up-lsyncd-push-based-lan-sync-from-pi-nodes-to-dev-machine-sandboxed-via-rrsync`) depends on Tailscale for NAT traversal, since dev machines behind WSL2/home-router NAT aren't otherwise reachable from the Pi cluster's LAN. Tailscale's free tier caps devices/users - if that becomes a real constraint, `cocli sync pi-results` (S3-independent, SSH+rsync PULL, no Tailscale involved) remains available with no code changes for existing pull-based sync/audit tooling, but the rsync-daemon push path itself would need to be explicitly disabled - it isn't behind a feature flag.

**TUI double pane/table headers (Windows Terminal + Sixel):** the recurring "double titles on two rows" bug is NOT a widget-structure or `border_title` issue - three border_title fixes (57690e62, 5cb130c1, 7eada11e) could never work because no code sets non-empty titles and Textual 6 renders border titles from the private `_border_title`, which stays `None`. Actual cause (2026-09-13): `textual_image`'s Sixel widget injects raw DCS + absolute-cursor escapes into Textual's *differential* updates; Windows Terminal's sixel cursor/scroll handling desyncs the compositor, leaving stale rows. Fix (2026-09-14, `cocli/utils/textual_utils.py:get_image_widget_class`): (1) the sixel payload is clamped half a cell short of the widget's bottom edge so WT's sub-cell rasterization overflow can't scroll the viewport and duplicate the bottom row (the stale-keymaps-above-Footer glitch); (2) a flag-gated two-stage heal runs after every sixel-injecting frame - a full absolute-positioned repaint, then a text-only pass over the rows below the image that contains no DCS and therefore cannot re-create the corruption it erases. Escape hatches: `COCLI_IMAGE_BACKEND=halfcell|unicode|tgp|none`; `scripts/wt_sixel_repro.py` is a dependency-free repro for a microsoft/terminal upstream issue. WezTerm: deferred 2026-09-14 - textual_image's flaky DA1 probe fails there (falls back to pixelated halfcell); force with `COCLI_IMAGE_BACKEND=sixel` and enable `enable_sixel_windows` in wezterm.lua if revisiting. Regression tests in `tests/tui/test_screenshot_image_backend.py` assert on *rendered output* (single header rows), not suppression mechanics.

## Common Development Tasks

### Running Tests

```bash
# All tests
make test

# Unit tests only
make test-unit

# E2E tests (requires 1Password CLI)
make test-e2e

# TUI integration tests
make test-tui-integration

# Single test file
make test-file FILE=tests/test_audit.py

# Run with pytest directly
pytest tests/ -k "test_name" -v
```

**BDD Testing:** Test specs are in `.feature` files (Gherkin syntax); implementations are step definitions in `tests/test_*.py` using `pytest-bdd`.

### Debugging

- **VSCode launch configs** in `.vscode/launch.json` (e.g., "Python: cocli import-data Debug")
- **TUI log:** `tail -f ~/.local/share/cocli/logs/tui.log`
- **Latest log:** `make logf` or `make logname`
- **Mypy daemon:** `mise run mypy-daemon-start` (faster iteration)

### Type Checking and Linting

```bash
# Lint + type check (incremental)
make lint

# Ruff check/fix
ruff check . --fix

# Mypy strict mode
mypy --config-file pyproject.toml .
```

**Strict Mypy enabled.** Type every function parameter and return. See `pyproject.toml` for mypy config (disables for `website_cache`, `campaign_app`, `company_detail`).

## Key Files to Know

- **`pyproject.toml`**: Dependencies, entry points, build config, mypy/ruff settings
- **`Makefile`**: Development tasks (install, test, lint, build, commit, audit commands)
- `.mise.toml`: Tool versions (Python 3.12) and preset tasks
- `.env`: Environment overrides (e.g., `COCLI_CAMPAIGN`, `OP_SERVICE_ACCOUNT_TOKEN`)
- `cocli_config.toml`: Campaign definitions and AWS profiles
- `VERSION`: Semantic version for the package

## Data and Environment

- **Default data home:** `~/.local/share/cocli/` (XDG Base Directory Spec)
- **Override:** Set `COCLI_DATA_HOME` environment variable
- **Environment modes:** `DEV` (local), `UAT` (integration), `PROD` (production) — set via `COCLI_ENVIRONMENT`
- **1Password integration:** Uses `onepassword-sdk` for credential management; enable with `OP_SERVICE_ACCOUNT_TOKEN` or `OP_ACCOUNT`

## Web Interface (Turboship Status Page)

The project includes a static website (`cocli/web/`) integrated with the CLI:
- Built with Eleventy + Nunjucks templates
- Shared navbar and cookie-based SSO
- Design tokens for consistent theming (light/dark modes)
- Located in `cocli/web/src/` with output in `cocli/web/dist/`

Relevant commands: `cocli render` outputs to the web directory for static deployment.

## Code Standards

- **Imports:** Group stdlib, third-party, local with blank lines
- **Type hints:** Required on all function signatures (mypy strict)
- **Models:** Use Pydantic for validation; place in `cocli/models/`
- **Commands:** Implement in `cocli/commands/` as Typer subcommands
- **Naming:** snake_case for functions/vars, CamelCase for classes/models
- **Docstrings:** Use type hints to document intent; docstrings only if WHY is non-obvious
- **Testing:** BDD style with Gherkin `.feature` files and step definitions; mock external APIs

## Relevant ADRs and Docs

- **ADR-001:** From-Model-to-Model transformation pattern (`docs/adr/from-model-to-model.md`)
- **ADR-002:** Docker worker stability and hot-patching (`docs/adr/docker-worker-stability.md`)
- **ADR-014:** Org, branch, and person relationships (`docs/adr/014-org-branch-person-relationships.md`)
- **ADR-016:** W3C ORG, Schema.org, and vCard Person-Corp Relational Ontology (`docs/adr/016-w3c-org-person-corp-ontology.md`)
- **Org/Person-Corp JSON Schema:** Canonical ontology schema (`docs/_schema/ontology/org-person-corp.schema.json`)
- **Index Intermediates:** Search index creation pattern (`docs/data-management/INDEX-INTERMEDIATES.md`)
- **Test Plan:** Comprehensive testing strategy (`docs/development/test-plan.md`)
- **Architecture:** Application structure and design (`docs/architecture/structure.md`)

See `docs/README.md` for the full documentation index.

### Org, Branch, Department, and Person-Corp Ontology (ADR-014 & ADR-016)

- **Sovereign Entities:** Companies (`companies/<slug>/_index.md`), People (`people/<slug>/<slug>.md`), and Domains (`domains/<domain>/_index.md`) are sovereign records. Never create `<Company> - <Person>` pseudo-company folders for individual employees.
- **Organization Classifications (`Company.org_class`):**
  - `formalOrganization` (`org:FormalOrganization`): Legal entity / corporate headquarters (e.g., `companies/higginbotham`, displayed with a cyan `(HQ)` badge in the TUI).
  - `organizationalUnit` (`org:OrganizationalUnit`): Branch office with its own address/phone/staff, linked via `parentOrganization` in `wal/relationships/`.
  - `department` (`schema:department`): Functional department unit (e.g., `IT`).
- **Department vs. Role on `Person`:**
  - `Person.department` stores the organizational unit (`"IT"`).
  - `Person.role` stores the formal job title (`"Director of Data and Development"`). Never overload `Person.role` with a department name.
- **Typed Contact Points (`ContactPoint` / vCard):**
  - `Person.work_phone` (`p` in email signatures, work direct line), `Person.mobile_phone` (`c` in email signatures, cell phone), and `Person.phone` (default dialable line).
  - `Person.email` (canonical primary email) and `Person.alternate_emails` (secondary domain aliases, e.g., `.net` vs `.com`).
- **Person-Corp Relational Join (`RELATIONSHIP_JOURNAL`):**
  - Stored as append-only USV records in `wal/relationships/{period}_{writer}.usv` (`cocli/core/relationship_log.py`) and materialized into `companies/<slug>/org.md`, `units/`, and `contacts/` symlinks via `publish_relationship_journal` (`cocli/application/relationship_present.py`).

## Deployment and Scripts

### Cluster Deployment

Deploy code changes to the Raspberry Pi worker cluster using the registry-based pipeline:

```bash
# Deploy to all nodes (hub + children, staged rollout)
uv run cocli cluster deploy-hotfix --campaign turboship

# Deploy to a specific node
uv run cocli cluster deploy-hotfix --node cocli5x0 --campaign turboship

# Deploy only child nodes (non-hub)
uv run cocli cluster deploy-hotfix --children --campaign turboship
```

**Process:**
1. Syncs code to hub via rsync
2. Hub rebuilds Docker image, verifies it, pushes to registry
3. Child nodes pull the verified image, restart containers
4. Hash-based verification at each stage ensures code is correctly deployed

See `cocli cluster deploy-hotfix --help` for all options.

### Infrastructure

- **Docker:** `Dockerfile` at root; worker images in `docker/rpi-worker/`
- **Scrapers:** Distributed across Raspberry Pi (Google Maps) and AWS Fargate (enrichment)
- **Scripts:** `scripts/` directory includes campaign auditing, cleanup, and import utilities
- **CDK:** AWS infrastructure code in `cdk_scraper_deployment/`

## Contact & Help

For help with Claude Code, use `/help`. For project feedback or bugs, report at https://github.com/anthropics/claude-code/issues.
