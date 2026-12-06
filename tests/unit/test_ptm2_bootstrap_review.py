"""PTM-2 checks through the native review entry points."""

import json
from pathlib import Path

from tests.review.conftest import review_case as review_case
from tests.unit.test_c7_rce01_reviewer_cli import _build_job_bundle, _probe

from aipc.review.subscription_reviewer_gate import EXIT_REVISE_OR_BLOCKED, main


def test_native_cli_rejects_standalone_task_dispatch(tmp_path, monkeypatch, review_case, capsys):
    job_path, job, _, _ = _build_job_bundle(review_case, tmp_path)
    probes = []

    def observe():
        probes.append("unexpected")
        return _probe(codex_ok=False, agy_ok=False)

    monkeypatch.setattr(
        "aipc.review.subscription_reviewer_gate.qualify_subscription_reviewer_runtimes",
        observe,
    )
    assert main([str(job_path)]) == EXIT_REVISE_OR_BLOCKED
    summary = json.loads(capsys.readouterr().out)
    assert summary["gate_outcome"] == "BLOCKED"
    assert probes == []
    assert not tuple(Path(job.gate_config.evidence_output_dir).rglob("record.json"))
