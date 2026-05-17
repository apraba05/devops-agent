"""Tests for Terraform tools (mocked subprocess)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

import tools.terraform as terraform


PLAN_JSON = "\n".join(
    [
        json.dumps(
            {
                "type": "change",
                "change": {
                    "action": "create",
                    "resource": {
                        "addr": "aws_s3_bucket.example",
                        "resource_type": "aws_s3_bucket",
                        "resource_name": "example",
                    },
                },
            }
        ),
        json.dumps(
            {
                "type": "change",
                "change": {
                    "action": "delete",
                    "resource": {
                        "addr": "aws_instance.old",
                        "resource_type": "aws_instance",
                        "resource_name": "old",
                    },
                },
            }
        ),
    ]
)

STATE_JSON = json.dumps(
    {
        "values": {
            "root_module": {
                "resources": [
                    {
                        "address": "aws_s3_bucket.example",
                        "mode": "managed",
                        "type": "aws_s3_bucket",
                        "name": "example",
                        "values": {"bucket": "my-bucket"},
                    }
                ]
            }
        }
    }
)

VALIDATE_JSON = json.dumps({"valid": True, "diagnostics": []})


@pytest.mark.asyncio
async def test_plan_parses_json_stream() -> None:
    with patch(
        "tools.terraform._run_terraform",
        new_callable=AsyncMock,
        return_value=(0, PLAN_JSON, "", 1.2),
    ):
        result = await terraform.plan("/tmp/tf")

    assert result.success
    assert len(result.add) == 1
    assert result.add[0].address == "aws_s3_bucket.example"
    assert len(result.destroy) == 1
    assert result.duration_seconds == 1.2


@pytest.mark.asyncio
async def test_validate_parses_output() -> None:
    with patch(
        "tools.terraform._run_terraform",
        new_callable=AsyncMock,
        return_value=(0, VALIDATE_JSON, "", 0.5),
    ):
        result = await terraform.validate("/tmp/tf")

    assert result.valid
    assert result.success


@pytest.mark.asyncio
async def test_show_parses_state() -> None:
    with patch(
        "tools.terraform._run_terraform",
        new_callable=AsyncMock,
        return_value=(0, STATE_JSON, "", 0.3),
    ):
        result = await terraform.show("/tmp/tf")

    assert result.success
    assert len(result.resources) == 1
    assert result.resources[0].values["bucket"] == "my-bucket"


def test_parse_refresh_only_drift_attributes() -> None:
    plan = json.dumps(
        {
            "resource_changes": [
                {
                    "address": "aws_security_group.web",
                    "type": "aws_security_group",
                    "name": "web",
                    "change": {
                        "actions": ["update"],
                        "before": {"description": "old"},
                        "after": {"description": "new"},
                    },
                }
            ]
        }
    )
    drifted = terraform.parse_refresh_only_drift(plan)
    assert len(drifted) == 1
    assert drifted[0]["attributes"][0]["attribute"] == "description"
    assert drifted[0]["attributes"][0]["expected"] == "old"
    assert drifted[0]["attributes"][0]["actual"] == "new"


@pytest.mark.asyncio
async def test_detect_drift_refresh_only_exit_code_2() -> None:
    with patch(
        "tools.terraform.asyncio.create_subprocess_exec",
        new_callable=AsyncMock,
    ) as mock_exec:
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(PLAN_JSON.encode(), b""))
        mock_proc.returncode = 2
        mock_exec.return_value = mock_proc

        result = await terraform.detect_drift_refresh_only("/tmp/tf")

    assert result.has_drift
    assert len(result.drifted_resources) >= 1


@pytest.mark.asyncio
async def test_detect_drift_exit_code_2() -> None:
    with patch(
        "tools.terraform.asyncio.create_subprocess_exec",
        new_callable=AsyncMock,
    ) as mock_exec:
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(PLAN_JSON.encode(), b""))
        mock_proc.returncode = 2
        mock_exec.return_value = mock_proc

        result = await terraform.detect_drift("/tmp/tf")

    assert result.has_drift
    assert len(result.drifted_resources) >= 1


@pytest.mark.asyncio
async def test_write_hcl(tmp_path: object) -> None:
    path = await terraform.write_hcl(str(tmp_path), "main.tf", 'resource "null_resource" "x" {}')
    assert path.exists()
    assert "null_resource" in path.read_text()


@pytest.mark.asyncio
async def test_clean_working_dir(tmp_path: object) -> None:
    tf_dir = tmp_path / ".terraform"
    tf_dir.mkdir()
    (tf_dir / "providers").mkdir()
    await terraform.clean_working_dir(str(tmp_path))
    assert not tf_dir.exists()
