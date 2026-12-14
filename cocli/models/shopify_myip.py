"""Typed USV record for a domain discovered in myip.ms Shopify listings."""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar

from ..station_defs.path_helpers import domain_shard_id
from .base import BaseUsvModel
from .domain import Domain


class ShopifyMyIpRecord(BaseUsvModel):
    """Frictionless schema and USV serialization for one discovered domain."""

    HEADER: ClassVar[bool] = True

    domain: Domain
    visits_per_day: str = ""
    scraped_date: datetime | None = None

    def shard_id(self) -> str:
        """Return cocli's declared domain hash shard for this record."""
        # Use the station-defined combinator, shared with the domain index.
        return domain_shard_id(str(self.domain))

    @classmethod
    def get_datapackage(
        cls, resource_name: str, resource_path: str | None = None
    ) -> dict[str, Any]:
        """Declare the domain as the Frictionless primary key."""
        package = super().get_datapackage(resource_name, resource_path)
        package["resources"][0]["schema"]["primaryKey"] = "domain"
        return package
