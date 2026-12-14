from __future__ import annotations

import asyncio
import csv
import json
import logging
import random
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, TypedDict

from bs4 import BeautifulSoup
from playwright.async_api import BrowserContext, Page, Playwright, async_playwright

from cocli.core.config import get_scraped_data_dir
from cocli.core.paths import paths
from cocli.scrapers.shopify_domain_store import ShopifyDomainStore, normalize_shopify_domain
from cocli.utils.playwright_utils import launch_persistent_enrichment_context

logger = logging.getLogger(__name__)

class LimitExceededError(Exception):
    pass


class PaginationInfo(TypedDict):
    total_pages: int | None
    highest_pagination_link: int | None
    total_pages_source: str | None

SHOPIFY_HEADERS = [
    "id",
    "Website",
    "IP_Address",
    "Popularity_Visitors_Per_Day",
    "Country",
    "Uuid",
    "Scrape_Date",
]

async def _random_delay(min_sec: int, max_sec: int) -> None:
    """Introduces a random delay between min_sec and max_sec seconds."""
    delay = random.uniform(min_sec, max_sec)
    await asyncio.sleep(delay)

async def _is_captcha_present(page: Page) -> bool:
    """Checks if a CAPTCHA or human verification challenge is present on the page."""
    content = await page.content()
    submit_visible = await page.locator("input#captcha_submit").is_visible()
    return "Human Verification" in content or submit_visible


async def _is_login_required(page: Page) -> bool:
    """Recognize myip.ms's account gate so it does not look like an empty page."""
    content = (await page.locator("body").inner_text()).casefold()
    return "log in or register" in content and "view more pages" in content


async def _focus_captcha_input(page: Page) -> bool:
    """Bring the browser forward and focus a visible CAPTCHA answer field."""
    selectors = (
        'input[name*="captcha" i]',
        'input[id*="captcha" i]:not(#captcha_submit)',
        'input[aria-label*="captcha" i]',
        'input[placeholder*="captcha" i]',
        'textarea[name*="captcha" i]',
    )
    await page.bring_to_front()
    for selector in selectors:
        fields = page.locator(selector)
        for index in range(await fields.count()):
            field = fields.nth(index)
            if await field.is_visible() and await field.is_enabled():
                await field.focus()
                return True
    return False

def _get_current_segment_from_url(url: str) -> str:
    """Extracts the page segment number from a myip.ms /browse/sites/ URL."""
    match = re.search(r"/sites/(\d+)/", url)
    return match.group(1) if match else "Unknown"


async def _get_pagination_info(page: Page) -> PaginationInfo:
    """Read the site's page count and last-page link when the listing exposes them."""
    soup = BeautifulSoup(await page.content(), "html.parser")
    link_pages: list[int] = []
    last_link_pages: list[int] = []
    for link in soup.select("a[href]"):
        href = str(link.get("href", ""))
        match = re.search(r"/browse/sites/(\d+)(?:/|$)", href)
        if not match:
            continue
        page_number = int(match.group(1))
        link_pages.append(page_number)
        rel = link.get("rel")
        if isinstance(rel, (list, tuple)):
            rel_text = " ".join(str(item) for item in rel).casefold()
        else:
            rel_text = str(rel or "").casefold()
        label = link.get_text(" ", strip=True).casefold()
        if "last" in rel_text or label in {"last", "last page", "»|", ">>"}:
            last_link_pages.append(page_number)

    body_text = soup.get_text(" ", strip=True)
    explicit_totals = [
        int(match.group(1))
        for pattern in (
            r"\bpage\s+\d+\s+of\s+(\d+)\b",
            r"\bpages\s+\d+\s*[-–]\s*\d+\s+of\s+(\d+)\b",
        )
        for match in re.finditer(pattern, body_text, flags=re.IGNORECASE)
    ]
    return {
        "total_pages": max(explicit_totals) if explicit_totals else (max(last_link_pages) if last_link_pages else None),
        "highest_pagination_link": max(link_pages) if link_pages else None,
        "total_pages_source": "page_count_text" if explicit_totals else ("last_page_link" if last_link_pages else None),
    }


def _write_run_metadata(path: Path, metadata: dict[str, object]) -> None:
    path.write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8")

async def _initialize_browser(
    p: Playwright, storage_state: Optional[Path] = None
) -> tuple[BrowserContext, Page]:
    """Launch cocli's configured visible browser using its reusable profile."""
    profile_dir = paths.root / ".playwright" / "myip_ms_profile"
    profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    context = await launch_persistent_enrichment_context(
        p,
        profile_dir,
        headless=False,
        storage_state=storage_state,
        viewport={"width": 1280, "height": 1950},
    )
    page = context.pages[0] if context.pages else await context.new_page()
    return context, page

