"""Parsing and validating the steps of a declared UI case.

A step in YAML is a one-key mapping, the key naming the action:

    - goto: /chat
    - fill: { selector: "#message", value: "What is your refund policy?" }
    - click: "#send"
    - expect_text: { selector: ".bot", contains: "14 days" }

`normalize_step` turns each into {"action": ..., <args>} and raises
ValueError with a message naming exactly what's wrong, so a typo is caught by
`qa lint` instead of halfway through a run. Nothing here touches a browser.

Any selector-bearing step (everything except `goto`, `expect_url`,
`check_accessibility`) can add `frame: "<iframe selector>"` alongside its
`selector` to reach into an iframe -- e.g.
`fill: { frame: "#payment-frame", selector: "#card-number", value: "..." }`.
Resolved via Playwright's own `page.frame_locator()`, not a new mechanism.

Assertions on text are about PROPERTIES (contains / not_contains / matches /
not_matches / equals / is_json), not exact wording, because the text an AI
product produces legitimately varies.
"""

from __future__ import annotations

import re
from typing import Any

TEXT_CONDITIONS = ("equals", "contains", "not_contains", "matches", "not_matches", "is_json")
URL_CONDITIONS = ("equals", "contains", "matches")

_SELECTOR_ONLY = (
    "click",
    "dblclick",
    "hover",
    "check",
    "uncheck",
    "wait_for",
    "expect_visible",
    "expect_hidden",
)
ACTIONS = (
    "goto", "fill", "press", "select_option", "expect_text", "expect_url", "expect_count", "check_accessibility"
) + _SELECTOR_ONLY

_A11Y_IMPACTS = ("minor", "moderate", "serious", "critical")

_SELECTOR_ONLY_VERBS = {
    "click": "click",
    "dblclick": "double-click",
    "hover": "hover over",
    "check": "tick",
    "uncheck": "untick",
    "wait_for": "wait for",
    "expect_visible": "expect visible",
    "expect_hidden": "expect hidden",
}


def _require_str(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{what} must be a non-empty string, got {value!r}")
    return value


def _check_regex(pattern: Any, what: str) -> str:
    _require_str(pattern, what)
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"{what} is not a valid regular expression: {exc}") from exc
    return pattern


def _selector_arg(action: str, arg: Any) -> dict[str, Any]:
    if isinstance(arg, dict):
        unknown = set(arg) - {"selector", "timeout_ms", "frame"}
        if unknown:
            raise ValueError(f"{action}: unknown key(s) {sorted(unknown)}")
        out = {"selector": _require_str(arg.get("selector"), f"{action}.selector")}
        if "timeout_ms" in arg:
            out["timeout_ms"] = _positive_int(arg["timeout_ms"], f"{action}.timeout_ms")
        if "frame" in arg:
            out["frame"] = _require_str(arg["frame"], f"{action}.frame")
        return out
    return {"selector": _require_str(arg, f"{action} selector")}


