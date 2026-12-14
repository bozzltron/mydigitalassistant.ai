"""Tests for ``scripts/ledger-audit.py``.

The audit exists because a script cannot be forgotten, so it needs the thing it exists to
enforce: a test that would go red if it stopped working. Its first real run produced a
phantom failure — a claim containing escaped pipes (``\\|\\| true``) shifted the columns —
so case 10 is that regression, kept permanently.

Cases 2 and 3 pin the rule that replaced "fail on an empty ledger": the invariant is not
"a run must find something", it is "every gate must be accounted for". An empty run passes
when its log line records which gates ran, and fails when it does not — because on the first
day of the harness, "nothing found" and "nothing ran" were indistinguishable, and it was the
second one.
"""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ledger-audit.py"

_spec = importlib.util.spec_from_file_location("ledger_audit", SCRIPT)
ledger_audit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ledger_audit)

HEADER = ("| id | src | sev | claim | where | falsifier | disposition | closed |\n"
          "|---|---|---|---|---|---|---|---|\n")


def row(rid="r-01", src="reviewer", sev="S2", claim="a defect", where="`README.md`",
        falsifier="wrong if the test passes", disposition="fix `README.md`"):
    return f"| {rid} | {src} | {sev} | {claim} | {where} | {falsifier} | {disposition} | |\n"


@pytest.fixture
def env(tmp_path):
    """A miniature repo: one ledger, a register, a log."""
    (tmp_path / ".agents" / "runs" / "2026-01-01-abcd").mkdir(parents=True)
    (tmp_path / "README.md").write_text("x")
    backlog = tmp_path / ".agents" / "backlog.md"
    backlog.write_text("| id | sev |\n|---|---|\n| B-01 | S2 |\n")
    log = tmp_path / ".agents" / "runs" / "log.jsonl"

    def build(rows: str, log_entries: list[dict] | None = None) -> Path:
        ledger = tmp_path / ".agents" / "runs" / "2026-01-01-abcd" / "ledger.md"
        ledger.write_text(HEADER + rows)
        if log_entries is not None:
            log.write_text("\n".join(json.dumps(e) for e in log_entries) + "\n")
        return ledger

    def run(ledger: Path):
        return ledger_audit.audit(ledger, backlog=backlog, log=log, root=tmp_path)

    return build, run


def test_a_clean_ledger_passes(env):
    build, run = env
    problems, rows = run(build(row()))
    assert (problems, rows) == ([], 1)


def test_an_empty_run_without_a_dispatch_record_fails(env):
    build, run = env
    problems, rows = run(build("", log_entries=[{"run_id": "2026-01-01-abcd", "verdict": "PASS"}]))
    assert rows == 0
    assert any("EMPTY RUN with no dispatch record" in p for p in problems)


def test_an_empty_run_with_a_dispatch_record_passes(env):
    build, run = env
    problems, rows = run(build("", log_entries=[{
        "run_id": "2026-01-01-abcd",
        "gates": {"reviewer": {"dispatched": True, "rows": 0},
                  "tester": {"dispatched": True, "rows": 0}},
    }]))
    assert (problems, rows) == ([], 0)


def test_an_undispositioned_row_fails(env):
    build, run = env
    problems, _ = run(build(row(disposition="")))
    assert any("NO DISPOSITION" in p for p in problems)


def test_a_fix_citing_a_missing_path_fails(env):
    build, run = env
    problems, _ = run(build(row(disposition="fix `ghost/path.py`")))
    assert any("none of those exist" in p for p in problems)


def test_a_defer_to_a_missing_register_row_fails(env):
    build, run = env
    problems, _ = run(build(row(disposition="defer → B-999")))
    assert any("absent from the register" in p for p in problems)


def test_an_escalate_with_no_reason_fails(env):
    build, run = env
    problems, _ = run(build(row(disposition="escalate")))
    assert any("no reason" in p for p in problems)


def test_a_reject_citing_no_check_fails(env):
    build, run = env
    problems, _ = run(build(row(disposition="reject", falsifier="it is fine")))
    assert any("cites no check" in p for p in problems)


def test_bad_severity_source_and_duplicate_id_are_all_reported(env):
    build, run = env
    rows = row(rid="r-01", sev="S9") + row(rid="r-01", src="ghost")
    problems, _ = run(build(rows))
    assert any("is not one of S1" in p for p in problems)
    assert any("unknown src" in p for p in problems)
    assert any("duplicate row id" in p for p in problems)


def test_escaped_pipes_in_a_claim_do_not_shift_columns(env):
    """The regression from the audit's first real run: `\\|\\| true` is literal text."""
    build, run = env
    problems, _ = run(build(row(claim="the guard is `x \\|\\| true` and never fails")))
    assert problems == [], problems


