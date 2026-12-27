import ast

import services.retrospective.autopilot as autopilot


def test_stage1_updates_target_desk_config_not_ledgers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg_dir = tmp_path / "services"
    cfg_dir.mkdir(parents=True, exist_ok=True)

    desk_cfg_file = cfg_dir / "desk_config.py"
    desk_cfg_file.write_text(
        "DESK_PROFILES = {\n"
        '    "tactical": DeskProfile(\n'
        '        name="Tactical",\n'
        "        min_margin=9.0,\n"
        "        live_min_margin=9.5,\n"
        "        min_dump_freq_pct=35.0,\n"
        "    ),\n"
        "}\n",
        encoding="utf-8",
    )

    ledgers_file = cfg_dir / "ledgers.py"
    ledgers_file.write_text("# untouched sentinel\n", encoding="utf-8")

    monkeypatch.setattr(autopilot, "DESK_CONFIG_PATH", "services/desk_config.py")
    monkeypatch.setattr(autopilot, "check_autopilot_allowed", lambda: (True, "ai-autopilot", "ok"))
    monkeypatch.setenv("GITHUB_TOKEN", "")

    approved = [
        {
            "desk": "tactical",
            "parameter": "min_dump_freq_pct",
            "current_value": 35.0,
            "proposed_value": 25.0,
            "rationale": "Broader tactical candidate pool",
        }
    ]

    patched_src, applied = autopilot._apply_approved_stage1_to_desk_config(
        desk_cfg_file.read_text(encoding="utf-8"),
        approved,
    )
    assert len(applied) == 1
    assert applied[0]["desk"] == "tactical"
    assert applied[0]["new_value"] == 25.0
    assert "min_dump_freq_pct=25.0," in patched_src
    assert ledgers_file.read_text(encoding="utf-8") == "# untouched sentinel\n"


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


def test_tactical_min_dump_freq_and_profile_bounds():
    from services.desk import Desk

    hold = Desk.get_desk_profile("hold")
    tac = Desk.get_desk_profile("tactical")
    assert hold.max_vwap_ratio_180d <= 0.90
    assert hold.vol_pct <= 0.06
    assert tac.min_dump_freq_pct <= 35.0


def test_nested_profile_helpers_and_stage1_source_patching():
    base_tac = autopilot.DESK_PROFILES["tactical"]

    swing_path = "selection.swing_amp_min_pct"
    pricing_path = "pricing.sell_stabilized_weight"

    orig_swing = autopilot._get_profile_attr(base_tac, swing_path)
    orig_pricing = autopilot._get_profile_attr(base_tac, pricing_path)

    next_swing = orig_swing + 4.5
    next_pricing = round(orig_pricing + 0.15 if orig_pricing < 0.8 else orig_pricing - 0.15, 2)

    updated_tac = autopilot._set_profile_attr(base_tac, swing_path, next_swing)
    updated_tac = autopilot._set_profile_attr(updated_tac, pricing_path, next_pricing)

    assert autopilot._get_profile_attr(updated_tac, swing_path) == next_swing
    assert autopilot._get_profile_attr(updated_tac, pricing_path) == next_pricing
    assert autopilot._get_profile_attr(base_tac, swing_path) == orig_swing
    assert autopilot._get_profile_attr(base_tac, pricing_path) == orig_pricing

    sample_src = (
        "DESK_PROFILES = {\n"
        '    "tactical": DeskProfile(\n'
        '        name="Tactical",\n'
        "        min_dump_freq_pct=35.0,\n"
        "        selection=DeskSelectionConfig(\n"
        f"            swing_amp_min_pct={orig_swing},\n"
        "        ),\n"
        "        pricing=DeskPricingConfig(\n"
        f"            sell_stabilized_weight={orig_pricing},\n"
        "        ),\n"
        "    ),\n"
        "}\n"
    )

    patched_src, applied = autopilot._apply_approved_stage1_to_desk_config(
        sample_src,
        [
            {
                "desk": "tactical",
                "parameter": swing_path,
                "current_value": orig_swing,
                "proposed_value": next_swing,
                "rationale": "Test nested selection update",
            },
            {
                "desk": "tactical",
                "parameter": pricing_path,
                "current_value": orig_pricing,
                "proposed_value": next_pricing,
                "rationale": "Test nested pricing update",
            },
        ],
    )

    assert len(applied) == 2
    assert f"swing_amp_min_pct={next_swing}" in patched_src
    assert f"sell_stabilized_weight={next_pricing}" in patched_src
    ast.parse(patched_src)