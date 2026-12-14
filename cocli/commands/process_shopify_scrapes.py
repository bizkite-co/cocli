from pathlib import Path

import typer

from cocli.core.config import get_scraped_data_dir
from cocli.models.shopify_myip import ShopifyMyIpRecord
from cocli.scrapers.shopify_domain_store import ShopifyDomainStore, iter_scrape_rows

app = typer.Typer()


@app.command()
def process_shopify_scrapes(
    output_index: Path | None = typer.Option(
        None, "--output-index", help="Optionally export a flat USV index after importing."
    ),
) -> None:
    """Deduplicate legacy scrape files into append-only Frictionless USV shards."""
    shopify_csv_dir = get_scraped_data_dir() / "shopify_csv"
    if not shopify_csv_dir.exists():
        typer.echo(f"Error: Directory not found: {shopify_csv_dir}", err=True)
        raise typer.Exit(code=1)

    store = ShopifyDomainStore(shopify_csv_dir)
    existing_domains = {row["domain"] for row in store.records()}
    pending: dict[str, dict[str, str]] = {}
    source_files = sorted(
        path for path in shopify_csv_dir.iterdir()
        if path.suffix in {".csv", ".usv"}
        and (output_index is None or path.resolve() != output_index.expanduser().resolve())
        and path.name != "index.csv"
    )
    imported_rows = 0
    for source in source_files:
        try:
            for row in iter_scrape_rows(source):
                domain = row["domain"]
                if domain not in existing_domains:
                    previous = pending.get(domain)
                    if previous is None or row.get("scraped_date", "") > previous.get("scraped_date", ""):
                        pending[domain] = row
                imported_rows += 1
        except (OSError, UnicodeError, ValueError) as exc:
            typer.echo(f"Warning: Could not process {source.name}: {exc}", err=True)

    for row in pending.values():
        store.append_if_absent(row)
    records = store.records()

    if output_index is not None:
        output_index = output_index.expanduser()
        output_index.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = output_index.with_suffix(output_index.suffix + ".tmp")
        with temporary_path.open("w", encoding="utf-8") as handle:
            handle.write(ShopifyMyIpRecord.get_header())
            for row in records:
                handle.write(ShopifyMyIpRecord.model_validate(row).to_usv())
        temporary_path.replace(output_index)

    typer.echo(
        f"Imported {imported_rows} source rows; DuckDB found {len(records)} unique domains "
        f"across the Frictionless shards in {shopify_csv_dir / 'domains'}."
    )
