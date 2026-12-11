"""Parsing and validating declared UI steps -- everything here is caught at
`qa lint` time, so a typo fails fast instead of halfway through a run."""

import pytest

from vqa.ui.steps import describe_step, normalize_step


def test_one_key_selector_steps_normalize():
    assert normalize_step({"click": "#send"}) == {"action": "click", "selector": "#send"}
    assert normalize_step({"wait_for": ".done"}) == {"action": "wait_for", "selector": ".done"}
    assert normalize_step({"expect_visible": "h1"}) == {"action": "expect_visible", "selector": "h1"}


def test_selector_steps_accept_a_mapping_with_a_timeout():
    step = normalize_step({"click": {"selector": "#slow", "timeout_ms": 9000}})
    assert step == {"action": "click", "selector": "#slow", "timeout_ms": 9000}


def test_goto_fill_and_press():
    assert normalize_step({"goto": "/chat"}) == {"action": "goto", "path": "/chat"}
    assert normalize_step({"fill": {"selector": "#m", "value": "hi"}}) == {
        "action": "fill",
        "selector": "#m",
        "value": "hi",
    }
    assert normalize_step({"press": {"selector": "#m", "key": "Enter"}}) == {
        "action": "press",
        "selector": "#m",
        "key": "Enter",
    }


def test_fill_value_may_be_empty_string_but_must_be_a_string():
    assert normalize_step({"fill": {"selector": "#m", "value": ""}})["value"] == ""
    with pytest.raises(ValueError, match="fill.value must be a string"):
        normalize_step({"fill": {"selector": "#m", "value": 5}})


def test_expect_text_keeps_every_condition_and_defaults_nth_to_zero():
    step = normalize_step({"expect_text": {"selector": ".bot", "contains": "14 days", "not_contains": "30 days"}})
    assert step["contains"] == "14 days" and step["not_contains"] == "30 days"
    assert step["nth"] == 0


def test_expect_text_nth_last_and_is_json():
    step = normalize_step({"expect_text": {"selector": ".bot", "nth": "last", "is_json": True}})
    assert step["nth"] == "last" and step["is_json"] is True


@pytest.mark.parametrize(
    "bad,message",
    [
        ("click: '#x'", "one-key mapping"),
        ({}, "one-key mapping"),
        ({"click": "#a", "fill": {}}, "one-key mapping"),
        ({"teleport": "#x"}, "unknown step action 'teleport'"),
        ({"click": ""}, "non-empty string"),
        ({"fill": {"selector": "#m"}}, "needs the keys"),
        ({"fill": {"selector": "#m", "value": "x", "extra": 1}}, "needs the keys"),
        ({"expect_text": {"selector": ".bot"}}, "at least one of"),
        ({"expect_text": {"selector": ".bot", "contains": "x", "typo": 1}}, "unknown key"),
        ({"expect_text": {"selector": ".bot", "is_json": False}}, "must be `true`"),
        ({"expect_text": {"selector": ".bot", "matches": "("}}, "not a valid regular expression"),
        ({"expect_text": {"selector": ".bot", "contains": "x", "nth": -1}}, "nth"),
        ({"expect_text": "contains 14"}, "needs a mapping"),
        ({"expect_url": {"contains": "/a", "equals": "/a"}}, "exactly one of"),
        ({"expect_count": {"selector": ".m", "count": -1}}, "non-negative"),
        ({"expect_count": {"selector": ".m"}}, "needs the keys"),
        ({"click": {"selector": "#x", "timeout_ms": 0}}, "positive integer"),
    ],
)
def test_bad_steps_are_rejected_with_a_message_naming_the_problem(bad, message):
    with pytest.raises(ValueError, match=message):
        normalize_step(bad)


def test_describe_step_reads_like_plain_english():
    assert describe_step(normalize_step({"goto": "/x"})) == "go to /x"
    assert describe_step(normalize_step({"click": "#send"})) == "click #send"
    assert describe_step(normalize_step({"fill": {"selector": "#m", "value": "hi"}})) == "fill #m with 'hi'"
    assert describe_step(normalize_step({"expect_count": {"selector": ".m", "count": 2}})) == (
        "expect 2 element(s) matching .m"
    )


