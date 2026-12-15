#!/usr/bin/env python3
"""The gardener's detector: mechanical hygiene findings for code, tests and docs.

This script exists because the three categories fail in three different ways, and only
one of those failures is a judgement call:

- **code** grows until nobody reads it (size, not dead symbols — measured 2026-12-15:
  one truly dead public function, 27 functions over 120 lines, a 745-line one);
- **tests** pass without asserting anything (4 of 1747 declare nothing that can fail, once
  `assert_called*` counts as an assertion — the first, blunter probe said 18 and was wrong);
- **docs** say something the code has falsified (35 of 83 routes appeared in no doc;
  42 settings fields were documented nowhere);
- and **drift** is the same fact recorded in two homes that disagree.

The agent (`gardener`) does the judgement: whether a 745-line function is one bad function
or a legitimately linear pipeline, whether a name is honest, whether two docs are redundant
or complementary. This script does the part that must not depend on an agent remembering,
and it runs in `scripts/agent-gates.sh` on every commit.

Usage:
    scripts/garden.py --check            # all probes; exit 1 on a regression
    scripts/garden.py --check --json     # machine-readable
    scripts/garden.py --scoped <paths>   # only findings under these paths
    scripts/garden.py --sync-docs        # regenerate docs/API.md, docs/CONFIGURATION.md
    scripts/garden.py --tighten          # rewrite the budgets to the current counts

The **budgets** file (`.agents/garden/budgets.json`) is a ratchet: a count may fall, never
rise. That is what lets this land on a repo that already has 27 long functions instead of
failing on day one and being deleted on day two. It is the same shape as
`test_the_run_path_stays_small`: the number is the decision, and it only moves down.

Doc drift is deliberately **not** budgeted. `docs/API.md` and `docs/CONFIGURATION.md` are
generated from the app's route table and the settings model, so they cannot disagree with
the code — only be *stale*, which is a failure, not a budget.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUDGET_FILE = ROOT / ".agents" / "garden" / "budgets.json"
API_DOC = ROOT / "docs" / "API.md"
CONFIG_DOC = ROOT / "docs" / "CONFIGURATION.md"

# Thresholds. Both counts are budgeted rather than enforced absolutely, because a 745-line
# streaming loop is a real thing that may legitimately take a while to split. `FILE_LINES` is
# generous on purpose: it is a "this is now two files" signal, not a style rule.
FUNC_LINES = 120
FILE_LINES = 900

# Files that are long *on purpose* and would be a different file if split. Each one needs a
# reason, because "it is long" is otherwise indistinguishable from "it grew unread".
LONG_FILE_EXEMPT = {
    "assistant/backend/main.py": "the FastAPI app: one route table, no logic of its own",
    "assistant/backend/memory/store.py": "the memory store: one class, one transaction scope",
}

# A docstring's first line is the human purpose of a route. Generated docs carry it verbatim
# so the reference cannot drift from the handler.
DOCSTRING_MAX = 160


@dataclass(frozen=True)
class Finding:
    """One mechanical defect. `falsifier` says what would prove it is not one."""

    id: str
    category: str  # code | test | doc | drift
    where: str
    claim: str
    falsifier: str
    severity: str = "S4"


def _py_files(*roots: str) -> list[Path]:
    out: list[Path] = []
    for root in roots:
        out.extend(sorted((ROOT / root).rglob("*.py")))
    return [p for p in out if "__pycache__" not in p.parts]


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


# --------------------------------------------------------------------------- code


def probe_code_size() -> list[Finding]:
    """Long functions and long files, because that is where code stops being read.

    Not dead symbols: ruff `F401/F811` already covers unused imports, and a name-based scan
    for unused *functions* is 2% precise here (42 of 43 hits are route/tool handlers that are
    registered by decorator). A detector that cries wolf gets deleted under the ratchet.
    """
    findings: list[Finding] = []
    for path in _py_files("assistant/backend", "assistant/cli", "scripts"):
        rel = _rel(path)
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) > FILE_LINES and rel not in LONG_FILE_EXEMPT:
            findings.append(
                Finding(
                    id="g-code-file-size",
                    category="code",
                    where=f"{rel}:1",
                    claim=f"{len(lines)} lines, over the {FILE_LINES}-line threshold",
                    falsifier="split it, or add it to LONG_FILE_EXEMPT with a reason",
                )
            )
        try:
            tree = ast.parse(lines and "\n".join(lines) or "")
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            span = (node.end_lineno or node.lineno) - node.lineno
            if span > FUNC_LINES:
                findings.append(
                    Finding(
                        id="g-code-func-size",
                        category="code",
                        where=f"{rel}:{node.lineno}",
                        claim=f"`{node.name}` is {span} lines, over {FUNC_LINES}",
                        falsifier="extract a helper, or show the body is one linear pass",
                    )
                )
    return findings


def probe_dead_symbols() -> list[Finding]:
    """Public functions nothing references. Decorator-registered ones are not dead.

    The exemption is the whole point: FastAPI registers handlers through `@app.get(...)`,
    so a name-based scan reports 42 live handlers as dead. This probe only reports the
    residue after that exemption, which measured 1 at HEAD.
    """
    sources = {
        p: p.read_text(encoding="utf-8", errors="ignore")
        for p in _py_files("assistant", "scripts")
    }
    everything = "\n".join(sources.values())
    findings: list[Finding] = []
    for path in _py_files("assistant/backend"):
        try:
            tree = ast.parse(sources[path])
        except SyntaxError:
            continue
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if node.name.startswith("_") or node.decorator_list or node.name == "main":
                continue
            if len(re.findall(rf"\b{re.escape(node.name)}\b", everything)) <= 1:
                findings.append(
                    Finding(
                        id="g-code-dead-symbol",
                        category="code",
                        where=f"{_rel(path)}:{node.lineno}",
                        claim=f"`{node.name}` is defined and referenced nowhere, tests included",
                        falsifier="delete it, or the reference is dynamic (then say where)",
                        severity="S4",
                    )
                )
    return findings


# --------------------------------------------------------------------------- tests


def _asserts(node: ast.AST) -> int:
    """Assertions in a test body, including the `pytest.raises` form.

    `with pytest.raises(...)` is an assertion to pytest, so counting only `ast.Assert`
    would report 77 tests as empty instead of the 4 that really are.
    """
    total = 0
    for child in ast.walk(node):
        if isinstance(child, ast.Assert):
            total += 1
        elif isinstance(child, ast.Call):
            func = child.func
            name = getattr(func, "attr", None) or getattr(func, "id", None)
            if name in {"raises", "fail", "assert_called", "assert_called_with",
                        "assert_called_once", "assert_called_once_with", "assert_awaited",
                        "assert_awaited_once", "assert_not_called"}:
                total += 1
    return total


def probe_tests() -> list[Finding]:
    """Tests that assert nothing.

    **There is deliberately no mock-only probe**, and that is a measurement, not a
    preference. It was written and run at HEAD: it reported 14 tests whose only assertion
    is `client.memory_list.assert_called_once_with(...)`, and all 14 were legitimate — in a
    CLI command test, the argument the command constructs *is* the behaviour under test.
    A probe that reports 14 findings of which 14 are sound is noise, and under the ratchet
    noise is what gets a gate deleted. Judging "is this a mirror test?" stays with the
    agent, which can read what the test is for.

    A "must not raise" test is not an empty test: pytest fails it on a raise. Those carry
    `# no-assert-ok: <reason>` in the body — the same idiom the codebase already used — and
    the reason is required, because a marker with no reason is a rule nobody can review.
    """
    findings: list[Finding] = []
    for path in _py_files("assistant/tests"):
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if not node.name.startswith("test_"):
                continue
            if _asserts(node):
                continue
            body = "\n".join(lines[node.lineno - 1 : (node.end_lineno or node.lineno)])
            if re.search(r"#\s*no-assert-ok:\s*\S", body):
                continue
            findings.append(
                Finding(
                    id="g-test-no-assert",
                    category="test",
                    where=f"{_rel(path)}:{node.lineno}",
                    claim=f"`{node.name}` asserts nothing and raises nothing",
                    falsifier="add the assertion, or write `# no-assert-ok: <why>`",
                )
            )
    return findings


# --------------------------------------------------------------------------- docs


# The rules an agent reads before it does anything. Their size is a per-turn tax on every
# agent, which is why it is the one budget measured in tokens rather than lines.
#
# The list is **what a fresh session is handed without anyone opening a file**, which is the
# only definition under which the tax is real: this repo's harness injects the root
# `AGENTS.md` and the nearest one above the working directory. `RUNBOOK.md`,
# `docs/AGENTIC_WORKFLOW.md` and `docs/GLOSSARY.md` are normative but are read on demand, so
# they cost nothing until someone opens them — the first version of this probe counted all
# five and reported ~38.4k, which overstated the tax by ~15k and would have failed a gate for
# editing a file nobody pays for. Normative is not the same as always-loaded.
ALWAYS_LOADED = (
    "AGENTS.md",
    "assistant/AGENTS.md",
)


def _tokens(path: Path) -> int:
    """Approximate tokens. The usual 4-chars-per-token ratio; good enough for a budget."""
    return len(path.read_text(encoding="utf-8")) // 4


def probe_doc_budget() -> list[Finding]:
    total = sum(_tokens(ROOT / f) for f in ALWAYS_LOADED if (ROOT / f).exists())
    # `doc_tokens` is its own key because it counts tokens, not findings. Every other
    # budget counts findings, and conflating the two units is how a ratchet stops meaning
    # anything.
    budget = _load_budgets().get("doc_tokens")
    if budget is None:
        # A missing budget is not "no budget": it is a gate that would pass for ever.
        return [
            Finding(
                id="g-doc-always-loaded-tokens",
                category="doc",
                where=" + ".join(ALWAYS_LOADED),
                claim="no `doc_tokens` budget is recorded, so nothing is ratcheted",
                falsifier="run `python scripts/garden.py --tighten` and commit the result",
            )
        ]
    if total <= budget:
        return []
    return [
        Finding(
            id="g-doc-always-loaded-tokens",
            category="doc",
            where=" + ".join(ALWAYS_LOADED),
            claim=f"the always-loaded rules are ~{total} tokens, over the budget of {budget}",
            falsifier="move a section to an on-demand doc, or cut it",
        )
    ]


LINK = re.compile(r"\[[^\]]+\]\(([^)#]+)")


def probe_doc_links() -> list[Finding]:
    """Internal markdown links that resolve to nothing. A dead link is a dead claim.

    The corpus is every tracked markdown file, not only `docs/`: `assistant/AGENTS.md` is
    injected into every session in that directory, so a dead link there is the most
    expensive one in the repo. `.agents/runs/` is excluded because it is git-ignored working
    state — an abandoned run's half-written link is not the project's.
    """
    findings: list[Finding] = []
    paths = (
        sorted(ROOT.glob("*.md"))
        + sorted((ROOT / "docs").rglob("*.md"))
        + sorted((ROOT / "assistant").glob("*.md"))
        + [p for p in sorted((ROOT / ".agents").rglob("*.md")) if "runs" not in p.parts]
    )
    for path in paths:
        rel = _rel(path)
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for target in LINK.findall(line):
                if target.startswith(("http://", "https://", "mailto:")):
                    continue
                resolved = (path.parent / target).resolve()
                if not resolved.exists():
                    findings.append(
                        Finding(
                            id="g-doc-dead-link",
                            category="doc",
                            where=f"{rel}:{lineno}",
                            claim=f"link to `{target}` does not resolve",
                            falsifier="fix the path or remove the link",
                        )
                    )
    return findings


# --------------------------------------------------------------------------- drift


def _routes() -> list[tuple[str, str, str]]:
    """(method, path, purpose) for every route on the app, read from the source.

    The app object is imported rather than regex-scraped, because a regex misses routes
    built by loops and would call a documented route undocumented. Importing is safe: the
    module builds objects and binds nothing.

    Framework-owned routes (`/docs`, `/openapi.json`, …) carry no handler docstring because
    there is no handler of ours — describing them from the framework's own purpose is a
    fact, whereas "—" would be a gap a human has to close by writing a sentence about
    FastAPI's UI.
    """
    sys.path.insert(0, str(ROOT))
    from assistant.backend.main import app

    framework = {
        "/docs": "FastAPI's interactive docs (framework-owned)",
        "/docs/oauth2-redirect": "FastAPI's OAuth2 redirect for /docs (framework-owned)",
        "/openapi.json": "the OpenAPI schema FastAPI generates (framework-owned)",
        "/redoc": "FastAPI's ReDoc renderer (framework-owned)",
    }

    out: list[tuple[str, str, str]] = []
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or set()
        if not path:
            continue
        endpoint = getattr(route, "endpoint", None)
        purpose = framework.get(path, "")
        if not purpose and endpoint is not None:
            doc = (getattr(endpoint, "__doc__", "") or "").strip()
            purpose = doc.splitlines()[0].strip() if doc else ""
        for method in sorted(m for m in methods if m != "HEAD"):
            out.append((method, path, purpose[:DOCSTRING_MAX]))
    return sorted(set(out))


def _concise(text: str, limit: int = 180) -> str:
    """First sentence of a comment block, for a table cell.

    The full paragraph stays in `config.py`, where it is next to the field it explains.
    A reference table is scanned, not read, and pasting the paragraph in makes the row
    unreadable — which is the context-flood the docs rubric exists to stop.
    """
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for sep in (". ", "; "):
        index = cut.rfind(sep)
        if index > limit // 2:
            return cut[: index + 1].strip()
    return cut.rsplit(" ", 1)[0].rstrip(",;:") + " …"


def _settings() -> list[tuple[str, str, str, str]]:
    """(env var, field, default, purpose) for every settings field.

    The purpose is the comment block immediately above the field, because that is where
    this file already keeps it. A field with no comment gets an empty purpose, which the
    generator reports as a gap rather than inventing a sentence for.
    """
    sys.path.insert(0, str(ROOT))
    from assistant.backend.config import Settings

    lines = (ROOT / "assistant" / "backend" / "config.py").read_text().splitlines()
    comments: dict[str, str] = {}
    for i, line in enumerate(lines):
        match = re.match(r"^    ([a-z][a-z0-9_]*)\s*:", line)
        if not match:
            continue
        # A field can document itself two ways: a comment block above it, or a trailing
        # `# ...` on the same line. Both are where the author already put the reason, and
        # reading only one of them reported 42 gaps where the real number is smaller.
        block: list[str] = []
        j = i - 1
        while j >= 0 and lines[j].strip().startswith("#"):
            block.insert(0, lines[j].strip().lstrip("#").strip())
            j -= 1
        trailing = re.search(r"#\s*(.+)$", line)
        if trailing and "=" in line.split("#", 1)[0]:
            block.append(trailing.group(1).strip())
        comments[match.group(1)] = " ".join(block).strip()

    out: list[tuple[str, str, str, str]] = []
    for name, field in Settings.model_fields.items():
        default = field.default
        rendered = "" if default is None else str(default)
        if len(rendered) > 40:
            rendered = rendered[:37] + "..."
        out.append((name.upper(), name, rendered, _concise(comments.get(name, ""))))
    return out


def probe_drift() -> list[Finding]:
    """The same fact in code and in a reference doc.

    The docs are generated, so the only failure is staleness -- the code moved and nobody
    re-ran `--sync-docs`. That is deliberately a failure and not a budget: a reference doc
    that is merely "a bit behind" is the drift this whole layer exists to stop.
    """
    findings: list[Finding] = []
    if not API_DOC.exists():
        findings.append(
            Finding("g-drift-api-doc", "drift", "docs/API.md", "the API reference is missing",
                    "run `scripts/garden.py --sync-docs`", "S4")
        )
    elif API_DOC.read_text(encoding="utf-8") != render_api_doc():
        findings.append(
            Finding("g-drift-api-doc", "drift", "docs/API.md",
                    "the API reference is stale against the app's route table",
                    "run `scripts/garden.py --sync-docs`", "S4")
        )
    if not CONFIG_DOC.exists():
        findings.append(
            Finding("g-drift-config-doc", "drift", "docs/CONFIGURATION.md",
                    "the settings reference is missing",
                    "run `scripts/garden.py --sync-docs`", "S4")
        )
    elif CONFIG_DOC.read_text(encoding="utf-8") != render_config_doc():
        findings.append(
            Finding("g-drift-config-doc", "drift", "docs/CONFIGURATION.md",
                    "the settings reference is stale against `Settings`",
                    "run `scripts/garden.py --sync-docs`", "S4")
        )
    # `.env.example` is a curated deployment surface, not a full list, so the check runs one
    # way: every var it names must be *consumed* by something. That is not the same as
    # "declared in Settings" — `SEARXNG_SECRET` is read by the SearXNG container, not by the
    # backend, and the first version of this probe reported it as dead. A detector that
    # cannot tell "used by another service" from "dead" is the false positive that gets a
    # gate deleted, so the definition is consumption, not ownership.
    consumed = _consumed_env_vars()
    for lineno, line in enumerate(
        (ROOT / ".env.example").read_text(encoding="utf-8").splitlines(), 1
    ):
        match = re.match(r"^([A-Z][A-Z0-9_]*)=", line)
        if match and match.group(1) not in consumed:
            findings.append(
                Finding(
                    id="g-drift-dead-env-var",
                    category="drift",
                    where=f".env.example:{lineno}",
                    claim=f"`{match.group(1)}` is documented but nothing reads it",
                    falsifier="wire it up, or delete the line",
                )
            )
    return findings


def _consumed_env_vars() -> set[str]:
    """Every env var something in the repo actually reads.

    Settings fields are the backend's; the compose files and the SearXNG config are the
    stack's. Scanning all three is what makes "documented but dead" answerable.
    """
    consumed = {env for env, *_ in _settings()}
    candidates = (
        list(ROOT.glob("docker-compose*.yml"))
        + list(ROOT.glob("docker-compose*.yaml"))
        + list((ROOT / "searxng").glob("*.yml"))
        + list((ROOT / "searxng").glob("*.yaml"))
    )
    for path in candidates:
        text = path.read_text(encoding="utf-8", errors="ignore")
        consumed.update(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", text))
        consumed.update(re.findall(r"^\s*-?\s*([A-Z][A-Z0-9_]*)[=:]", text, re.M))
    return consumed


def _docs_gaps() -> list[Finding]:
    """Routes and settings with no purpose written. The 'document all of it' half.

    Kept separate from `probe_drift` because it is a *content* gap, not a staleness one:
    the generated doc is current either way, it just has a row that says nothing.
    """
    findings: list[Finding] = []
    for method, path, purpose in _routes():
        if not purpose:
            findings.append(
                Finding("g-doc-route-purpose", "doc", f"{method} {path}",
                        "the handler has no docstring, so the reference row is empty",
                        "write the one line in the handler (the doc is generated)", "S4")
            )
    for env_var, _field, _default, purpose in _settings():
        if not purpose:
            findings.append(
                Finding("g-doc-config-purpose", "doc", env_var,
                        "the settings field has no comment, so the reference row is empty",
                        "write the comment above the field (the doc is generated)", "S4")
            )
    return findings


# --------------------------------------------------------------------------- rendering


def render_api_doc() -> str:
    rows = ["| Method | Path | Purpose |", "|---|---|---|"]
    for method, path, purpose in _routes():
        rows.append(f"| `{method}` | `{path}` | {purpose or '—'} |")
    return (
        "# API reference\n\n"
        "**Generated** by `scripts/garden.py --sync-docs` from the app's own route table.\n"
        "Do not edit: edit the handler's docstring and re-run. `test_garden_drift.py` fails\n"
        "when this file disagrees with the code, so a stale copy cannot land.\n\n"
        "Auth, error shapes and the pipeline behind these routes are in `docs/PIPELINE.md`\n"
        "and `assistant/AGENTS.md`; this file only answers \"what paths exist\".\n\n"
        + "\n".join(rows)
        + "\n"
    )


def render_config_doc() -> str:
    rows = ["| Env var | Field | Default | Purpose |", "|---|---|---|---|"]
    for env_var, field, default, purpose in _settings():
        shown = f"`{default}`" if default != "" else "*empty*"
        rows.append(f"| `{env_var}` | `{field}` | {shown} | {purpose or '—'} |")
    return (
        "# Configuration reference\n\n"
        "**Generated** by `scripts/garden.py --sync-docs` from `Settings` in\n"
        "`assistant/backend/config.py` and the comment above each field. Do not edit: edit\n"
        "the field's comment and re-run. `test_garden_drift.py` fails when this file\n"
        "disagrees with the code.\n\n"
        "Every field is settable as the env var shown. `.env.example` is a **curated**\n"
        "deployment surface — a short list of what an operator normally sets — so a field\n"
        "missing from it is deliberate, not an oversight. This table is the complete one.\n\n"
        + "\n".join(rows)
        + "\n"
    )


# --------------------------------------------------------------------------- budgets


def _load_budgets() -> dict[str, int]:
    if not BUDGET_FILE.exists():
        return {}
    return json.loads(BUDGET_FILE.read_text(encoding="utf-8"))


def _save_budgets(budgets: dict[str, int]) -> None:
    BUDGET_FILE.parent.mkdir(parents=True, exist_ok=True)
    BUDGET_FILE.write_text(json.dumps(budgets, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _counts(findings: list[Finding]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for f in findings:
        counts[f.id] = counts.get(f.id, 0) + 1
    return counts


# Findings that may never occur at all, as opposed to counts that are budgeted. A document
# that disagrees with the code, or a reference row with nothing in it, is not a number to
# manage down — it is the thing this layer exists to prevent.
HARD_PREFIXES = (
    "g-drift",
    "g-doc-route-purpose",
    "g-doc-config-purpose",
    "g-doc-dead-link",
    "g-doc-always-loaded-tokens",
)


def _is_hard(finding: Finding) -> bool:
    return finding.id.startswith(HARD_PREFIXES)


# --------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check", action="store_true", help="report findings; exit 1 on regression"
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--scoped", nargs="*", metavar="PATH", help="only findings under these paths"
    )
    parser.add_argument("--sync-docs", action="store_true", help="regenerate the reference docs")
    parser.add_argument(
        "--tighten", action="store_true", help="lower every budget to today's count"
    )
    args = parser.parse_args(argv)

    if args.sync_docs:
        API_DOC.write_text(render_api_doc(), encoding="utf-8")
        CONFIG_DOC.write_text(render_config_doc(), encoding="utf-8")
        print(f"wrote {_rel(API_DOC)} and {_rel(CONFIG_DOC)}")
        return 0

    findings = (
        probe_code_size()
        + probe_dead_symbols()
        + probe_tests()
        + probe_doc_budget()
        + probe_doc_links()
        + probe_drift()
        + _docs_gaps()
    )

    if args.scoped:
        wanted = tuple(args.scoped)
        # Doc and drift findings are repo-global: a change cannot make them local, and
        # filtering them out is how drift survives a scoped pass. Everything else is
        # limited to the paths the run touched.
        findings = [
            f
            for f in findings
            if f.id.startswith(("g-drift", "g-doc"))
            or any(f.where.startswith(w) for w in wanted)
        ]

    budgets = _load_budgets()
    if args.tighten:
        counts = _counts(findings)
        for key in set(budgets) | set(counts):
            if key.startswith(HARD_PREFIXES) or key == "doc_tokens":
                continue
            budgets[key] = counts.get(key, 0)
        budgets["doc_tokens"] = sum(
            _tokens(ROOT / f) for f in ALWAYS_LOADED if (ROOT / f).exists()
        )
        _save_budgets(budgets)
        print(f"tightened the budgets to the current counts ({len(budgets)} keys)")
        return 0

    counts = _counts(findings)

    # Two kinds of finding, and the difference is the point. A **budgeted** count may be
    # above zero (the repo already had 27 long functions when this landed) and fails only
    # when it rises. A **hard** finding means a document disagrees with the code or a
    # reference row says nothing, and any occurrence is a failure — a reference doc that is
    # "a bit stale" is the drift this layer exists to stop.
    hard = sorted(f"{f.where}  {f.id}: {f.claim}" for f in findings if _is_hard(f))
    regressions: list[str] = []
    for key, count in sorted(counts.items()):
        if key.startswith(HARD_PREFIXES):
            continue
        allowed = budgets.get(key, 0)
        if count > allowed:
            regressions.append(f"{key}: {count} (budget {allowed})")
    regressions.extend(hard)

    if args.json:
        print(json.dumps({"findings": [asdict(f) for f in findings], "counts": counts,
                          "budgets": budgets, "regressions": regressions}, indent=2))
    else:
        for f in findings:
            if _is_hard(f):
                print(f"{f.severity} {f.id} {f.where}\n    {f.claim}\n    falsifier: {f.falsifier}")
        if counts:
            print("\n== counts vs budget")
            for key, count in sorted(counts.items()):
                if key.startswith(HARD_PREFIXES):
                    print(f"   {key:32s} {count:5d} / {'must be 0':>5s}  "
                          f"{'FAIL' if count else 'ok'}")
                    continue
                allowed = budgets.get(key, 0)
                flag = "OVER" if count > allowed else "ok"
                print(f"   {key:32s} {count:5d} / {allowed:5d}  {flag}")
        if regressions:
            print("\n== regressions")
            for r in regressions:
                print("   " + r)
            print("\n   A budgeted count that rose: fix it, or if the rise is deliberate run")
            print("   --tighten and say why in the commit message. A ratchet that moves both")
            print("   ways is a number nobody chose.")
            print("   A hard finding has no budget: the doc and the code must agree.")

    return 1 if regressions else 0


if __name__ == "__main__":
    sys.exit(main())
