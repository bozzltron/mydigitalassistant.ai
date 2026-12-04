"""The credits page must not drift from the manifests.

The page is generated (`scripts/generate_credits.py`) from `frontend/package.json`,
`pyproject.toml`, the compose files and a small service registry. If a dependency
is added and the committed JSON is not regenerated, the page silently credits the
old set — this test is the drift guard.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CREDITS = ROOT / "frontend" / "src" / "generated" / "credits.json"


def test_committed_credits_are_current():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "generate_credits.py"), "--check"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        "the credits page is stale; run scripts/generate_credits.py\n"
        f"{result.stdout}{result.stderr}"
    )


def test_every_credit_has_a_name_and_a_license():
    data = json.loads(CREDITS.read_text(encoding="utf-8"))
    for section in ("frontend", "backend", "images", "services"):
        assert section in data, f"missing section {section}"
        for entry in data[section]:
            assert entry["name"], f"{section}: an entry has no name"
            # "unknown" is allowed and honest; an empty string is not.
            assert entry["license"], f"{entry['name']}: no license value"
            assert entry["version"], f"{entry['name']}: no version value"
