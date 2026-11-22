from __future__ import annotations

import json
import logging
import os
import subprocess
from typing import Any, Optional, cast

from op_hello import is_available as _op_hello_available
from op_hello import read as _op_hello_read

logger = logging.getLogger(__name__)
_DEFAULT_OP_ACCOUNT = "my.1password.com"


def onepassword_cli_available() -> bool:
    """True when op-hello can resolve a secret in this environment."""
    return _op_hello_available()


def _op_disabled() -> bool:
    return os.environ.get("COCLI_DISABLE_OP", "").strip().lower() in {"1", "true", "yes"}


def clear_op_secret_cache() -> None:
    """Clear the shared op-hello process cache after rotating a secret."""
    from op_hello import clear_cache

    clear_cache()


def _read_op_hello(*refs: str) -> list[str]:
    account = (
        os.environ.get("OP_HELLO_ACCOUNT")
        or os.environ.get("OP_ACCOUNT")
        or _DEFAULT_OP_ACCOUNT
    )
    return _op_hello_read(*refs, account=account)


def read_op_secrets(*op_paths: str) -> Optional[list[str]]:
    """Read a batch through the shared op-hello Windows Hello resolver."""
    refs = [path for path in op_paths if path]
    if not refs or _op_disabled():
        return None
    try:
        return _read_op_hello(*refs)
    except Exception as exc:
        logger.debug("op-hello secret resolution failed: %s", exc)
        return None


def get_op_secret(op_path: str) -> Optional[str]:
    """Resolve one ``op://`` reference through the shared op-hello library."""
    if not op_path or not op_path.startswith("op://") or _op_disabled():
        return None
    values = read_op_secrets(op_path)
    return values[0] if values else None


def get_op_item(item_id: str, vault: Optional[str] = None) -> Optional[dict[str, Any]]:
    """
    Retrieves a full item from 1Password as a dictionary.
    Currently only supports CLI fallback for complex item retrieval.
    """
    # 1. SDK Implementation (To be added when needed/supported by SDK for full items)

    # 2. Fallback to 'op' CLI
    try:
        cmd = ["op", "item", "get", item_id, "--format", "json"]
        if vault:
            cmd.extend(["--vault", vault])

        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return cast(dict[str, Any], json.loads(result.stdout))
    except subprocess.CalledProcessError as e:
        logger.error(f"Failed to get 1Password item '{item_id}' via CLI: {e.stderr}")
        return None
    except FileNotFoundError:
        logger.error("The 'op' CLI was not found in the system path.")
        return None
    except Exception as e:
        logger.error(f"Unexpected error retrieving 1Password item via CLI: {e}")
        return None


def set_op_secret(op_path: str, value: str) -> bool:
    """
    Stores a secret in 1Password using assignment syntax.
    This updates ONLY the specific field, preserving all other fields in the item.

    Uses the full path from config: op://Vault/Item/Section/Field
    """
    from rich.console import Console

    console = Console()

    console.print(f"[dim]set_op_secret: starting with path={op_path[:50]}...[/dim]")

    if not op_path or not op_path.startswith("op://"):
        logger.error(f"Invalid 1Password path: {op_path}")
        return False

    try:
        parts = op_path.replace("op://", "").split("/")

        if len(parts) == 4:
            vault, item, section, field = parts[0], parts[1], parts[2], parts[3]
            field_ref = f"{section}.{field}"
        elif len(parts) == 3:
            vault, item, field = parts[0], parts[1], parts[2]
            field_ref = field
        else:
            logger.error(f"Invalid path format: {op_path}. Expected 3 or 4 parts")
            return False

        console.print(
            f"[dim]set_op_secret: parsed vault={vault}, item={item}, field_ref={field_ref}[/dim]"
        )

        # Use the EXACT same pattern as get_op_secret - inline export + --account
        bash_cmd = f'export OP_ACCOUNT=my.1password.com; "/mnt/c/Program Files/1Password CLI/op.exe" item edit "{item}" --vault "{vault}" "{field_ref}={value}" --account "my.1password.com"'

        console.print(
            "[dim]set_op_secret: executing bash command (30s timeout)…[/dim]"
        )

        try:
            result = subprocess.run(
                ["bash", "-c", bash_cmd],
                capture_output=True,
                text=True,
                env=os.environ.copy(),
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            console.print(
                "[yellow]set_op_secret: timed out after 30s waiting for "
                "1Password CLI (often no Windows Hello prompt from WSL).[/yellow]"
            )
            logger.warning("1Password set_op_secret timed out for %s", op_path)
            return False

        console.print(
            f"[dim]set_op_secret: result.returncode={result.returncode}[/dim]"
        )

        if result.returncode != 0:
            err = (result.stderr or result.stdout or "")[:300]
            console.print(f"[red]set_op_secret: stderr={err}[/red]")
            logger.error(f"Failed to set 1Password secret: {err}")
            return False

        console.print("[dim]set_op_secret: success![/dim]")
        return True
    except subprocess.CalledProcessError as e:
        console.print(f"[red]set_op_secret: CalledProcessError={e}[/red]")
        logger.error(f"Failed to set 1Password secret at '{op_path}': {e.stderr}")
        return False
    except FileNotFoundError:
        console.print("[red]set_op_secret: FileNotFoundError[/red]")
        logger.error("The 'op' CLI was not found in the system path.")
        return False
    except Exception as e:
        console.print(f"[red]set_op_secret: Exception={e}[/red]")
        logger.error(f"Unexpected error setting 1Password secret: {e}")
        return False
