from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)


class CallNote(BaseModel):
    """
    Structured Pydantic model for call notes saved to Markdown with YAML frontmatter.
    Conforms to CallNoteProtocol.
    """

    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    title: str
    type: Literal["call"] = "call"
    disposition: str
    phone: str = ""
    content: str = ""
    call_sid: Optional[str] = None
    recording_sid: Optional[str] = None
    duration_seconds: Optional[int] = None
    # Path to the downloaded recording audio, relative to the company dir
    # (e.g. "recordings/RE....wav"), so it survives a campaign data move.
    recording_path: Optional[str] = None
    transcript_path: Optional[str] = None
    connected: Optional[bool] = None
    contact_name: Optional[str] = None
    person_slug: Optional[str] = None

    model_config = ConfigDict(
        populate_by_name=True,
        arbitrary_types_allowed=True,
    )

    def to_file(self, notes_dir: Path) -> Path:
        """Write the call note as a markdown file with YAML frontmatter."""
        notes_dir.mkdir(parents=True, exist_ok=True)

        timestamp_str = self.timestamp.strftime("%Y-%m-%dT%H-%M-%SZ")
        slugified_title = self.title.lower().replace(" ", "-").replace("/", "-")
        slugified_title = "".join(
            c for c in slugified_title if c.isalnum() or c in ("-", "_")
        ).strip("-")
        filename = f"{timestamp_str}-call-{slugified_title[:40]}.md"
        note_path = notes_dir / filename

        frontmatter_data: dict[str, Any] = {
            "timestamp": self.timestamp.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "title": self.title,
            "type": self.type,
            "disposition": self.disposition,
            "phone": self.phone,
        }
        if self.call_sid:
            frontmatter_data["call_sid"] = self.call_sid
        if self.recording_sid:
            frontmatter_data["recording_sid"] = self.recording_sid
        if self.duration_seconds is not None:
            frontmatter_data["duration_seconds"] = self.duration_seconds
        if self.recording_path:
            frontmatter_data["recording_path"] = self.recording_path
        if self.transcript_path:
            frontmatter_data["transcript_path"] = self.transcript_path
        if self.connected is not None:
            frontmatter_data["connected"] = self.connected
        if self.contact_name:
            frontmatter_data["contact_name"] = self.contact_name
        if self.person_slug:
            frontmatter_data["person_slug"] = self.person_slug

        frontmatter = yaml.dump(
            frontmatter_data, sort_keys=False, default_flow_style=False, allow_unicode=True
        )
        file_content = f"---\n{frontmatter}---\n{self.content.strip()}\n"
        note_path.write_text(file_content, encoding="utf-8")
        return note_path

    @classmethod
    def from_file(cls, note_path: Path) -> Optional[CallNote]:
        """Loads a CallNote from a markdown file with YAML frontmatter."""
        if not note_path.exists():
            return None
        try:
            content = note_path.read_text(encoding="utf-8")
            frontmatter_data: dict[str, Any] = {}
            markdown_content = ""
            if content.startswith("---") and "---" in content[3:]:
                parts = content.split("---", 2)
                frontmatter_str = parts[1]
                markdown_content = parts[2] if len(parts) > 2 else ""
                try:
                    frontmatter_data = yaml.safe_load(frontmatter_str) or {}
                except yaml.YAMLError as e:
                    logger.warning(f"Error parsing YAML frontmatter in {note_path}: {e}")
                    return None
            else:
                markdown_content = content

            title = frontmatter_data.get("title") or note_path.stem.replace("-", " ").title()
            timestamp_str = frontmatter_data.get("timestamp")
            if not timestamp_str:
                try:
                    timestamp_part = "-".join(note_path.stem.split("-")[:6])
                    timestamp = datetime.strptime(timestamp_part, "%Y-%m-%dT%H-%M-%SZ")
                except ValueError:
                    timestamp = datetime.fromtimestamp(note_path.stat().st_mtime, tz=UTC)
            else:
                try:
                    timestamp = datetime.fromisoformat(str(timestamp_str).replace("Z", "+00:00"))
                except ValueError:
                    timestamp = datetime.fromtimestamp(note_path.stat().st_mtime, tz=UTC)

            duration_raw = frontmatter_data.get("duration_seconds")
            connected_raw = frontmatter_data.get("connected")
            contact_name_raw = frontmatter_data.get("contact_name")
            person_slug_raw = frontmatter_data.get("person_slug")
            return cls(
                timestamp=timestamp,
                title=title,
                type="call",
                disposition=str(frontmatter_data.get("disposition") or ""),
                phone=str(frontmatter_data.get("phone") or ""),
                content=markdown_content.strip(),
                call_sid=frontmatter_data.get("call_sid") or None,
                recording_sid=frontmatter_data.get("recording_sid") or None,
                duration_seconds=int(duration_raw) if duration_raw is not None else None,
                recording_path=frontmatter_data.get("recording_path") or None,
                transcript_path=frontmatter_data.get("transcript_path") or None,
                connected=bool(connected_raw) if connected_raw is not None else None,
                contact_name=str(contact_name_raw) if contact_name_raw else None,
                person_slug=str(person_slug_raw) if person_slug_raw else None,
            )
        except Exception as e:
            logger.error(f"Error loading CallNote from {note_path}: {e}")
            return None

