"""Append-only hash-sharded USV storage for the Shopify domain dataset."""

from __future__ import annotations

import csv
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from cocli.models.domain import to_lowercase_domain
from cocli.models.shopify_myip import ShopifyMyIpRecord

def normalize_shopify_domain(value: str) -> str:
    """Extract a stable hostname from a myip.ms website path or URL."""
    value = unquote(value.strip())
    if not value:
        return ""
    if value.startswith("/"):
        host = value.rstrip("/").rsplit("/", 1)[-1]
    else:
        parsed = urlsplit(value if "://" in value else f"//{value}")
        host = parsed.hostname or value.split("/", 1)[0]
    host = to_lowercase_domain(host.strip().rstrip("."))
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def iter_scrape_rows(path: Path) -> Iterator[dict[str, str]]:
    """Read legacy comma or unit-separator scrape/index files as dictionaries."""
    delimiter = "\x1f" if path.suffix == ".usv" else ","
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle, delimiter=delimiter):
            website = row.get("Website") or row.get("domain") or ""
            domain = normalize_shopify_domain(website)
            if not domain:
                continue
            yield {
                "domain": domain,
                "visits_per_day": row.get("Popularity_Visitors_Per_Day") or row.get("visits_per_day") or "",
                "scraped_date": row.get("Scrape_Date") or row.get("scraped_date") or "",
            }


class ShopifyDomainStore:
    """Append unique rows to hash-sharded USV WAL files."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.shard_dir = data_dir / "domains"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.shard_dir.mkdir(parents=True, exist_ok=True)
        # Shards are canonical. Import the former flat index once when present.
        self._known_domains = {row["domain"] for row in self.records()}
        legacy_index = data_dir / "index.usv"
        if legacy_index.exists():
            for row in iter_scrape_rows(legacy_index):
                if row["domain"] not in self._known_domains:
                    self._append_shard_row(row)
        self._write_datapackage_descriptor()

    def shard_path_for(self, domain: str) -> Path:
        normalized = normalize_shopify_domain(domain)
        shard = ShopifyMyIpRecord(domain=normalized).shard_id()
        return self.shard_dir / f"{shard}.usv"

    def contains(self, domain: str) -> bool:
        normalized = normalize_shopify_domain(domain)
        return normalized in self._known_domains

    @staticmethod
    def _append_row(path: Path, row: dict[str, Any]) -> None:
        record = ShopifyMyIpRecord(**row)
        needs_header = not path.exists() or path.stat().st_size == 0
        with path.open("a", newline="", encoding="utf-8") as handle:
            if needs_header:
                handle.write(ShopifyMyIpRecord.get_header())
            handle.write(record.to_usv())

    def _append_shard_row(self, row: dict[str, Any]) -> None:
        self._append_row(self.shard_path_for(row["domain"]), row)
        self._known_domains.add(row["domain"])

    def append_if_absent(self, record: dict[str, Any]) -> bool:
        """Append one row to its shard, returning False when already present."""
        domain = normalize_shopify_domain(str(record.get("domain") or record.get("Website") or ""))
        if not domain or self.contains(domain):
            return False
        row = {
            "domain": domain,
            "visits_per_day": record.get("visits_per_day") or record.get("Popularity_Visitors_Per_Day") or "",
            "scraped_date": record.get("scraped_date") or record.get("Scrape_Date") or "",
        }
        shard_was_new = not self.shard_path_for(domain).exists()
        self._append_shard_row(row)
        if shard_was_new:
            self._write_datapackage_descriptor()
        return True

    def records(self) -> list[dict[str, str]]:
        shard_paths = sorted(self.shard_dir.glob("[0-9a-f][0-9a-f].usv"))
        if not shard_paths:
            return []
        import duckdb

        connection = duckdb.connect(database=":memory:")
        try:
            relation = connection.read_csv(
                str(self.shard_dir / "*.usv"),
                delimiter="\x1f",
                header=True,
                columns=ShopifyMyIpRecord.duckdb_read_csv_columns(),
                union_by_name=True,
                null_padding=True,
                strict_mode=False,
            )
            connection.register("shopify_shards", relation)
            rows = connection.execute(
                """SELECT regexp_replace(lower(trim(domain)), '^www\\.', '') AS domain,
                          arg_max(visits_per_day, scraped_date),
                          max(scraped_date)
                   FROM shopify_shards
                   WHERE domain IS NOT NULL AND domain <> ''
                   GROUP BY 1"""
            ).fetchall()
            return [dict(zip(ShopifyMyIpRecord.usv_field_names(), row)) for row in rows]
        finally:
            connection.close()

    def _write_datapackage_descriptor(self) -> None:
        ShopifyMyIpRecord.save_datapackage(
            self.data_dir,
            resource_name="shopify-myip-ms",
            resource_path="domains/*.usv",
        )
