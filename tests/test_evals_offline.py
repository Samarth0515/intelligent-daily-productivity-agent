"""Verify all 24 Phase 3 evaluation cases pass offline contract checks on disposable DBs."""

from evals.run_phase3 import run_suite


def test_offline_eval_contract_suite():
    report = run_suite(live=False)
    assert report["total"] >= 24
    assert report["passed"] == report["total"], [
        r for r in report["results"] if not r["passed"]
    ]
    assert report["critical_passed"] == report["critical_total"]
