"""B3 Inno source-contract gate; this is not compiled or interactive UI QA."""
from engine_sources import read_engine_source
from pathlib import Path
import re

import pytest

ENGINE = Path(__file__).resolve().parents[1] / "engine"
ISS = ENGINE / "qtrade-setup-engine.iss"


def index_program(source: str):
    body = re.search(
        r"function ResumeStepIndex\(.*?\): Integer;\s*begin(.*?)\nend;",
        source, re.S,
    ).group(1)
    default = int(re.search(r"Result\s*:=\s*(-?\d+)\s*;", body).group(1))
    branches = []
    for match in re.finditer(r"(?:else\s+)?if\s+(.*?)\s+then\s+Result\s*:=\s*(-?\d+)", body, re.S):
        condition, value = match.groups()
        # Reject unfamiliar grammar instead of silently interpreting a new program.
        names = re.findall(r"StepName\s*=\s*ST_(\w+)", condition)
        residual = re.sub(r"StepName\s*=\s*ST_\w+|\bor\b|[()\s]", "", condition)
        assert names and not residual, f"Unsupported Inno condition: {condition!r}"
        branches.append((names, int(value)))
    assert branches, "ResumeStepIndex branches were not parsed"
    return lambda step: next((value for names, value in branches if step in names), default)


@pytest.mark.parametrize("step,index", [
    ("PAYLOAD_STAGED", 0), ("WSL_FEATURE", 1), ("WSL_MSI", 2),
    ("KERNEL_STAGED", 3), ("WSLCONFIG_WRITTEN", 4), ("KERNEL_VERIFIED", 5),
    ("DISTRO_IMPORTED", 6), ("WINAGENT_INSTALLED", 7), ("IMAGES_LOADED", 8),
    ("CLIENTS_CHECKED", 9), ("SELFTEST_OK", 10), ("DONE", 11),
    ("UNKNOWN", -1), ("", -1), ("rollback-kernel", -1),
])
def test_actual_inno_resume_index(step, index):
    assert index_program(read_engine_source(ISS, encoding="utf-8-sig"))(step) == index


def test_unknown_index_is_rejected_before_step_execution():
    source = read_engine_source(ISS, encoding="utf-8-sig")
    tail = source.split("ResumeIndex := ResumeStepIndex(ResumeStep);", 1)[1]
    before_first_step = tail.split("if ResumeIndex <= 1", 1)[0]
    assert re.search(r"if\s+ResumeIndex\s*(?:<\s*0|=\s*-1).*?(?:FailWith|RaiseException|exit)", before_first_step, re.S), (
        "Unknown resume action must be rejected before entering the success chain"
    )


def image_failure_block(source):
    return source.split("if not RunStep(ST_IMAGES_LOADED) then", 1)[1].split("if ResumeIndex <= 9", 1)[0]


def test_image_failure_button_calls_rollback_not_target_verification():
    block = image_failure_block(read_engine_source(ISS, encoding="utf-8-sig"))
    assert "RunStep('rollback-kernel')" in block
    assert "RunStep('verify-kernel')" not in block


def test_image_failure_survives_secondary_button_result():
    block = image_failure_block(read_engine_source(ISS, encoding="utf-8-sig"))
    # The old FailWith reads mutable LastStep* after RunStep overwrites them.
    before_button = block.split("Answer := MsgBox", 1)[0]
    saved_exit = re.search(r"(\w+)\s*:=\s*LastStepExit\s*;", before_button)
    saved_json = re.search(r"(\w+)\s*:=\s*LastStepJson\s*;", before_button)
    assert saved_exit and saved_json, "Save the original failure before invoking rollback"
    assert re.search(rf"FailWith\(\s*{saved_exit[1]}\s*,\s*JsonStr\(\s*{saved_json[1]}\s*,", block)


