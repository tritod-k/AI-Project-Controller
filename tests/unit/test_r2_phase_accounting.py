"""Check snapshots with pending R2 phase accounting."""


def test_phase_accounting_requires_project_state_reconciliation(tmp_path):
    import json

    from aipc.project.workspace_git_checkpoint import _check_queue_quiescence

    state = tmp_path / "projects" / "test-project" / "runtime" / "state"
    phase = state / "phases" / "first"
    phase.mkdir(parents=True)
    (phase / "canonical_queue.json").write_text(
        json.dumps({"tasks": [{"id": "build", "status": "COMPLETED"}]}), encoding="utf-8"
    )
    (phase / "repair_budget_ledger.json").write_text("{}", encoding="utf-8")
    project = state / "project_state.json"
    project.write_text('{"current_phase":"first"}', encoding="utf-8")
    assert _check_queue_quiescence(tmp_path, "projects") == [
        "Pending phase completion reconciliation for test-project/first"
    ]
    project.write_text('{"current_phase":null}', encoding="utf-8")
    assert not _check_queue_quiescence(tmp_path, "projects")