def _positive_int(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{what} must be a positive integer, got {value!r}")
    return value


def _normalize_expect_text(arg: Any) -> dict[str, Any]:
    if not isinstance(arg, dict):
        raise ValueError("expect_text needs a mapping with a selector and at least one condition")
    allowed = {"selector", "nth", "timeout_ms", "frame", *TEXT_CONDITIONS}
    unknown = set(arg) - allowed
    if unknown:
        raise ValueError(f"expect_text: unknown key(s) {sorted(unknown)}")
    out: dict[str, Any] = {"selector": _require_str(arg.get("selector"), "expect_text.selector")}
    if "frame" in arg:
        out["frame"] = _require_str(arg["frame"], "expect_text.frame")

    conditions = [c for c in TEXT_CONDITIONS if c in arg]
    if not conditions:
        raise ValueError(f"expect_text needs at least one of {list(TEXT_CONDITIONS)}")
    for cond in conditions:
        if cond == "is_json":
            if arg[cond] is not True:
                raise ValueError("expect_text.is_json must be `true` (omit it to not check JSON)")
            out[cond] = True
        elif cond in ("matches", "not_matches"):
            out[cond] = _check_regex(arg[cond], f"expect_text.{cond}")
        else:
            if not isinstance(arg[cond], str):
                raise ValueError(f"expect_text.{cond} must be a string, got {arg[cond]!r}")
            out[cond] = arg[cond]

    nth = arg.get("nth", 0)
    if nth != "last" and (isinstance(nth, bool) or not isinstance(nth, int) or nth < 0):
        raise ValueError("expect_text.nth must be a non-negative integer or 'last'")
    out["nth"] = nth
    if "timeout_ms" in arg:
        out["timeout_ms"] = _positive_int(arg["timeout_ms"], "expect_text.timeout_ms")
    return out


def _normalize_expect_url(arg: Any) -> dict[str, Any]:
    if not isinstance(arg, dict) or len([c for c in URL_CONDITIONS if c in arg]) != 1 or len(arg) != 1:
        raise ValueError(f"expect_url needs exactly one of {list(URL_CONDITIONS)}")
    ((cond, value),) = arg.items()
    return {cond: _check_regex(value, "expect_url.matches") if cond == "matches" else _require_str(value, f"expect_url.{cond}")}


def _normalize_check_accessibility(arg: Any) -> dict[str, Any]:
    """`- check_accessibility` (bare) or `- check_accessibility: { min_impact: critical }`.
    No selector: it runs axe-core against the page exactly as it stands at
    this point in the case -- after a modal opened, after a reply streamed
    in, wherever this step sits -- not just at initial page load."""
    if arg is None:
        return {}
    if not isinstance(arg, dict):
        raise ValueError("check_accessibility takes no value, or a mapping with 'min_impact'")
    unknown = set(arg) - {"min_impact"}
    if unknown:
        raise ValueError(f"check_accessibility: unknown key(s) {sorted(unknown)}")
    if "min_impact" not in arg:
        return {}
    if arg["min_impact"] not in _A11Y_IMPACTS:
        raise ValueError(f"check_accessibility.min_impact must be one of {list(_A11Y_IMPACTS)}")
    return {"min_impact": arg["min_impact"]}


def normalize_step(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or len(raw) != 1:
        raise ValueError(
            f"each step must be a one-key mapping like `- click: \"#send\"`, got {raw!r}"
        )
    ((action, arg),) = raw.items()
    if action not in ACTIONS:
        raise ValueError(f"unknown step action {action!r}; expected one of {list(ACTIONS)}")

    if action == "goto":
        return {"action": "goto", "path": _require_str(arg, "goto path")}
    if action in _SELECTOR_ONLY:
        return {"action": action, **_selector_arg(action, arg)}
    if action in ("fill", "press", "select_option"):
        needed = ("selector", "key") if action == "press" else ("selector", "value")
        allowed = set(needed) | {"frame"}
        if not isinstance(arg, dict) or not set(needed) <= set(arg) or set(arg) - allowed:
            raise ValueError(f"{action} needs the keys {list(needed)} (and optionally 'frame')")
        out = {"action": action, "selector": _require_str(arg["selector"], f"{action}.selector")}
        field = needed[1]
        if field == "value":
            if action == "select_option":
                # Matches an <option> by its value OR its visible label.
                out["value"] = _require_str(arg["value"], "select_option.value")
            elif not isinstance(arg["value"], str):
                raise ValueError(f"fill.value must be a string, got {arg['value']!r}")
            else:
                out["value"] = arg["value"]
        else:
            out["key"] = _require_str(arg["key"], "press.key")
        if "frame" in arg:
            out["frame"] = _require_str(arg["frame"], f"{action}.frame")
        return out
    if action == "expect_text":
        return {"action": action, **_normalize_expect_text(arg)}
    if action == "expect_url":
        return {"action": action, **_normalize_expect_url(arg)}
    if action == "check_accessibility":
        return {"action": action, **_normalize_check_accessibility(arg)}
    # expect_count
    allowed = {"selector", "count", "frame"}
    if not isinstance(arg, dict) or {"selector", "count"} - set(arg) or set(arg) - allowed:
        raise ValueError("expect_count needs the keys ['selector', 'count'] (and optionally 'frame')")
    count = arg["count"]
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError("expect_count.count must be a non-negative integer")
    out = {"action": action, "selector": _require_str(arg["selector"], "expect_count.selector"), "count": count}
    if "frame" in arg:
        out["frame"] = _require_str(arg["frame"], "expect_count.frame")
    return out


def describe_step(step: dict[str, Any]) -> str:
    """One-line human description, for reports and failure messages."""
    action = step["action"]
    if action == "goto":
        return f"go to {step['path']}"
    if action == "fill":
        return f"fill {step['selector']} with {step['value']!r}" + _frame_suffix(step)
    if action == "press":
        return f"press {step['key']} in {step['selector']}" + _frame_suffix(step)
    if action == "select_option":
        return f"choose {step['value']!r} in {step['selector']}" + _frame_suffix(step)
    if action in _SELECTOR_ONLY:
        return f"{_SELECTOR_ONLY_VERBS[action]} {step['selector']}" + _frame_suffix(step)
    if action == "expect_count":
        return f"expect {step['count']} element(s) matching {step['selector']}" + _frame_suffix(step)
    if action == "check_accessibility":
        impact = step.get("min_impact")
        return f"check accessibility (min impact: {impact})" if impact else "check accessibility"
    if action == "expect_url":
        cond = next(c for c in URL_CONDITIONS if c in step)
        return f"expect url {cond.replace('_', ' ')} {step[cond]!r}"
    verbs = {
        "equals": "equal",
        "contains": "contain",
        "not_contains": "NOT contain",
        "matches": "match",
        "not_matches": "NOT match",
    }
    conds = " and ".join(
        "be valid JSON" if c == "is_json" else f"{verbs[c]} {step[c]!r}" for c in TEXT_CONDITIONS if c in step
    )
    return f"expect text of {step['selector']} to {conds}" + _frame_suffix(step)


def _frame_suffix(step: dict[str, Any]) -> str:
    frame = step.get("frame")
    return f" (in frame {frame})" if frame else ""