def test_an_unescaped_pipe_is_reported_as_a_malformed_row(env):
    """A shifted row must say so, not blame a field that moved under it."""
    build, run = env
    problems, rows = run(build(row(claim="a | b")))
    assert rows == 1
    assert any("expected 8" in p and "unescaped" in p for p in problems)


def test_no_ledger_is_not_a_failure(tmp_path):
    missing = tmp_path / ".agents" / "runs" / "nope" / "ledger.md"
    assert not missing.exists()
    assert ledger_audit.main(["--ledger", str(missing)]) == 2


def test_every_problem_is_reported_not_just_the_first(env):
    build, run = env
    rows = row(rid="r-01", sev="S9", disposition="") + row(rid="r-02", src="ghost", claim="")
    problems, _ = run(build(rows))
    assert len(problems) >= 4, problems


def test_hits_are_derived_from_closed_cells_not_self_reported(env, tmp_path, capsys):
    """B-19: the verifier wrote its own `hits`, so every run looked like precision 1.0.

    The number now comes from ledger state the counting session did not author: a
    row counts only when it is **closed** and not rejected. The dispatcher fills
    `gates.<gate>.hits` from `--hits` at commit.
    """
    build, _ = env
    closed = ("| r-01 | reviewer | S2 | a defect | `README.md` | wrong if | "
              "fix `README.md` | verifier |\n")
    open_row = row(rid="r-02")
    rejected = ("| r-03 | reviewer | S3 | not real | `README.md` | wrong if it passes | "
                "reject `pytest x` | |\n")
    build(closed + open_row + rejected)

    assert ledger_audit.main(["--run", "2026-01-01-abcd", "--root", str(tmp_path), "--hits"]) == 0
    out = capsys.readouterr().out
    assert "rows=3" in out, out
    assert "hits=1" in out, f"only the closed, non-rejected row is a hit — got {out!r}"


def test_run_id_selects_that_run_and_never_guesses(env, tmp_path):
    build, _ = env
    build(row())
    assert ledger_audit.main(["--run", "2026-01-01-abcd", "--root", str(tmp_path)]) == 0
    assert ledger_audit.main(["--run", "does-not-exist", "--root", str(tmp_path)]) == 2


AMEND_HEADER = "\n## Amendments\n\n| id | date | by | ruling |\n|---|---|---|---|\n"


def amendment(rid="r-01", date="2026-11-01", by="human", ruling="sev: S3 → S2"):
    return f"| {rid} | {date} | {by} | {ruling} |\n"


def test_a_deferral_of_an_s2_finding_fails(env):
    """S2 is fix or escalate. A deferral of a stability finding is the run not looking."""
    build, run = env
    problems, _ = run(build(row(sev="S2", disposition="defer → B-01")))
    assert any("defer" in p and "S2" in p for p in problems), problems


def test_an_s3_deferral_is_legal(env):
    build, run = env
    problems, _ = run(build(row(sev="S3", disposition="defer → B-01")))
    assert problems == [], problems


def test_an_amendment_raises_severity_and_makes_the_deferral_illegal(env):
    """The 2026-10-31 case: the reviewer read it as S3, the verifier ruled S2."""
    build, run = env
    problems, _ = run(build(row(sev="S3", disposition="defer → B-01") + AMEND_HEADER
                            + amendment(ruling="sev: S3 → S2")))
    assert any("defer" in p and "S2" in p for p in problems), problems


def test_an_amendment_can_supply_the_disposition_nobody_was_allowed_to_write(env):
    """A `v-` row is born after the only disposition pass; the ruling repairs it.

    Without this the run is PARTIAL forever with every requirement met — which is
    exactly what happened to 2026-10-31-b03 before amendments existed.
    """
    build, run = env
    problems, _ = run(build(
        row(rid="v-01", src="verifier", sev="S2", disposition="") + AMEND_HEADER
        + amendment(rid="v-01", ruling="disposition: escalate → B-01 the row is a ruling, "
                                        "not work for this run")))
    assert problems == [], problems


def test_an_amendment_naming_a_row_that_does_not_exist_fails(env):
    """A typo in the id would otherwise leave the real row silently unresolved."""
    build, run = env
    problems, _ = run(build(row() + AMEND_HEADER + amendment(rid="r-99")))
    assert any("not in this ledger" in p for p in problems), problems


def test_an_amendment_needs_a_date_and_who_ruled(env):
    build, run = env
    problems, _ = run(build(row() + AMEND_HEADER + amendment(date="", by="")))
    assert any("needs a date" in p for p in problems), problems


