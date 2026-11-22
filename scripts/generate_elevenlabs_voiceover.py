"""Generate MP3 narration from the voiceover column in a video script."""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path

import requests
from op_hello import resolve


DEFAULT_KEY_REF = "op://Private/ElevenLabs/api-key"
TTS_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream"


def voiceover_from_markdown(path: Path) -> str:
    """Collect speech-ready narration; refuse digit strings that TTS may misread.

    Narration cells are authored as spoken English. This deliberately avoids
    guessing whether a number means a year, age, currency amount, date, or
    percentage. Spell each quantity in the way it should sound.
    """
    lines: list[str] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.startswith("| 0:"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        narration = cells[-1].strip()
        if len(narration) >= 2 and narration[0] in "\"'“”" and narration[-1] in "\"'“”":
            narration = narration[1:-1]
        if narration:
            if re.search(r"\d", narration):
                raise ValueError(
                    f"Numeric digit in spoken narration at {path}:{line_number} "
                    f"({cells[0]}). Spell it as spoken words; for example, use "
                    "'twenty twelve' for 2012, 'nineteen forty-two' for 1942, "
                    "and 'eighty-two thousand five hundred forty dollars' for $82,540."
                )
            lines.append(narration)
    if not lines:
        raise ValueError(f"No timed voiceover rows found in {path}")
    return "\n\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("script", type=Path, help="Markdown script with timed voiceover rows")
    parser.add_argument("output", type=Path, help="Destination MP3 path")
    parser.add_argument("--voice-id", required=True, help="Voice ID from your ElevenLabs voice library")
    parser.add_argument("--model-id", default="eleven_multilingual_v2")
    parser.add_argument(
        "--speed",
        type=float,
        default=1.0,
        help="Speech speed from 0.7 (slower) to 1.2 (faster); default: 1.0",
    )
    parser.add_argument("--api-key-ref", default=os.getenv("ELEVENLABS_API_KEY_REF", DEFAULT_KEY_REF))
    parser.add_argument("--account", help="Optional 1Password account alias")
    args = parser.parse_args()
    if not 0.7 <= args.speed <= 1.2:
        parser.error("--speed must be between 0.7 and 1.2")

    api_key = os.getenv("ELEVENLABS_API_KEY") or resolve(args.api_key_ref, account=args.account)
    text = voiceover_from_markdown(args.script)
    response = requests.post(
        TTS_URL.format(voice_id=args.voice_id),
        params={"output_format": "mp3_44100_128"},
        headers={"xi-api-key": api_key, "Accept": "audio/mpeg"},
        json={
            "text": text,
            "model_id": args.model_id,
            "voice_settings": {"speed": args.speed},
        },
        timeout=120,
    )
    response.raise_for_status()
    if not response.content:
        raise RuntimeError("ElevenLabs returned an empty audio file")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(response.content)
    print(f"Saved {len(response.content)} bytes to {args.output}")


if __name__ == "__main__":
    main()