async def _navigate_and_handle_captcha(
    page: Page, url: str, prompt_message: str, debug: bool
) -> None:
    """
    Navigates to a URL, handles CAPTCHA if present, and introduces delays.
    """
    if debug:
        logger.debug(f"Debug: Navigating to {url}")
    await page.goto(url, wait_until="domcontentloaded")

    if "myip.ms/info/limitexcess" in page.url:
        logger.warning(
            "myip.ms opened its limit page. Check whether it offers sign-in, "
            "then press Enter to retry this requested page once."
        )
        await page.bring_to_front()
        await asyncio.to_thread(
            input,
            "Sign in if myip.ms offers it; otherwise leave the limit page open and press Enter...",
        )
        await page.wait_for_load_state("domcontentloaded")
        await page.goto(url, wait_until="domcontentloaded")
        await _random_delay(4, 10)
        if "myip.ms/info/limitexcess" in page.url:
            raise LimitExceededError(
                "myip.ms still blocks page visits after the sign-in retry."
            )

    await _random_delay(4, 10)

    captcha_present = await _is_captcha_present(page)
    login_required = await _is_login_required(page)
    if captcha_present or login_required:
        if captcha_present:
            logger.warning(f"\n--- IMPORTANT: CAPTCHA detected on {page.url}. {prompt_message} ---")
            if not await _focus_captcha_input(page):
                logger.info("No CAPTCHA answer field was detected for automatic focus.")
            prompt = "Solve the CAPTCHA in the browser, then press Enter here..."
        else:
            logger.warning("myip.ms requires an account to view more pages; sign in or register in the browser.")
            await page.bring_to_front()
            prompt = "Finish signing in or registering in the browser, then press Enter here..."
        await asyncio.to_thread(input, prompt)
        logger.info("Resuming...")
        await page.wait_for_load_state("domcontentloaded")
        await _random_delay(4, 10)
        if "account" in page.url.casefold() or await _is_login_required(page):
            logger.info("Returning to the requested listing after sign-in...")
            await page.goto(url, wait_until="domcontentloaded")
            await _random_delay(4, 10)
    else:
        if debug:
            logger.debug(f"Debug: No CAPTCHA detected on {page.url}")

async def _click_full_list_link(page: Page, debug: bool) -> None:
    """Finds and clicks the 'full list of sites' link."""
    full_list_link_selector = 'span:has(#sites_tbl_top) table:nth-of-type(2) a'
    try:
        full_list_link = page.locator(full_list_link_selector)
        if await full_list_link.is_visible():
            logger.info(f"Clicking link to full list of sites from {page.url}...")
            await full_list_link.click()
            await page.wait_for_load_state("domcontentloaded")
            await _random_delay(8, 20)
            if debug:
                logger.debug(f"Debug: After clicking full list link. Current URL: {page.url}")
        else:
            logger.warning(f"Warning: Full list link not found or not visible on {page.url}.")
    except Exception as e:
        logger.error(f"Error finding or clicking full list link on {page.url}: {e}.")