@pytest.mark.parametrize("mutation", ["collapse_images", "unknown_zero"])
def test_static_index_oracle_rejects_wrong_fix_negative_controls(mutation):
    # Local source strings only. No edits to product or existing gates.
    good = """function ResumeStepIndex(const StepName: String): Integer;
begin
  Result := -1;
  if StepName = ST_WINAGENT_INSTALLED then Result := 7
  else if StepName = ST_IMAGES_LOADED then Result := 8;
end;"""
    changed = good.replace("Result := 8", "Result := 7") if mutation == "collapse_images" else good.replace("Result := -1", "Result := 0")
    resolve = index_program(changed)
    assert (resolve("IMAGES_LOADED"), resolve("UNKNOWN")) != (8, -1)


def validate_precheck_dispatch(source: str):
    """Bounded source wiring gate; ISCC and real UI execution are separate."""
    helper = re.search(r"procedure RunResumePrecheck\(.*?\nend;", source, re.S)
    assert helper, "Missing known PRECHECK control dispatcher"
    text = re.sub(r"//[^\n]*", "", helper[0])
    required = [
        "if StepName <> ST_PRECHECK then Exit;",
        "if Action <> 'RUN_STEP' then FailWith",
        "SavedStageRoot := OptStageRoot;",
        "OptStageRoot := '';",
        "Passed := RunStep(ST_PRECHECK);",
        "OptStageRoot := SavedStageRoot;",
        "if not Passed then FailWith",
        "StepName := ST_PAYLOAD_STAGED;",
    ]
    positions = [text.find(token) for token in required]
    assert all(p >= 0 for p in positions), "Precheck guards/call/restore/failure result are incomplete"
    assert positions == sorted(positions), "Precheck may advance before validation or lose staged ownership"
    entry = source.split("procedure CurStepChanged(CurStep: TSetupStep);", 1)[1]
    before_index = entry.split("ResumeIndex := ResumeStepIndex(ResumeStep);", 1)[0]
    calls = list(re.finditer(r"RunResumePrecheck\(ResumeStep, ResumeAction\);", before_index))
    assert len(calls) == 2, "Both bootstrap and clean-reinstall must dispatch PRECHECK before indexing"
    bootstrap = before_index.find("RunStep('bootstrap')")
    clean = before_index.rfind("RunStep('clean-reinstall')")
    assert bootstrap < calls[0].start() < clean < calls[1].start()
    tail = entry.split("ResumeIndex := ResumeStepIndex(ResumeStep);", 1)[1]
    assert re.search(r"if ResumeIndex < 0 then\s+FailWith", tail)
    assert re.search(r"if ResumeIndex = 0 then\s+if not RunStep\(ST_PAYLOAD_STAGED\) then\s+FailWith", tail)


def test_actual_inno_precheck_control_path_preserves_unknown_rejection_and_payload_gate():
    source = read_engine_source(ISS, encoding="utf-8-sig")
    assert index_program(source)("PRECHECK") == -1
    validate_precheck_dispatch(source)


@pytest.mark.parametrize("mutation", ["no_real_precheck", "ignore_failure", "lose_stage", "omit_consumer", "skip_payload"])
def test_precheck_dispatch_gate_rejects_wrong_fix_negative_controls(mutation):
    source = read_engine_source(ISS, encoding="utf-8-sig")
    changes = {
        "no_real_precheck": ("Passed := RunStep(ST_PRECHECK);", "Passed := True;"),
        "ignore_failure": ("if not Passed then FailWith", "if False then FailWith"),
        "lose_stage": ("OptStageRoot := SavedStageRoot;", "OptStageRoot := '';"),
        "omit_consumer": ("RunResumePrecheck(ResumeStep, ResumeAction);", ""),
        "skip_payload": ("if ResumeIndex = 0 then\n    if not RunStep(ST_PAYLOAD_STAGED)", "if ResumeIndex = 0 then\n    if not RunStep(ST_WSL_FEATURE)"),
    }
    old, new = changes[mutation]
    assert old in source, "Mutation did not reach the current production code"
    with pytest.raises(AssertionError):
        validate_precheck_dispatch(source.replace(old, new, 1))
