"""Known answers for the marketing arithmetic, and the cases that must not get an answer."""
import csv
import importlib.util
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "tools"


def load(name):
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


mn, copy = load("market_numbers"), load("market_copy")


def test_sample_size_matches_the_standard_formula():
    # Worked by hand: p 10% to 12%, 5% two-sided, 80% power.
    assert mn.sample_size(10, 20) == 3841
    assert mn.sample_size(2, 25) > mn.sample_size(2, 50)
    for bad in ((0, 20), (10, 0), (60, 80), (100, 5)):
        with pytest.raises(SystemExit):
            mn.sample_size(*bad)


@pytest.mark.parametrize("a,b,verdict", [
    ((200, 2000), (280, 2000), "B is better"), ((280, 2000), (200, 2000), "A is better"),
    ((40, 2000), (52, 2000), "not settled"), ((0, 50), (5, 50), "too early"), ((995, 1000), (900, 1000), "too early")])
def test_a_result_is_called_only_when_the_data_settles_it(a, b, verdict):
    assert mn.ab_result(a, b)["verdict"].startswith(verdict)


def test_difference_interval_matches_newcombe():
    # Newcombe 1998, method 10, example 56/70 against 48/80: 0.0524 to 0.3339.
    low, high = mn.ab_result((48, 80), (56, 70))["likely_range_points"]
    assert (round(low, 2), round(high, 2)) == (5.24, 33.39)


def test_unit_numbers_and_the_cost_of_free_users():
    out = mn.unit(price=10, cost=2, churn=10, spend=100, customers=10, free_cost=0.2, convert=4)
    assert out["keeps_per_month"] == 8 and out["break_even_return_on_ads"] == 1.25
    assert out["free_plan_per_customer"] == pytest.approx(5) and out["cost_to_get_one"] == pytest.approx(15)
    assert out["lifetime_keeps"] == 80 and out["verdict"] == "pays back"
    assert mn.unit(10, 2, churn=50, spend=1000, customers=10)["verdict"].startswith("never pays back")
    assert "loses money" in mn.unit(5, 6)["verdict"]
    assert "verdict" not in mn.unit(10, 2)
    for bad in ({"spend": 5}, {"free_cost": 1}, {"churn": 0}, {"spend": 1, "customers": 0}, {"free_cost": 1, "convert": 0}):
        with pytest.raises(SystemExit):
            mn.unit(10, 2, **bad)


def log(named, prompts=20, engine="a", source="other.example", start=0):
    return [{"engine": engine, "prompt_id": f"P{n}", "sources_cited": source,
             "brands_mentioned": "Rival;Yuki" if n < named else "Rival"} for n in range(start, prompts)]


def test_answer_rates_count_links_spellings_and_missing_data():
    rows = [{"engine": "a", "prompt_id": "1", "brands_mentioned": "Yuki; Yuki Lab;Rival",
             "sources_cited": "https://www.yuki.example/page;notyuki.example;art.yuki.example"},
            {"engine": "a", "prompt_id": "2", "brands_mentioned": "", "sources_cited": ""}]
    rates = mn.answers(rows, ["yuki", "Yuki Lab"], ["yuki.example"])["rates"]
    assert rates["Answers that name us"]["percent"] == 50 and rates["Our share of names"]["percent"] == 50
    assert rates["Our share of sources"]["percent"] == pytest.approx(200 / 3)
    assert rates["Our share of names"]["likely_range"].startswith("unknown")
    assert mn.answers(rows[1:], ["yuki"], [])["rates"]["Our share of names"]["percent"] is None
    low, high = mn.answers(log(9, 30), ["yuki"], [])["rates"]["Answers that name us"]["likely_range"]
    assert low < 20 and high > 40  # 9 of 30 is 30 percent, but a small sample leaves it wide open


