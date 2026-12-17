"""Cairn 风格 contracts / output_parser / prompting 测试。"""

from __future__ import annotations

import json

import pytest

from arena.dispatcher.contracts import (
    parse_json_output,
    validate_bootstrap_conclude_payload,
    validate_bootstrap_execute_payload,
    validate_explore_payload,
    validate_reason_payload,
)
from arena.dispatcher.output_parser import extract_json_object
from arena.dispatcher.prompting import (
    format_fact_ids,
    format_hints,
    format_json_block,
    format_open_intents,
    load_prompt,
    render_prompt,
)


def test_extract_json_object_variants() -> None:
    assert extract_json_object('prefix {"a": 1} suffix') == {"a": 1}
    assert extract_json_object('```json\n{"b": 2}\n```') == {"b": 2}
    assert extract_json_object('```\n{"c": 3}\n```') == {"c": 3}
    assert extract_json_object('noise {"d": {"e": 4}}') == {"d": {"e": 4}}
    with pytest.raises(ValueError):
        extract_json_object("no json here")
    with pytest.raises(ValueError):
        extract_json_object("[1, 2]")


def test_parse_json_output_delegates() -> None:
    assert parse_json_output('x {"ok": true}') == {"ok": True}


def test_validate_reason_payload_paths() -> None:
    assert validate_reason_payload({"accepted": False, "reason": "x"}, True, 2) == ("rejected", None)
    assert validate_reason_payload({"accepted": True, "data": {}}, False, 2) == ("noop", None)
    assert validate_reason_payload(
        {"accepted": True, "data": {"complete": {"from": ["f1"], "description": "done"}}}, True, 2
    ) == ("complete", {"from": ["f1"], "description": "done"})
    intent = {"from": ["f1"], "description": "try"}
    assert validate_reason_payload({"accepted": True, "data": {"intent": intent}}, True, 2) == ("intents", [intent])
    two = [intent, {"from": ["f2"], "description": "try2"}, {"from": ["f3"], "description": "try3"}]
    result = validate_reason_payload({"accepted": True, "data": {"intents": two}}, True, 2)
    assert result == ("intents", two[:2])
    assert validate_reason_payload({"accepted": True, "data": {"intents": []}}, False, 2) == ("noop", None)
    # bare (unwrapped) payloads accepted for backward compatibility
    assert validate_reason_payload({"complete": {"from": ["f1"], "description": "d"}}, True, 2)[0] == "complete"
    assert validate_reason_payload({"intents": [intent]}, True, 2)[0] == "intents"
    assert validate_reason_payload({"intent": intent}, True, 2)[0] == "intents"
    for bad, open_empty in (
        ({"accepted": True, "data": []}, True),
        ({"accepted": True, "data": {"complete": {"from": ["f1"]}}}, True),
        ({"accepted": True, "data": {"complete": "", "intents": []}}, True),
        ({"accepted": True, "data": {"complete": {"from": ["f1"], "description": "d"}, "intents": [intent]}}, True),
        ({"accepted": True, "data": {"intents": "no"}}, True),
        ({"accepted": True, "data": {"intents": [{"description": "x"}]}}, True),
        ({"accepted": True, "data": {"intents": []}}, True),
        ({"accepted": True, "data": {}}, True),
        ({"foo": 1}, True),
    ):
        with pytest.raises(ValueError):
            validate_reason_payload(bad, open_empty, 2)


def test_validate_bootstrap_execute_payload_paths() -> None:
    good = {"accepted": True, "data": {"fact": {"description": " f "}, "complete": {"description": " c "}}}
    assert validate_bootstrap_execute_payload(good) == (
        "complete",
        {"fact_description": "f", "complete_description": "c"},
    )
    assert validate_bootstrap_execute_payload({"accepted": False}) == ("rejected", None)
    bare = {"fact": {"description": "f"}, "complete": {"description": "c"}}
    assert validate_bootstrap_execute_payload(bare)[0] == "complete"
    for bad in (
        {"accepted": True, "data": {"fact": {"description": "f"}}},
        {"accepted": True, "data": {"fact": {}, "complete": {"description": "c"}}},
        {"accepted": True, "data": {"fact": {"description": " "}, "complete": {"description": "c"}}},
        {"accepted": True, "data": {"fact": {"description": "f"}, "complete": {}}},
        {"accepted": True, "data": {"fact": {"description": "f"}, "complete": {"description": ""}}},
        {"accepted": True, "data": []},
        {"x": 1},
    ):
        with pytest.raises(ValueError):
            validate_bootstrap_execute_payload(bad)


def test_validate_bootstrap_conclude_payload_paths() -> None:
    assert validate_bootstrap_conclude_payload({"accepted": True, "data": {"fact": {"description": " f "}}}) == (
        "fact",
        "f",
    )
    assert validate_bootstrap_conclude_payload({"accepted": False}) == ("rejected", None)
    assert validate_bootstrap_conclude_payload({"fact": {"description": "f"}})[0] == "fact"
    for bad in (
        {"accepted": True, "data": {"fact": {"description": "f"}, "extra": 1}},
        {"accepted": True, "data": {"complete": {"description": "c"}}},
        {"accepted": True, "data": {"fact": {"description": ""}}},
        {"accepted": True, "data": []},
        {"foo": 1},
    ):
        with pytest.raises(ValueError):
            validate_bootstrap_conclude_payload(bad)


def test_validate_explore_payload_paths() -> None:
    assert validate_explore_payload({"accepted": True, "data": {"description": " d "}}) == ("fact", "d")
    assert validate_explore_payload({"accepted": False}) == ("rejected", None)
    assert validate_explore_payload({"description": "d"}) == ("fact", "d")
    for bad in (
        {"accepted": True, "data": {"description": ""}},
        {"accepted": True, "data": []},
        {"foo": 1},
    ):
        with pytest.raises(ValueError):
            validate_explore_payload(bad)


def test_prompting_templates_and_formatting() -> None:
    templates = {
        "bootstrap.md": ("{origin}", "{goal}", "{hints}"),
        "bootstrap_conclude.md": ("{origin}", "{goal}", "{hints}"),
        "explore.md": ("{graph_yaml}", "{intent_id}", "{intent_description}"),
        "explore_conclude.md": ("{graph_yaml}", "{intent_id}", "{intent_description}"),
        "reason.md": ("{graph_yaml}", "{fact_ids}", "{open_intents}", "{max_intents}"),
    }
    for name, tokens in templates.items():
        text = load_prompt("default", name)
        for token in tokens:
            assert token in text
    rendered = render_prompt(load_prompt("default", "reason.md"), {"graph_yaml": "G", "max_intents": "2"})
    assert "G" in rendered
    assert format_fact_ids(["f001"]) == format_json_block(["f001"])
    assert format_open_intents([{"id": "i1"}]) == format_json_block([{"id": "i1"}])
    assert format_hints([{"content": "h"}]) == format_json_block([{"content": "h"}])
    assert json.loads(format_hints([])) == []
