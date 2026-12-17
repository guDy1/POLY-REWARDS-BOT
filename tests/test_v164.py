"""v1.64: box-office markets are on the built-in avoid list, also for a saved untouched Rules list."""
import json

import control_panel as cp
from rewards_bot import config as config_mod
from rewards_bot import scanner


def test_box_office_is_avoided():
    for q in ["Will The Hunger Games: Sunrise on the Reaping 5th weekend box office be above $10M?",
              "Zero A.D. 2nd weekend box office over $7.5M?", "Opening weekend gross above $50m?"]:
        assert scanner.AVOID.search(q.lower()), q
    assert not scanner.AVOID.search("will anthropic have the best ai model at the end of 2026?")


def test_saved_old_default_list_gets_the_new_terms(tmp_path):
    old = [t for t in scanner.AVOID_TERMS if t not in scanner.ADDED_TERMS["AVOID_TERMS"]]
    (tmp_path / "rules.json").write_text(json.dumps({"AVOID_TERMS": {"on": True, "value": "\n".join(old)}}))
    rules = cp.load_rules(str(tmp_path))
    assert "box[- ]office" in rules["AVOID_TERMS"]["value"]
    assert cp.rules_env(rules)["AVOID_TERMS"] == ""          # = the bot's built-in list


def test_hand_edited_list_is_kept(tmp_path):
    (tmp_path / "rules.json").write_text(json.dumps({"AVOID_TERMS": {"on": True, "value": "weather\nfoo"}}))
    rules = cp.load_rules(str(tmp_path))
    assert rules["AVOID_TERMS"]["value"] == "weather\nfoo"
    assert cp.rules_env(rules)["AVOID_TERMS"] == "weather;;foo"
