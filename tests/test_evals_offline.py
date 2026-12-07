"""Verify all Phase 3 and Phase 4 evaluation cases pass offline contract checks on disposable DBs."""

from evals.run_phase3 import run_suite
from evals.run_phase4 import run_eval


def test_offline_eval_contract_suite():
    report = run_suite(live=False)
    assert report["total"] >= 24
    assert report["passed"] == report["total"], [
        r for r in report["results"] if not r["passed"]
    ]
    assert report["critical_passed"] == report["critical_total"]


def test_phase4_offline_eval_suite():
    assert run_eval() == 0
