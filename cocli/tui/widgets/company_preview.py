from __future__ import annotations

from typing import Any, Optional

from rich.markup import escape
from textual.app import ComposeResult
from textual.containers import Container, Horizontal, VerticalScroll
from textual.widgets import Label, Static

from cocli.models.companies.company import Company
from cocli.utils.open_url import open_url

from ..base import CocliPanel
from .email import Email
from .phone import Phone


class CompanyPreview(CocliPanel):
    """A widget to display a preview of a company."""

    DEFAULT_CSS = """
    CompanyPreview .testimonial-target-banner {
        background: #3b0764;
        color: #fdf4ff;
        padding: 0 1;
        margin-bottom: 1;
        text-align: center;
        border: solid #d946ef;
    }
    CompanyPreview .testimonial-target-stats {
        background: #1e1e2e;
        color: #f1f5f9;
        padding: 0 1;
        margin-bottom: 1;
        border-left: thick #a855f7;
    }
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Capture initial widgets to mount in preview_content later
        self._initial_widgets = args
        super().__init__(panel_title="PREVIEW", **kwargs)
        self.can_focus = False
        self.company: Optional[Company] = None

    def compose(self) -> ComposeResult:
        yield Label("PREVIEW", id="preview_header", classes="pane-header")
        yield VerticalScroll(id="preview_content")

    def on_mount(self) -> None:
        if self._initial_widgets:
            content = self.query_one("#preview_content", VerticalScroll)
            content.mount(*self._initial_widgets)

    def action_open_website(self) -> None:
        if self.company is None:
            self.app.notify("No company selected", severity="warning")
            return
        domain = self.company.domain
        if domain:
            url = f"http://{domain}"
            if open_url(url):
                self.app.notify(f"Opening {url}")
            else:
                self.app.notify(f"Could not open browser for {url}", severity="error")
        else:
            self.app.notify("No domain found", severity="warning")

    async def update_preview(self, company: Company) -> None:
        """Update the preview with the given company."""
        self.company = company
        content = self.query_one("#preview_content", VerticalScroll)
        await content.remove_children()

        # Location info
        location = f"{company.city or 'N/A'}, {company.state or 'N/A'}"

        # Rating info
        rating = company.average_rating
        reviews = company.reviews_count

        # Robust check for missing data (handle None, empty string, etc.)
        has_rating = rating is not None and str(rating).strip() != ""
        has_reviews = reviews is not None and str(reviews).strip() != ""

        if has_rating:
            rating_str = f"{rating}"
            if has_reviews:
                rating_str += f" ({reviews} reviews)"
        elif has_reviews:
            rating_str = f"({reviews} reviews)"
        else:
            rating_str = "N/A"

        # Lifecycle dates
        scraped_at = (
            company.list_found_at.strftime("%Y-%m-%d")
            if company.list_found_at
            else "N/A"
        )
        details_at = (
            company.details_found_at.strftime("%Y-%m-%d")
            if company.details_found_at
            else "N/A"
        )

        # Enriched status logic
        if company.last_enriched:
            enriched_str = (
                f"[bold green]{company.last_enriched.strftime('%Y-%m-%d')}[/]"
            )
        elif company.enqueued_at:
            enriched_str = (
                f"[bold yellow]{company.enqueued_at.strftime('%Y-%m-%d')} (pending)[/]"
            )
        elif hasattr(company, "_enqueued_at") and company._enqueued_at:
            # Fallback for transient SearchResult data
            val = company._enqueued_at
            enriched_str = f"[bold yellow]{val} (pending)[/]"
        else:
            enriched_str = "No"

        # Testimonial Target banner and stats
        is_testimonial = "testimonial-target" in company.tags or any(
            "testimonial" in t.lower() for t in company.tags
        )
        testimonial_widgets = []
        if is_testimonial:
            testimonial_widgets.append(
                Static(
                    "⭐ [bold white]TESTIMONIAL TARGET[/]  [bold magenta]• On The Roadmap[/]",
                    classes="testimonial-target-banner",
                )
            )
            from cocli.application.roadmap_usage import rank_from_tags, usage_markup

            stats_str = usage_markup(
                getattr(company, "rta_metrics", None),
                rank_from_tags(company.tags),
            )
            if stats_str:
                testimonial_widgets.append(
                    Static(
                        f"📊 [bold magenta]Roadmap:[/] {stats_str}",
                        classes="testimonial-target-stats",
                    )
                )

        is_hq = "hq" in company.tags or "headquarters" in company.tags
        name_display = f"[b]{escape(str(company.name) if company.name else '')}[/b]"
        if is_hq:
            name_display += " [bold cyan](HQ)[/bold cyan]"

        preview_widgets = testimonial_widgets + [
            Static(f"Name: {name_display}"),
            Static(
                f"[b]Domain:[/b] [cyan]{escape(str(company.domain))}[/cyan]"
                if company.domain
                else "[b]Domain:[/b] N/A"
            ),
            Static(f"[b]Categories:[/b] {escape(', '.join(company.categories))}"),
            Static(f"[b]Type:[/b] {escape(company.type)}"),
            Static(f"[b]Location:[/b] {escape(location)}"),
            Static(f"[b]Address:[/b] {escape(str(company.street_address) if company.street_address else 'N/A')}"),
            Static(f"[b]Rating:[/b] {escape(rating_str)}"),
            Horizontal(
                Label("[b]Phone:[/b] "),
                Phone(company.phone_number),
                classes="preview-line",
            ),
            Horizontal(
                Label("[b]Email:[/b] "), Email(company.email), classes="preview-line"
            ),
            Static(f"[b]Scraped:[/b] {scraped_at}"),
            Static(f"[b]Details:[/b] {details_at}"),
            Static(f"[b]Enriched:[/b] {enriched_str}"),
            Static(
                f"[b]Campaigns:[/b] {escape(', '.join(company.campaigns) or '—')}"
            ),
            Static(f"[b]Tags:[/b] {escape(', '.join(company.tags))}"),
        ]

        screenshot_path = company.get_local_path() / "enrichments" / "screenshot.png"
        if screenshot_path.exists():
            # Backend selection (default: terminal detection - Sixel graphics
            # where supported, text otherwise) lives in
            # cocli.utils.textual_utils.get_image_widget_class, including the
            # self-healing full repaint that keeps Sixel-desynced terminals
            # (Windows Terminal) from doubling pane headers.
            from cocli.utils.textual_utils import get_image_widget_class

            image_cls = get_image_widget_class()
            if image_cls is not None:
                preview_widgets.append(
                    Container(
                        image_cls(
                            str(screenshot_path), id="preview-screenshot-image"
                        ),
                        id="preview-screenshot-panel",
                    )
                )

        await content.mount(*preview_widgets)
