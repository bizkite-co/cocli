# POLICY: frictionless-data-policy-enforcement
from __future__ import annotations

import logging
import os
import platform
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional, Union

from .ordinant import IndexIdentity, QueueIdentity, StateFolder

if TYPE_CHECKING:
    from stations.segments import Phases

from pydantic import BaseModel

logger = logging.getLogger(__name__)


class ValidatedPath(BaseModel):
    path: Path

    def exists(self) -> bool:
        return self.path.exists()

    def mkdir(self, parents: bool = False, exist_ok: bool = False) -> None:
        self.path.mkdir(parents=parents, exist_ok=exist_ok)

    def __truediv__(self, other: str) -> Path:
        return self.path / other

    def __str__(self) -> str:
        return str(self.path)


def get_validated_dir(path: Path, description: str) -> ValidatedPath:
    try:
        return ValidatedPath(path=path.absolute())
    except Exception:
        return ValidatedPath(path=path.absolute())


class PathObject:
    """Base class for hierarchical path objects with .ensure() support."""

    def __init__(self, path_factory: Callable[[], Path]):
        self._path_factory = path_factory

    @property
    def path(self) -> Path:
        return self._path_factory()

    def ensure(self) -> Path:
        p = self.path
        p.mkdir(parents=True, exist_ok=True)
        return p

    def mkdir(self, parents: bool = False, exist_ok: bool = False) -> None:
        self.path.mkdir(parents=parents, exist_ok=exist_ok)

    def __str__(self) -> str:
        return str(self.path)

    def __truediv__(self, other: str) -> Path:
        return self.path / other

    def exists(self) -> bool:
        return self.path.exists()

    def is_dir(self) -> bool:
        return self.path.is_dir()


class QueuePaths(PathObject):
    """Phase directories for one campaign queue.

    Which phases exist is declared by the queue's ``StationDecl`` (0010), not
    by this class. ``StateFolder`` remains the static gate; the decl is the
    runtime one, so a queue cannot quietly grow a phase its station never
    declared — the gm-list lesson, where a copied decl disagreed with disk for
    months without anything failing.
    """

    def __init__(
        self, path_factory: Callable[[], Path], queue_name: Optional[str] = None
    ):
        super().__init__(path_factory)
        self.queue_name = queue_name

    def _declared_phases(self) -> Optional[Phases]:
        """Phases declared by this queue's station, or None if unidentified."""
        if self.queue_name is None:
            return None
        # Lazy: station_defs imports models, which import this module.
        from stations.segments import collect_phases

        from cocli.station_defs.campaigns.queues import station_for_queue

        return collect_phases(station_for_queue(self.queue_name).segments)

    def state(self, folder: StateFolder) -> Path:
        declared = self._declared_phases()
        if declared is not None and not declared.is_phase(folder):
            raise ValueError(
                f"queue {self.queue_name!r} has no phase {folder!r}; "
                f"its station declares {declared.names!r}. Add the phase to the "
                f"StationDecl in cocli/station_defs/campaigns/queues/ if it is real."
            )
        return self.path / folder

    @property
    def pending(self) -> Path:
        return self.state("pending")

    @property
    def completed(self) -> Path:
        return self.state("completed")

    @property
    def sideline(self) -> Path:
        return self.state("sideline")

    @property
    def wal(self) -> Path:
        return self.state("wal")

    @property
    def inputs(self) -> Path:
        """Returns the inputs directory for the discovery-gen queue (target locations, etc)."""
        from cocli.station_defs.campaigns.queues import DISCOVERY_GEN_INPUTS_LAYOUT

        return self.path / DISCOVERY_GEN_INPUTS_LAYOUT

    @property
    def master(self) -> Path:
        """Returns the master mission file for the discovery-gen queue."""
        from cocli.station_defs.campaigns.queues import DISCOVERY_GEN_MISSION_FILE

        return self.path / DISCOVERY_GEN_MISSION_FILE


