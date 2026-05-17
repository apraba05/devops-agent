#!/usr/bin/env python3
"""Seed default incident runbooks into the database."""

from __future__ import annotations

import asyncio
import os
import sys

from agents.incident.runbooks import RunbookStore


async def main() -> int:
    if not os.environ.get("DATABASE_URL"):
        print("DATABASE_URL is required", file=sys.stderr)
        return 1
    inserted = await RunbookStore().seed_default_runbooks()
    print(f"Seeded {inserted} runbook(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
