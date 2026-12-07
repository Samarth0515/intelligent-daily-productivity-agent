"""Verify all Phase 3, Phase 4, Phase 5, and Phase 6 evaluation cases pass offline checks."""

from evals.run_phase3 import run_suite
from evals.run_phase4 import run_eval
from evals.run_phase5 import run_offline_eval
from evals.run_phase6 import run_offline_eval as run_phase6_offline


def test_offline_eval_contract_suite():
    report = run_suite(live=False)
    assert report["total"] >= 24
    assert report["passed"] == report["total"], [
        r for r in report["results"] if not r["passed"]
    ]
    assert report["critical_passed"] == report["critical_total"]


def test_phase4_offline_eval_suite():
    assert run_eval() == 0


def test_phase5_offline_eval_suite():
    assert run_offline_eval() == 0


def test_phase6_offline_eval_suite():
    assert run_phase6_offline() == 0