def test_an_amendment_that_rules_on_nothing_fails(env):
    build, run = env
    problems, _ = run(build(row() + AMEND_HEADER + amendment(ruling="looks fine to me")))
    assert any("neither `sev:` nor `disposition:`" in p for p in problems), problems



def test_a_fix_by_removal_closes_without_editing_the_row(env):
    """B-38: the remedy can be a deletion, and the row must be able to say so.

    si04's `v-04` was a false statement living only in a transient park note whose
    remedy was to delete the note. `fix` required a path that exists, so the row
    could only be closed by editing its `closed` cell — which the append-only rule
    forbids, and the verifier had to disclose the edit in three places.
    """
    build, run = env
    problems, rows = run(build(row(disposition="fix removed `notes/parked.md`")))
    assert (problems, rows) == ([], 1), problems


def test_a_removal_claim_is_checked_rather_than_trusted(env):
    """The new form must not become a way to cite anything."""
    build, run = env
    problems, _ = run(build(row(disposition="fix removed `README.md`")))
    assert any("still present in the tree" in p for p in problems), problems


def test_a_missing_path_without_the_removed_marker_still_fails(env):
    """The old rule is intact: an unmarked absent citation is a typo, not a remedy."""
    build, run = env
    problems, _ = run(build(row(disposition="fix `notes/parked.md`")))
    assert any("none of those exist" in p for p in problems), problems


# --- B-37: the commit-time fill of gates.<gate>.rows/hits --------------------

def _closed_row(rid, src, closed="done", disposition="fix `README.md`"):
    """A ledger row with a `closed` cell, so it counts as a hit."""
    return (
        f"| {rid} | {src} | S2 | a defect | `README.md` | wrong if the test passes "
        f"| {disposition} | {closed} |\n"
    )


def _log_line(run_id, gates):
    return {"run_id": run_id, "verdict": "PASS", "gates": gates}


def _gates(reviewer_dispatched=True, tester_dispatched=False):
    return {
        "reviewer": {"dispatched": reviewer_dispatched, "rows": 0, "hits": None},
        "tester": {"dispatched": tester_dispatched, "rows": 0, "hits": 0},
    }


def test_fill_hits_writes_the_counts_the_ledger_derives(env):
    """B-37: the numbers come from the ledger, not from the verifier's self-report.

    The verifier writes `hits: null`; before this the gate failed the schema test on
    every run's first log line until a human typed the numbers in.
    """
    build, _run = env
    run_id = "2026-01-01-abcd"
    rows = (
        _closed_row("r-01", "reviewer")          # closed -> a hit
        # open -> a row, not a hit
        + _closed_row("r-02", "reviewer", closed="", disposition="fix `README.md`")
    )
    ledger = build(rows, log_entries=[_log_line(run_id, _gates())])

    messages = ledger_audit.fill_hits(run_id, ledger, ledger.parents[1] / "log.jsonl")

    entry = json.loads((ledger.parents[1] / "log.jsonl").read_text().strip())
    assert entry["gates"]["reviewer"]["rows"] == 2
    assert entry["gates"]["reviewer"]["hits"] == 1
    assert entry["gates"]["tester"] == {"dispatched": False, "rows": 0, "hits": 0}
    assert any("reviewer" in m for m in messages), messages


def test_fill_hits_reports_rows_for_a_gate_that_did_not_run(env):
    """A gate the log says was not dispatched must not be given its rows."""
    build, _run = env
    run_id = "2026-01-01-abcd"
    ledger = build(
        _closed_row("r-01", "tester") + _closed_row("r-02", "reviewer"),
        log_entries=[_log_line(run_id, _gates(tester_dispatched=False))],
    )

    messages = ledger_audit.fill_hits(run_id, ledger, ledger.parents[1] / "log.jsonl")

    entry = json.loads((ledger.parents[1] / "log.jsonl").read_text().strip())
    assert entry["gates"]["tester"]["rows"] == 0
    assert entry["gates"]["tester"]["hits"] == 0
    assert any("tester" in m and "not dispatched" in m for m in messages), messages


def test_fill_hits_is_idempotent(env):
    build, _run = env
    run_id = "2026-01-01-abcd"
    ledger = build(_closed_row("r-01", "reviewer"), log_entries=[_log_line(run_id, _gates())])
    log = ledger.parents[1] / "log.jsonl"

    ledger_audit.fill_hits(run_id, ledger, log)
    first = log.read_text()
    ledger_audit.fill_hits(run_id, ledger, log)

    assert log.read_text() == first, "a second fill changed the line"