class IndexPaths(PathObject):
    """Phase directories for one campaign index.

    Which phases exist is declared by the index's ``StationDecl`` (0010), not
    by this class. Unlike ``QueuePaths`` this does not raise yet: only a
    minority of live index families are declared, so a raising ``IndexPaths``
    would break working code before ``cocli audit stations`` could report it.
    ``runs/`` is layout (operation logs), not a phase.
    """

    def __init__(
        self, path_factory: Callable[[], Path], index_name: Optional[str] = None
    ):
        super().__init__(path_factory)
        self.index_name = index_name

    def _declared_phases(self) -> Optional[Phases]:
        if self.index_name is None:
            return None
        from stations.segments import collect_phases

        from cocli.station_defs.campaigns.indexes import station_for_index

        station = station_for_index(self.index_name)
        if station is None:
            return None
        return collect_phases(station.segments)

    def declared_phases(self) -> Optional[tuple[str, ...]]:
        """Phase names from this family's StationDecl, or None if undeclared."""
        phases = self._declared_phases()
        return phases.names if phases is not None else None

    def state(self, folder: str) -> Path:
        """Return ``<index>/<folder>``.

        When this family is declared, ``folder`` should be a declared phase.
        This method does not raise if it is not — the validator reports that
        drift. Known layout names belong on ``.runs``, not here.
        """
        return self.path / folder

    @property
    def wal(self) -> Path:
        return self.state("wal")

    @property
    def checkpoint(self) -> Path:
        name = self.index_name or self.path.name
        if name == IndexIdentity.PROSPECTS:
            return self.path / "prospects.usv"
        return self.path / f"{name}.usv"

    @property
    def checkpoint_filename(self) -> str:
        return self.checkpoint.name

    @property
    def runs(self) -> Path:
        from cocli.station_defs.campaigns.indexes import INDEX_RUNS_LAYOUT

        return self.path / INDEX_RUNS_LAYOUT

    @property
    def datapackage(self) -> Path:
        return self.path / "datapackage.json"


class CampaignPaths(PathObject):
    @property
    def indexes(self) -> Path:
        return self.path / "indexes"

    def index(self, name: Union[IndexIdentity, str], ensure: bool = False) -> IndexPaths:
        str_name = name.value if isinstance(name, IndexIdentity) else name
        obj = IndexPaths(lambda: self.indexes / str_name, index_name=str_name)
        if ensure:
            obj.ensure()
        return obj

    @property
    def queues(self) -> Path:
        return self.path / "queues"

    @property
    def raw(self) -> Path:
        return self.path / "raw"

    def queue(self, name: Union[QueueIdentity, str], ensure: bool = False) -> QueuePaths:
        str_name = name.value if isinstance(name, QueueIdentity) else name
        obj = QueuePaths(lambda: self.queues / str_name, queue_name=str_name)
        if ensure:
            obj.ensure()
        return obj


    @property
    def exports(self) -> Path:
        return self.path / "exports"

    @property
    def job_runs(self) -> Path:
        return self.path / "job-runs"

    @property
    def lifecycle(self) -> Path:
        return self.indexes / "lifecycle" / "lifecycle.usv"

    @property
    def config(self) -> Path:
        return self.path / "config.toml"


class EntryPaths(PathObject):
    @property
    def index(self) -> Path:
        return self.path / "_index.md"

    @property
    def tags(self) -> Path:
        return self.path / "tags.lst"

    @property
    def enrichments(self) -> Path:
        return self.path / "enrichments"

    def enrichment(self, name: str) -> Path:
        if not name.endswith(".md") and not name.endswith(".html"):
            name = f"{name}.md"
        return self.enrichments / name

    def meeting(self, filename: str) -> Path:
        if not filename.endswith(".md"):
            filename = f"{filename}.md"
        return self.path / "meetings" / filename


class CollectionPaths(PathObject):
    def entry(self, slug_or_path: str | Path, ensure: bool = False) -> EntryPaths:
        if isinstance(slug_or_path, Path):
            obj = EntryPaths(lambda: slug_or_path)
        else:
            obj = EntryPaths(lambda: self.path / slug_or_path)

        if ensure:
            obj.ensure()
        return obj