def test_answer_changes_need_enough_matching_prompts():
    def verdict(now, then):
        return mn.answers(now, ["yuki"], [], then)["rates"]["Answers that name us"]["verdict"]
    assert verdict(log(16), log(4)) == "up" and verdict(log(4), log(16)) == "down"
    assert verdict(log(5), log(4)) == "could be chance"
    assert verdict(log(9, 9), log(0, 9)).startswith("too few prompts")
    # A new engine that always names us must not look like progress.
    out = mn.answers(log(4) + log(20, engine="b"), ["yuki"], [], log(4))
    assert out["left_out_pairs"] == 20 and out["rates"]["Answers that name us"]["change_points"] == 0


def test_gaps_count_only_live_assets_people_can_open(tmp_path, capsys):
    f = tmp_path / "assets.csv"
    with open(f, "w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows([["name", "audience", "stage", "status", "link"], ["Reel", "Cosplayer", "try", "live", "u"],
                                      ["Page", "cosplayer", "pay", "live", ""], ["Mail", "teacher", "pay", "draft", ""]])
    out = mn.gaps(mn.read_csv(str(f), ("name", "audience", "stage", "status", "link")), ["cosplayer"], ["try", "pay"])
    assert out == {"covered": 1, "of": 2, "missing": ["cosplayer / pay"], "live_without_link": ["Page"], "outside_the_plan": ["Mail"]}
    assert mn.main(["gaps", "--assets", str(f), "--audiences", "cosplayer", "--stages", "try,pay"]) == 0
    assert "missing: cosplayer / pay" in capsys.readouterr().out


def test_bad_files_and_flags_get_plain_messages(tmp_path):
    f = tmp_path / "a.csv"
    f.write_text("engine,prompt_id\nx,1\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="missing the columns"):
        mn.main(["answers", "--log", str(f), "--brand", "x"])
    for argv in (["abresult", "--a", "5", "--b", "1/2"], ["abresult", "--a", "9/2", "--b", "1/2"],
                 ["unit", "--price", "nan"], ["abtest", "--rate", "2", "--lift", "20", "--daily", "0"]):
        with pytest.raises(SystemExit):
            mn.main(argv)


def test_copy_flags_claims_pressure_and_filler_but_not_marks_or_links():
    text = ("# 1 idea\n1. Try 4 free previews a month\n- See [it](https://a.example/2024)\n```\n99% off\n```\n"
            "Research shows it\u2019s the best.\nHurry! Look no further.\n")
    found = copy.lint(text, {"4 free previews": "plans.py:10"})
    assert [(f["level"], f["where"], f["text"].lower()) for f in found] == [
        ("FIX", "line 1", "1"), ("FIX", "line 7", "best"), ("FIX", "line 7", "research shows"),
        ("FIX", "line 8", "hurry"), ("LOOK", "line 8", "look no further")]


def test_platform_limits_count_the_way_each_platform_does():
    assert copy.fit({"headlines": ["a" * 30, "\u732b" * 15]}, "google-ad") == []
    assert [f["where"] for f in copy.fit({"headlines": ["a" * 31, "\u732b" * 16]}, "google-ad")] == ["headlines 1", "headlines 2"]
    assert copy.fit({"title": "\u732b" * 30}, "play-store") == []
    assert copy.fit({"post": "a" * 256 + " https://a.example/" + "b" * 90}, "x") == []
    assert len(copy.fit({"post": "a" * 257 + " https://a.example/"}, "x")) == 1
    for bad in ({}, [], {"nope": "a"}, {"title": ""}, {"title": []}, {"title": 5}):
        with pytest.raises(SystemExit):
            copy.fit(bad, "play-store")


def test_copy_command_reports_and_fails_on_a_fix(tmp_path, capsys):
    f = tmp_path / "listing.json"
    f.write_text('{"title": "The best cosplay maker", "short": "Seamless cosplay"}', encoding="utf-8")
    assert copy.main([str(f), "--as", "play-store"]) == 1
    assert "1 to fix, 1 to look at" in capsys.readouterr().out
    f.write_text("{", encoding="utf-8")
    with pytest.raises(SystemExit, match="Could not read"):
        copy.main([str(f), "--as", "play-store"])
