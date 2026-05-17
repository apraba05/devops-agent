"""Additional Terraform tool coverage (apply/init/destroy)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

import tools.terraform as terraform


@pytest.mark.asyncio
async def test_init_success() -> None:
    with patch(
        "tools.terraform._run_terraform",
        new_callable=AsyncMock,
        return_value=(0, "Terraform initialized", "", 1.0),
    ):
        result = await terraform.init("/tmp/tf")
    assert result.success


@pytest.mark.asyncio
async def test_apply_uses_subprocess(tmp_path) -> None:
    wd = str(tmp_path)
    proc = AsyncMock()
    proc.returncode = 0
    proc.stdout = AsyncMock()
    proc.stderr = AsyncMock()
    proc.stdout.read = AsyncMock(return_value=b"")
    proc.stderr.read = AsyncMock(return_value=b"")
    proc.wait = AsyncMock(return_value=0)

    with patch(
        "tools.terraform.asyncio.create_subprocess_exec",
        new_callable=AsyncMock,
        return_value=proc,
    ):
        result = await terraform.apply(wd, auto_approve=True)

    assert result.success is True
    proc.wait.assert_awaited()
