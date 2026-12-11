"""cases.py -- every model-proposed case goes through UICaseDef/normalize_step,
exactly as a hand-written ui_cases/*.yaml entry would. Nothing here trusts the
model's output more than a person's."""

from vqa.draft.cases import validate_cases
from vqa.draft.schema import DraftCaseOut, DraftResponse, ScenarioOut


def _response(cases):
    return DraftResponse(
        tier="1_full",
        tier_reason="ticket has clear acceptance criteria",
        acceptance_criteria=["the button submits the form"],
        assumptions=[],
        blocking_questions=[],
        scenarios=[ScenarioOut(index=1, name="submit", description="d", source="ticket", expressible=True)],
        cases=cases,
    )


def test_a_valid_case_passes_through_with_its_original_yaml():
    steps_yaml = '- fill: { selector: "#q", value: "hi" }\n- click: "#send"\n'
    response = _response(
        [DraftCaseOut(scenario_index=1, name="submit works", page="/", steps_yaml=steps_yaml, source="ticket, para 1")]
    )
    valid, rejected = validate_cases(response)
    assert rejected == []
    assert len(valid) == 1
    assert valid[0].name == "submit works"
    assert valid[0].step_count == 2
    assert valid[0].steps_yaml == steps_yaml


def test_a_hallucinated_action_is_rejected_not_written():
    steps_yaml = "- teleport_user: '#somewhere'\n"
    response = _response(
        [DraftCaseOut(scenario_index=1, name="bad case", page="/", steps_yaml=steps_yaml, source="guess")]
    )
    valid, rejected = validate_cases(response)
    assert valid == []
    assert len(rejected) == 1
    assert "teleport_user" in rejected[0].reason or "unknown" in rejected[0].reason.lower()


def test_malformed_yaml_is_rejected_cleanly():
    response = _response(
        [DraftCaseOut(scenario_index=1, name="bad yaml", page="/", steps_yaml="not: [valid, yaml:", source="guess")]
    )
    valid, rejected = validate_cases(response)
    assert valid == []
    assert len(rejected) == 1


def test_steps_yaml_that_is_not_a_list_is_rejected():
    response = _response(
        [DraftCaseOut(scenario_index=1, name="not a list", page="/", steps_yaml="just: a mapping", source="guess")]
    )
    valid, rejected = validate_cases(response)
    assert valid == [] and len(rejected) == 1


def test_a_bad_page_path_is_rejected():
    response = _response(
        [DraftCaseOut(scenario_index=1, name="bad page", page="no-leading-slash", steps_yaml="- click: '#x'\n", source="guess")]
    )
    valid, rejected = validate_cases(response)
    assert valid == [] and len(rejected) == 1


def test_mixed_valid_and_invalid_cases_are_split_correctly():
    good = DraftCaseOut(scenario_index=1, name="good", page="/", steps_yaml="- click: '#ok'\n", source="ticket")
    bad = DraftCaseOut(scenario_index=2, name="bad", page="/", steps_yaml="- nonsense_action: {}\n", source="guess")
    valid, rejected = validate_cases(_response([good, bad]))
    assert [c.name for c in valid] == ["good"]
    assert [c.name for c in rejected] == ["bad"]


def test_assumptions_carry_through_to_the_validated_case():
    response = _response(
        [DraftCaseOut(
            scenario_index=1, name="with assumption", page="/", steps_yaml="- click: '#x'\n",
            source="ticket", assumptions=["assuming INR currency"],
        )]
    )
    valid, _ = validate_cases(response)
    assert valid[0].assumptions == ["assuming INR currency"]