class WalPaths(PathObject):
    @property
    def root(self) -> Path:
        return self.path

    def journal(self, node_id: str, date_str: Optional[str] = None) -> Path:
        if not date_str:
            from datetime import UTC, datetime

            date_str = datetime.now(UTC).strftime("%Y%m%d")
        return self.path / f"{date_str}_{node_id}.usv"

    def glob(self, pattern: str) -> Iterator[Path]:
        return self.path.glob(pattern)


def get_data_home() -> Path:
    """Determines the root data directory, respecting COCLI_DATA_HOME.

    When COCLI_DATA_HOME is set, it is used AS-IS. The symlink already
    handles which data environment is desired. No suffix manipulation.

    When COCLI_DATA_HOME is not set, platform defaults are used:
    - PROD environment: uses platform default directly
    - Non-PROD environments: append _env suffix to platform default
    """
    from .environment import Environment, get_environment

    if "COCLI_DATA_HOME" in os.environ:
        # Use COCLI_DATA_HOME as-is, no symlink resolution or suffix manipulation
        return Path(os.environ["COCLI_DATA_HOME"]).expanduser().resolve()

    # Platform defaults
    if platform.system() == "Windows":
        base = (
            Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
            / "cocli"
        )
    elif platform.system() == "Darwin":
        base = Path.home() / "Library" / "Application Support" / "cocli"
    else:
        base = Path.home() / ".local" / "share" / "cocli"
    prod_base = base / "data"

    env = get_environment()
    if env == Environment.PROD:
        return prod_base
    else:
        return prod_base.parent / f"{prod_base.name}_{env.value}"


class S3QueuePaths:
    def __init__(self, c_slug: str, q_name: Union[QueueIdentity, str]):
        str_q = q_name.value if isinstance(q_name, QueueIdentity) else q_name
        self.base = f"campaigns/{c_slug}/queues/{str_q}/"

    def pending(self, shard: str = "", task_id: str = "") -> str:
        res = self.base + "pending/"
        if shard:
            res += f"{shard}/"
            if task_id:
                res += f"{task_id}/"
        return res


class S3CampaignPaths:
    def __init__(self, campaign_slug: str):
        self.slug = campaign_slug
        self.root = f"campaigns/{campaign_slug}/"

    def index(self, name: Union[IndexIdentity, str]) -> str:
        str_name = name.value if isinstance(name, IndexIdentity) else name
        return f"{self.root}indexes/{str_name}/"

    def queue(self, name: Union[QueueIdentity, str]) -> S3QueuePaths:
        return S3QueuePaths(self.slug, name)

    def config(self) -> str:
        return f"{self.root}config.toml"


class S3TwilioCampaignPaths:
    """Campaign-scoped Twilio event and consent-index keys."""

    def __init__(self, campaign_slug: str):
        self.slug = campaign_slug
        self.root = f"twilio/{campaign_slug}/"
        self.consent_root = self.root + "consent/"

    @property
    def consent_index(self) -> str:
        return self.consent_root + "index.usv"

    def consent_event(self, event_id: str) -> str:
        return f"{self.consent_root}events/{event_id}.json"



class S3DataPaths:
    def bucket(self, base_name: str) -> str:
        """Returns the environment-aware bucket name."""
        from .environment import Environment, get_environment

        env = get_environment()
        if env == Environment.PROD:
            return base_name

        # Suffix with environment name for isolation
        if base_name.endswith(f"-{env.value}"):
            return base_name
        return f"{base_name}-{env.value}"

    def campaign(self, slug: str) -> S3CampaignPaths:
        return S3CampaignPaths(slug)

    def twilio_campaign(self, slug: str) -> S3TwilioCampaignPaths:
        return S3TwilioCampaignPaths(slug)

    def company(self, slug: str) -> str:
        return f"companies/{slug}/"

    def company_index(self, slug: str) -> str:
        return f"companies/{slug}/_index.md"

    def website_enrichment(self, slug: str) -> str:
        return f"companies/{slug}/enrichments/website.md"

    @property
    def status_root(self) -> str:
        from .environment import Environment, get_environment

        env = get_environment()
        if env == Environment.PROD:
            return "status/"
        return f"{env.value}/status/"

    def heartbeat(self, hostname: str) -> str:
        return f"{self.status_root}{hostname}.json"


