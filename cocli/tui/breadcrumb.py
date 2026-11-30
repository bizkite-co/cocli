"""Protocol and formatting helpers for TUI breadcrumb / data-locator copying.

Follows the Protocol-First Mandate: every workspace implements
``BreadcrumbProvider.get_breadcrumb_locator()`` so ``CocliApp`` resolves the
active breadcrumb without ``isinstance`` chains across concrete views.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Optional, Protocol, runtime_checkable

from cocli.core.paths import paths


@runtime_checkable
class BreadcrumbProvider(Protocol):
    """Implemented by TUI workspaces that expose a copyable breadcrumb locator."""

    def get_breadcrumb_locator(self) -> str:
        """Return ``Trail > Leaf [data/relative/path#Lrow]`` for the active focus."""
        ...


def format_data_path(
    path: Path,
    *,
    line_number: Optional[int] = None,
    is_dir_hint: bool = False,
) -> str:
    """Format ``path`` relative to ``paths.root`` as ``data/...`` with optional ``#L<n>``."""
    try:
        rel = path.relative_to(paths.root)
        base = f"data/{rel}"
    except ValueError:
        base = str(path)

    if (is_dir_hint or path.is_dir()) and not base.endswith("/"):
        base += "/"
    if line_number is not None:
        base += f"#L{line_number}"
    return base


def format_locator(
    trail: Sequence[str],
    path: Optional[Path] = None,
    *,
    line_number: Optional[int] = None,
    is_dir_hint: bool = False,
    raw_ref: Optional[str] = None,
) -> str:
    """Combine a logical UI breadcrumb trail with a ``[data/...]`` filesystem locator."""
    clean_trail = [segment.strip() for segment in trail if segment and segment.strip()]
    crumb = " > ".join(clean_trail) if clean_trail else "cocli"
    ref = raw_ref
    if ref is None and path is not None:
        ref = format_data_path(
            path, line_number=line_number, is_dir_hint=is_dir_hint
        )
    if ref:
        return f"{crumb} [{ref}]"
    return crumb
