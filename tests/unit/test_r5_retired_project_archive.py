"""Native FINAL-04 checks apply to active projects after historical retirement."""

from pathlib import Path

from aipc.project.workspace_git_checkpoint import verify_workspace_git_quiescence


def test_retired_project_archive_is_outside_active_final04(tmp_path: Path) -> None:
    from tests.unit.test_r3_cross_path_invariants import _init_minimal_final04_workspace

    ws = tmp_path / "workspace"
    payload = {"status": "COMPLETED", "current_phase": None, "completed_phases": ["d03"]}
    state = _init_minimal_final04_workspace(ws, "retired", ["phase-01"], payload)
    original = state.read_bytes()
    report = verify_workspace_git_quiescence(ws)
    assert any("Inconsistent ProjectState for retired" in item for item in report.violations)

    archive = ws / "receipts" / "retired-projects" / "v141-d03"
    archive.mkdir(parents=True)
    (ws / "projects" / "retired").rename(archive / "retired")
    assert (archive / "retired" / "runtime" / "state" / state.name).read_bytes() == original
    assert verify_workspace_git_quiescence(ws).passed

    _init_minimal_final04_workspace(ws, "active", ["phase-01", "phase-02"], payload)
    report = verify_workspace_git_quiescence(ws)
    assert any("Inconsistent ProjectState for active" in item for item in report.violations)
