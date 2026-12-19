"""config/policy_rules.yaml: every number is stated, literally, in the section of the policy it cites."""
from __future__ import annotations

import re

import pytest
import yaml
from pydantic import ValidationError

from advisor.policy.rules import RULES_YAML, PolicyRules, load_rules
from common.paths import DATA

RAW = yaml.safe_load(RULES_YAML.read_text(encoding="utf-8"))
PARAMS = {k: v for k, v in RAW.items() if k != "version"}
WORDS = {1: "un", 5: "cinco", 12: "doce"}


def _section(doc: str, number: str) -> str:
    text = (DATA / "policies" / f"{doc}.md").read_text(encoding="utf-8")
    found = re.search(rf"^(#+) {re.escape(number)}\.? .*?(?=^#{{2,3}} |\Z)", text, re.M | re.S)
    assert found, f"{doc} has no section {number}"
    return found.group(0)


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", s)


def _numbers(value) -> list:
    if isinstance(value, bool):
        return []
    if isinstance(value, dict | list):
        return [n for v in (value.values() if isinstance(value, dict) else value) for n in _numbers(v)]
    return [value]


@pytest.mark.parametrize("name", PARAMS)
def test_quote_is_literal_and_states_the_number(name):
    source = PARAMS[name]["source"]
    quote = _squash(source["quote"])
    assert quote in _squash(_section(source["doc"], source["section"]))
    for n in _numbers(PARAMS[name]["value"]):
        forms = {str(n), f"{n:,}", WORDS.get(n, str(n))}
        assert any(re.search(rf"(?<![\w.,]){re.escape(f)}(?![\w]|[.,]\d)", quote) for f in forms), (name, n)


def test_rules_match_the_version_of_the_policies():
    for doc in (DATA / "policies").glob("*.md"):
        assert f"Versión {RAW['version']}." in doc.read_text(encoding="utf-8")


def test_unknown_or_missing_parameters_fail_at_load():
    with pytest.raises(ValidationError):
        PolicyRules.model_validate({**RAW, "extra": RAW["order_max_usd"]})
    with pytest.raises(ValidationError):
        PolicyRules.model_validate({k: v for k, v in RAW.items() if k != "order_max_usd"})


def test_rules_version_changes_with_any_value():
    rules = load_rules()
    other = PolicyRules.model_validate({**RAW, "order_max_usd": {**RAW["order_max_usd"], "value": 24_999}})
    assert rules.rules_version.startswith("1.0+") and rules.rules_version != other.rules_version
