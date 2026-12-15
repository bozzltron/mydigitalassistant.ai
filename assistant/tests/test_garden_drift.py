"""Code, docs and tests must say the same thing about the app.

This is the **prevention** half of the gardener (`plans/2026-12-15-gardener-expansion.md`).
The `gardener` agent finds drift that has already accumulated; this file stops it landing,
and it runs on every commit, which an agent does not.

The pattern is the one already in the repo for `SUPPORTED_UPLOAD_EXTS`
(`frontend/src/components/ui/uploadFormats.test.ts` reads the backend's constant) and for the
agent model table (`scripts/agents-mode.py --check`): **one home for the fact, and a check
that the other copies agree.** A reference doc that is generated from the code cannot
disagree with it — only be stale — so staleness is the failure this pins.

Measured when this landed (2026-12-15): the detector reported **18** routes whose handler had no
docstring (a scan of the docs said 35 of 83 appeared nowhere at all) and **42** settings fields
with no comment. Those became `docs/API.md` and `docs/CONFIGURATION.md`, generated, with every
row carrying a purpose, and the 14 missing docstrings and 37 missing comments were written into
the code rather than into the tables.
"""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _garden():
    """Load `scripts/garden.py` as a module. It is a script, not a package member.

    It must be registered in `sys.modules` before execution: `@dataclass` resolves the
    class's module through that table, and without it the decoration raises
    `AttributeError: 'NoneType' object has no attribute '__dict__'`.
    """
    import sys

    spec = importlib.util.spec_from_file_location("garden", ROOT / "scripts" / "garden.py")
    assert spec and spec.loader, "scripts/garden.py is missing"
    module = importlib.util.module_from_spec(spec)
    sys.modules["garden"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def garden():
    return _garden()


def test_the_api_reference_is_current(garden):
    """A route that exists must appear in `docs/API.md` with a purpose.

    Generated rather than written, so the only way this fails is a stale copy — which is
    exactly the drift that made 35 routes invisible.
    """
    expected = garden.render_api_doc()
    actual = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
    assert actual == expected, (
        "docs/API.md is stale against the app's route table. Run "
        "`python scripts/garden.py --sync-docs` and commit the result."
    )


def test_the_settings_reference_is_current(garden):
    """Every `Settings` field must appear in `docs/CONFIGURATION.md`."""
    expected = garden.render_config_doc()
    actual = (ROOT / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8")
    assert actual == expected, (
        "docs/CONFIGURATION.md is stale against `Settings`. Run "
        "`python scripts/garden.py --sync-docs` and commit the result."
    )


def test_every_route_says_what_it_does(garden):
    """"It is listed" is not "it is documented". A row with no purpose is a gap.

    The purpose is the handler's own docstring first line, so this asserts the handlers
    carry one — not that someone filled in a table.
    """
    empty = [f"{method} {path}" for method, path, purpose in garden._routes() if not purpose]
    assert not empty, (
        f"{len(empty)} route(s) have no handler docstring, so the reference row is empty: "
        f"{empty}. Write the one line in the handler."
    )


def test_every_settings_field_says_what_it_does(garden):
    """Same rule for the settings model: the comment above the field is the purpose."""
    empty = [env for env, _field, _default, purpose in garden._settings() if not purpose]
    assert not empty, (
        f"{len(empty)} setting(s) have no comment, so the reference row is empty: {empty}. "
        "Write the comment above the field in assistant/backend/config.py."
    )


def test_every_env_example_var_is_consumed(garden):
    """.env.example may be a subset, but nothing in it may be dead.

    Deliberately one-directional: `.env.example` is a curated deployment surface, so a
    setting missing from it is fine and `docs/CONFIGURATION.md` is the complete list. A var
    *in* it that nothing reads is a line an operator will set and nothing will honour.
    "Consumed" includes the compose stack and SearXNG, not only `Settings` — `SEARXNG_SECRET`
    belongs to the searxng container, and calling it dead was this check's first false
    positive.
    """
    consumed = garden._consumed_env_vars()
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    dead = [
        line.split("=", 1)[0]
        for line in text.splitlines()
        if line[:1].isupper() and "=" in line and line.split("=", 1)[0] not in consumed
    ]
    assert not dead, f".env.example documents vars nothing reads: {dead}"


def test_the_always_loaded_rules_stay_within_budget(garden):
    """The rules an agent reads before it starts are a per-turn tax.

    `assistant/AGENTS.md` alone was ~16.3k tokens when this landed. The budget may not rise:
    a rule added to one of these files is paid for by every agent, on every dispatch.
    Moving a section to an on-demand doc (or cutting it) is the way down.
    """
    budgets = json.loads((ROOT / ".agents" / "garden" / "budgets.json").read_text())
    budget = budgets["doc_tokens"]
    measured = sum(
        garden._tokens(ROOT / name)
        for name in garden.ALWAYS_LOADED
        if (ROOT / name).exists()
    )
    assert measured <= budget, (
        f"the always-loaded rules are ~{measured} tokens, over the {budget} budget. "
        "Move a section to an on-demand doc rather than raising the number."
    )