def test_describe_text_assertion_uses_correct_grammar():
    step = normalize_step({"expect_text": {"selector": ".bot", "contains": "a", "not_contains": "b", "is_json": True}})
    text = describe_step(step)
    assert "contain 'a'" in text and "NOT contain 'b'" in text and "be valid JSON" in text
    assert "contains" not in text  # "to contains" was a real bug in an earlier draft


@pytest.mark.parametrize("action", ["dblclick", "hover", "check", "uncheck"])
def test_new_selector_steps_normalize(action):
    assert normalize_step({action: "#x"}) == {"action": action, "selector": "#x"}
    assert normalize_step({action: {"selector": "#x", "timeout_ms": 900}})["timeout_ms"] == 900


def test_select_option_needs_a_selector_and_a_value():
    assert normalize_step({"select_option": {"selector": "#plan", "value": "Pro tier"}}) == {
        "action": "select_option",
        "selector": "#plan",
        "value": "Pro tier",
    }
    for bad in ({"selector": "#plan"}, {"value": "x"}, {"selector": "#plan", "value": ""}, "#plan"):
        with pytest.raises(ValueError):
            normalize_step({"select_option": bad})


def test_new_steps_read_like_plain_english():
    assert describe_step(normalize_step({"hover": ".row"})) == "hover over .row"
    assert describe_step(normalize_step({"dblclick": "#a"})) == "double-click #a"
    assert describe_step(normalize_step({"check": "#a"})) == "tick #a"
    assert describe_step(normalize_step({"uncheck": "#a"})) == "untick #a"
    assert describe_step(normalize_step({"select_option": {"selector": "#p", "value": "pro"}})) == "choose 'pro' in #p"


def test_check_accessibility_bare_and_with_min_impact():
    assert normalize_step({"check_accessibility": None}) == {"action": "check_accessibility"}
    assert normalize_step({"check_accessibility": {"min_impact": "critical"}}) == {
        "action": "check_accessibility",
        "min_impact": "critical",
    }


def test_check_accessibility_rejects_bad_input():
    with pytest.raises(ValueError):
        normalize_step({"check_accessibility": {"min_impact": "catastrophic"}})
    with pytest.raises(ValueError):
        normalize_step({"check_accessibility": {"nonsense": True}})
    with pytest.raises(ValueError):
        normalize_step({"check_accessibility": "serious"})


def test_check_accessibility_reads_like_plain_english():
    assert describe_step(normalize_step({"check_accessibility": None})) == "check accessibility"
    assert describe_step(normalize_step({"check_accessibility": {"min_impact": "critical"}})) == (
        "check accessibility (min impact: critical)"
    )


# -- iframe support (`frame`) ------------------------------------------------


def test_frame_is_accepted_on_a_plain_selector_step():
    step = normalize_step({"click": {"selector": "#submit", "frame": "#payment-frame"}})
    assert step == {"action": "click", "selector": "#submit", "frame": "#payment-frame"}


def test_frame_is_accepted_on_fill():
    step = normalize_step({"fill": {"selector": "#card", "value": "4242", "frame": "#payment-frame"}})
    assert step["frame"] == "#payment-frame"


def test_frame_is_accepted_on_expect_text():
    step = normalize_step({"expect_text": {"selector": ".ok", "contains": "Paid", "frame": "#payment-frame"}})
    assert step["frame"] == "#payment-frame"


def test_frame_is_accepted_on_expect_count():
    step = normalize_step({"expect_count": {"selector": ".row", "count": 2, "frame": "#payment-frame"}})
    assert step["frame"] == "#payment-frame"


def test_a_bare_string_selector_has_no_frame():
    assert "frame" not in normalize_step({"click": "#x"})


def test_frame_must_be_a_non_empty_string():
    with pytest.raises(ValueError, match="non-empty string"):
        normalize_step({"click": {"selector": "#x", "frame": ""}})


def test_describe_step_names_the_frame():
    step = normalize_step({"click": {"selector": "#submit", "frame": "#payment-frame"}})
    assert describe_step(step) == "click #submit (in frame #payment-frame)"


def test_describe_step_omits_frame_mention_when_absent():
    assert "frame" not in describe_step(normalize_step({"click": "#submit"}))