class DataPaths:
    """
    Central Authority for Data Directory Paths (OMAP Implementation).
    Uses lazy factories to ensure paths always reflect current environment.
    """

    def __init__(self) -> None:
        self.s3 = S3DataPaths()
        self._root: Optional[Path] = None

    @property
    def root(self) -> Path:
        return self._root or get_data_home()

    @root.setter
    def root(self, value: Path) -> None:
        self._root = value

    @root.deleter
    def root(self) -> None:
        self._root = None

    @property
    def campaigns(self) -> Path:
        return self.root / "campaigns"

    def campaign(self, slug: str) -> CampaignPaths:
        return CampaignPaths(lambda: self.root / "campaigns" / slug)

    def twilio_campaign(self, slug: str) -> PathObject:
        """Local mirror for Twilio data stored under twilio/<campaign>/."""
        return PathObject(lambda: self.root / "twilio" / slug)

    @property
    def companies(self) -> CollectionPaths:
        return CollectionPaths(lambda: self.root / "companies")

    @property
    def people(self) -> CollectionPaths:
        return CollectionPaths(lambda: self.root / "people")

    @property
    def domains(self) -> CollectionPaths:
        """One entry per domain (higginbotham.com, not higginbotham-com)
        - shared facts/artifacts for a domain that multiple company
        records (branches, brokers) can point to instead of each
        duplicating them. Always slug the domain with slugdotify()
        (core/text_utils.py), never the dash-only slugify() - that's
        what DomainRecord.get()/save() (models/domain_record.py) already
        do; call through those rather than paths.domains.entry() directly
        so nothing has to remember which slugger to use."""
        return CollectionPaths(lambda: self.root / "domains")

    @property
    def do_not_call(self) -> Path:
        """Shared, campaign-independent do-not-call registry (keyed by
        phone - a person's DNC status follows them, not a campaign)."""
        return self.root / "do-not-call"

    @property
    def global_exclusions(self) -> Path:
        """Shared company-level exclusion list, checked in addition to
        (not instead of) each campaign's own exclusions - see
        core/exclusions.py."""
        return self.root / "exclusions"

    @property
    def wal(self) -> WalPaths:
        return WalPaths(lambda: self.root / "wal")

    @property
    def sms_inbox(self) -> PathObject:
        """Directory for incoming SMS messages that could not be matched to an existing company."""
        return PathObject(lambda: self.root / "inbox" / "sms")

    @property
    def indexes(self) -> Path:
        return self.root / "indexes"

    # --- Legacy Delegation Methods ---
    def queue(self, campaign_slug: str, queue_name: Union[QueueIdentity, str]) -> QueuePaths:
        return self.campaign(campaign_slug).queue(queue_name)


    def campaign_indexes(self, campaign_slug: str) -> Path:
        return self.campaign(campaign_slug).indexes

    def campaign_exports(self, campaign_slug: str) -> Path:
        return self.campaign(campaign_slug).exports

    def campaign_exclusions(self, campaign_slug: str) -> Path:
        return self.campaign(campaign_slug).indexes / "exclude"

    def campaign_prospect_index(self, campaign_slug: str) -> Path:
        return self.campaign(campaign_slug).index(IndexIdentity.PROSPECTS).path

    def wal_journal(self, node_id: str, date_str: Optional[str] = None) -> Path:
        return self.wal.journal(node_id, date_str)

    def wal_remote_journal(self, node_id: str) -> Path:
        return self.wal.path / f"remote_{node_id}.usv"

    def wal_target_id(self, entity_path: Path) -> str:
        try:
            return str(entity_path.relative_to(self.root))
        except ValueError:
            return f"{entity_path.parent.name}/{entity_path.name}"


# Authoritative Global Instance
paths = DataPaths()
