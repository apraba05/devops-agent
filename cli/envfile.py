"""Read and write DevOps Agent .env files safely."""

from __future__ import annotations

import re
from pathlib import Path

_ENV_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def read_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    data: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_LINE.match(stripped)
        if match:
            key, value = match.group(1), match.group(2).strip()
            if (value.startswith('"') and value.endswith('"')) or (
                value.startswith("'") and value.endswith("'")
            ):
                value = value[1:-1]
            data[key] = value
    return data


def merge_env(path: Path, updates: dict[str, str]) -> None:
    """Update or append keys in .env without removing comments or unrelated keys."""
    lines: list[str] = []
    seen: set[str] = set()

    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()

    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            match = _ENV_LINE.match(stripped)
            if match and match.group(1) in updates:
                key = match.group(1)
                val = updates[key]
                if " " in val or "#" in val:
                    val = f'"{val}"'
                new_lines.append(f"{key}={val}")
                seen.add(key)
                continue
        new_lines.append(line)

    for key, value in updates.items():
        if key not in seen and value is not None and value != "":
            if " " in value or "#" in value:
                value = f'"{value}"'
            new_lines.append(f"{key}={value}")

    path.write_text("\n".join(new_lines).rstrip() + "\n", encoding="utf-8")
