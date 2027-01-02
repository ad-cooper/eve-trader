import ast

import services.retrospective.autopilot as autopilot


def test_apply_proposals_in_memory_enforces_allowlist_and_ast(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "services").mkdir(parents=True, exist_ok=True)
    target = tmp_path / "services" / "accounting.py"
    target.write_text("FEE_RATE = 0.01\n", encoding="utf-8")

    proposals = [
        {
            "title": "Valid accounting update",
            "file_path": "services/accounting.py",
            "target_function": "FEE_RATE",
            "expected_impact": "Lower fee",
            "rationale": "Test",
            "before_code": "FEE_RATE = 0.01",
            "after_code": "FEE_RATE = 0.005",
        },
        {
            "title": "Disallowed path",
            "file_path": "services/ledgers.py",
            "target_function": "foo",
            "expected_impact": "None",
            "rationale": "Test",
            "before_code": "a = 1",
            "after_code": "a = 2",
        },
        {
            "title": "Invalid syntax",
            "file_path": "services/accounting.py",
            "target_function": "FEE_RATE",
            "expected_impact": "None",
            "rationale": "Test",
            "before_code": "FEE_RATE = 0.01",
            "after_code": "FEE_RATE = ",
        },
    ]

    updated, skipped = autopilot._apply_proposals_in_memory(proposals, unit_tests=[])
    assert "services/accounting.py" in updated
    assert "FEE_RATE = 0.005" in updated["services/accounting.py"]
    assert len(skipped) == 2


def test_bundle_local_codebase_reads_desk_config_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "services").mkdir(parents=True, exist_ok=True)
    (tmp_path / "services" / "desk_config.py").write_text("DESK_PROFILES = {}\n", encoding="utf-8")
    monkeypatch.setattr(autopilot, "DESK_CONFIG_PATH", "services/desk_config.py")

    bundle = autopilot._bundle_local_codebase()
    assert "### File: services/desk_config.py" in bundle
    assert "DESK_PROFILES = {}" in bundle