async def _extract_data_from_page(
    page: Page,
    ip_address: str,
    processed_urls: set[str],
    domain_store: ShopifyDomainStore,
    writer: csv.DictWriter[str],
    debug: bool,
) -> int:
    """
    Extracts business data from the current page's HTML and writes to CSV.
    Returns the number of new records scraped on this page.
    """
    scraped_on_page_count = 0
    current_url = page.url
    actual_segment = _get_current_segment_from_url(current_url)
    logger.info(f"Scraping content from actual URL: {current_url} (Segment: {actual_segment})...")

    soup = BeautifulSoup(await page.content(), "html.parser")
    data_table = soup.select_one('#sites_tbl')

    if not data_table:
        logger.error(f"Error: No data table found with ID '#sites_tbl' on segment {actual_segment}.")
        return 0

    rows = data_table.select("tr")
    if not rows:
        logger.error(f"Error: No rows found within '#sites_tbl' on segment {actual_segment}.")
        return 0

    data_rows = [row for row in rows if row.select_one('td')]
    logger.info(f"Found {len(data_rows)} potential data rows on segment {actual_segment}.")

    current_site_data: dict[str, str] = {}
    for row_index, row in enumerate(data_rows):
        if debug:
            logger.debug(f"Debug: Processing row {row_index}...")
        if "expand-child" not in row.attrs.get("class", []):
            # This is a main site listing row
            cols = row.select("td")
            if len(cols) > 1:
                website_url_element = cols[1].select_one("a")
                current_site_data["Website"] = str(website_url_element.get("href") or "") if website_url_element else ""

                ip_element = cols[2].select_one("a")
                current_site_data["IP_Address"] = ip_element.get_text(strip=True) if ip_element else ""

                country_element = cols[4]
                current_site_data["Country"] = country_element.getText()

                current_site_data["Popularity_Visitors_Per_Day"] = "" # Reset for new main row
            if debug:
                logger.debug(f"Debug: Main row data extracted: {current_site_data}")
        else:
            # This is an expand-child row, extract popularity
            popularity_div = row.select_one("div.stitle:-soup-contains('Website Popularity:') + div.sval")
            if popularity_div:
                popularity_text = popularity_div.get_text()
                match = re.search(r"([\d,]+)\s+visitors per day", popularity_text)
                if match:
                    current_site_data["Popularity_Visitors_Per_Day"] = match.group(1)

            if debug:
                logger.debug(f"Debug: Expand-child row popularity extracted: {current_site_data.get('Popularity_Visitors_Per_Day')}")

            website = current_site_data.get("Website", "")
            domain = normalize_shopify_domain(website)
            if domain and domain not in processed_urls:
                if current_site_data.get("Country") in ["United States", "Canada"]:
                    data = {
                        "id": str(uuid.uuid4()),
                        "Website": website,
                        "IP_Address": current_site_data["IP_Address"],
                        "Popularity_Visitors_Per_Day": current_site_data["Popularity_Visitors_Per_Day"],
                        "Country": current_site_data["Country"],
                        "Uuid": str(uuid.uuid4()),
                        "Scrape_Date": datetime.now().isoformat(),
                    }
                    if domain_store.append_if_absent({
                        **data,
                        "domain": domain,
                        "visits_per_day": data["Popularity_Visitors_Per_Day"],
                        "scraped_date": data["Scrape_Date"],
                    }):
                        writer.writerow(data)
                        processed_urls.add(domain)
                        scraped_on_page_count += 1
                        logger.info(f"Scraped: {domain} (Country: {current_site_data['Country']}, Popularity: {current_site_data['Popularity_Visitors_Per_Day']})")
                    else:
                        processed_urls.add(domain)
                else:
                    if debug:
                        logger.debug(f"Debug: Skipping {current_site_data['Website']} due to country: {current_site_data.get('Country')}")
            else:
                if debug:
                    logger.debug(f"Debug: Skipping duplicate or invalid URL: {current_site_data.get('Website')}")

            current_site_data = {} # Clear for the next pair of rows

    return scraped_on_page_count

def scrape_myip_ms(
    ip_address: str,
    start_page: int = 1,
    end_page: int = 10,
    output_dir: Path = get_scraped_data_dir() / "shopify_csv",
    debug: bool = False,
) -> Optional[Path]:
    """Synchronous CLI entry point for the asynchronous Playwright scraper."""
    return asyncio.run(
        _scrape_myip_ms(
            ip_address=ip_address,
            start_page=start_page,
            end_page=end_page,
            output_dir=output_dir,
            debug=debug,
        )
    )


