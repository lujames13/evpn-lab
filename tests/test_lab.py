"""End to end against the running lab: add a tenant, prove it works and is isolated,
remove it, prove the fabric is back to where it was. Run with: uv run pytest -m lab"""

from __future__ import annotations

import shutil

import pytest

from fabricctl.cli import main

from .conftest import ROOT

pytestmark = pytest.mark.lab

BASE = ["--tenants", str(ROOT / "intent/tenants")]
WITH_INITECH = BASE + ["--tenants", str(ROOT / "examples/tenant-initech.yaml")]


@pytest.fixture
def lock(tmp_path):
    p = tmp_path / "fabric.lock.yaml"
    shutil.copy(ROOT / "intent/fabric.lock.yaml", p)
    return ["--lock", str(p)]


def test_add_verify_remove_tenant(lock, capsys):
    assert main(WITH_INITECH + lock + ["apply", "-y"]) == 0
    assert main(WITH_INITECH + lock + ["verify", "--vpc", "initech", "--wait", "120"]) == 0
    assert main(WITH_INITECH + lock + ["plan"]) == 0
    assert "no changes" in capsys.readouterr().out

    assert main(BASE + lock + ["apply", "-y"]) == 0
    assert main(BASE + lock + ["plan"]) == 0
    assert "no changes" in capsys.readouterr().out
    assert main(BASE + lock + ["verify", "--wait", "120"]) == 0