async def _scrape_myip_ms(
    ip_address: str,
    start_page: int = 1,
    end_page: int = 10,
    output_dir: Path = get_scraped_data_dir() / "shopify_csv",
    debug: bool = False,
) -> Optional[Path]:
    """
    Orchestrates scraping Shopify store information from myip.ms
    Requires user intervention for CAPTCHA.
    """
    if debug:
        logger.debug(f"Debug: scrape_myip_ms called with debug={debug}")

    output_dir.mkdir(parents=True, exist_ok=True)
    domain_store = ShopifyDomainStore(output_dir)
    output_filename = f"shopify-myip-ms-{ip_address.replace('.', '-')}-{datetime.now().strftime('%Y%m%d%H%M%S')}.csv"
    output_filepath = output_dir / output_filename
    metadata_filepath = output_filepath.with_suffix(".meta.json")
    metadata: dict[str, Any] = {
        "ip_address": ip_address,
        "requested_start_page": start_page,
        "requested_end_page": end_page,
        "pages_attempted": [],
        "pages_visited": [],
        "last_page_seen": None,
        "total_pages": None,
        "pagination_link_max_page": None,
        "records_written": 0,
        "status": "running",
        "started_at": datetime.now().isoformat(),
        "output_file": output_filename,
    }
    session_state_path = paths.root / ".playwright" / "myip_ms_storage_state.json"
    session_state_path.parent.mkdir(parents=True, exist_ok=True)
    context: Optional[BrowserContext] = None

    async with async_playwright() as p:
        try:
            context, page = await _initialize_browser(p, session_state_path)
            # The file is now opened in append mode inside the loop.
            output_filepath.parent.mkdir(parents=True, exist_ok=True)

            if start_page == 1:
                await _navigate_and_handle_captcha(
                    page,
                    f"https://myip.ms/info/whois/{ip_address}",
                    "Please solve any CAPTCHA on the browser window.",
                    debug
                )
                await _click_full_list_link(page, debug)
            else:
                await _navigate_and_handle_captcha(
                    page,
                    f"https://myip.ms/browse/sites/{start_page}/ipID/{ip_address}/ipIDii/{ip_address}",
                    f"CAPTCHA detected on page segment {start_page}. Please solve it.",
                    debug
                )

            processed_urls: set[str] = set() # This might need to be persisted across runs if we are appending.
            total_scraped_count = 0

            for page_num in range(start_page, end_page + 1):
                pages_attempted = metadata["pages_attempted"]
                if page_num not in pages_attempted:
                    pages_attempted.append(page_num)
                    metadata["updated_at"] = datetime.now().isoformat()
                    _write_run_metadata(metadata_filepath, metadata)
                if page_num > start_page:
                    await _navigate_and_handle_captcha(
                        page,
                        f"https://myip.ms/browse/sites/{page_num}/ipID/{ip_address}/ipIDii/{ip_address}",
                        f"CAPTCHA detected on page segment {page_num}. Please solve it.",
                        debug
                    )

                with open(output_filepath, "a", newline="", encoding="utf-8") as csvfile:
                    writer = csv.DictWriter(csvfile, fieldnames=SHOPIFY_HEADERS)
                    if csvfile.tell() == 0:
                        writer.writeheader()

                    actual_page = _get_current_segment_from_url(page.url)
                    pagination = await _get_pagination_info(page)
                    pages_visited = metadata["pages_visited"]
                    if actual_page != "Unknown" and int(actual_page) not in pages_visited:
                        pages_visited.append(int(actual_page))
                    metadata["last_page_seen"] = int(actual_page) if actual_page != "Unknown" else actual_page
                    if pagination["total_pages"] is not None:
                        metadata["total_pages"] = pagination["total_pages"]
                        metadata["total_pages_source"] = pagination["total_pages_source"]
                    if pagination["highest_pagination_link"] is not None:
                        current_link_max = metadata["pagination_link_max_page"]
                        metadata["pagination_link_max_page"] = max(
                            current_link_max or 0, pagination["highest_pagination_link"]
                        )

                    scraped_on_page = await _extract_data_from_page(
                        page, ip_address, processed_urls, domain_store, writer, debug
                    )
                    total_scraped_count += scraped_on_page
                    metadata["records_written"] = total_scraped_count
                    metadata["updated_at"] = datetime.now().isoformat()
                    _write_run_metadata(metadata_filepath, metadata)
                
                logger.info(f"Scraped {scraped_on_page} new records from page segment {_get_current_segment_from_url(page.url)}. Total scraped: {total_scraped_count}")

                if page_num < end_page:
                    logger.info("Proceeding to next page after random delay...")
                    await _random_delay(4, 10)
                else:
                    logger.info(f"Reached end_page ({end_page}). Stopping pagination.")

            metadata["status"] = "complete"
            metadata["completed_at"] = datetime.now().isoformat()
            _write_run_metadata(metadata_filepath, metadata)
            logger.info(f"Scraping complete. Total {total_scraped_count} Shopify stores scraped. Results saved to {output_filepath}")
            return output_filepath

        except LimitExceededError as e:
            metadata["status"] = "limit_exceeded"
            metadata["error"] = str(e)
            metadata["completed_at"] = datetime.now().isoformat()
            _write_run_metadata(metadata_filepath, metadata)
            logger.warning(f"[bold yellow]Scraping paused:[/bold yellow] {e}")
            return output_filepath # Return the path to the partially saved file
        except Exception as e:
            metadata["status"] = "error"
            metadata["error"] = str(e)
            metadata["completed_at"] = datetime.now().isoformat()
            _write_run_metadata(metadata_filepath, metadata)
            logger.error(f"An error occurred during myip.ms scraping: {e}")
            return None
        finally:
            if context is not None:
                try:
                    await context.storage_state(path=str(session_state_path))
                    session_state_path.chmod(0o600)
                    logger.info("Saved the myip.ms browser session for the next run.")
                except Exception as e:
                    logger.warning(f"Could not save the myip.ms browser session: {e}")
                await context.close()
