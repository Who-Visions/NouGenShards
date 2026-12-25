"""First-screen checker: judges only what it has evidence for."""
import importlib.util
import json
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("market_check", ROOT / "tools" / "market_check.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

# The Yuki Android 0.2.0 sign-in screen, text and bounds as read from the emulator at 720x1600, 320 dpi.
YUKI = """<hierarchy><node bounds="[0,0][720,1600]" clickable="false">
<node content-desc="Example cosplay preview" bounds="[0,0][720,1056]" clickable="false"/>
<node text="See yourself in the cosplay first" bounds="[40,1096][680,1274]" clickable="false"/>
<node text="Add a photo, pick a character and get a preview. New accounts start with free credits." bounds="[40,1298][680,1432]" clickable="false"/>
<node bounds="[40,1456][680,1560]" clickable="true"><node text="Continue with Google" bounds="[207,1488][514,1528]" clickable="false"/></node>
</node></hierarchy>"""


def results(report):
    return {c["check"]: c["result"] for c in report["checks"]}


def screen(*items):
    return {"width": 400, "height": 800, "density": 1,
            "items": [{"kind": k, "text": t, "box": b} for k, t, b in items]}


def test_weak_android_screen_fails_for_the_right_reasons():
    got = results(mc.check(mc.read_android(YUKI, 320)))
    assert [k for k, v in got.items() if v == "fail"] == [
        "Main button says what you get", "Something to try before signing in", "Offer has a number", "Takes away a worry"]
    assert got["Main button is easy to tap"] == got["Main button is on the first screen"] == "pass"
    assert got["Picture shows the change"] == "unknown"


def test_no_score_until_someone_looks_and_unknown_is_never_counted():
    s = screen(("heading", "Hi", None), ("action", "Try it", None))
    assert mc.check(s)["score"] is None
    assert mc.check(s, seen={"range": [True, "three looks"]})["score"] is None
    report = mc.check(s, seen={"range": [True, "three looks"], "transformation": [False, "result only"]})
    assert report["total"] - report["judged"] == 4  # no layout given
    assert report["score"] == round(100 * report["passed"] / report["judged"])


def test_long_button_text_is_not_mistaken_for_value():
    got = results(mc.check(screen(("heading", "Hi", None), ("action", "Continue with Google", [0, 0, 300, 60]))))
    assert got["Main button says what you get"] == "fail"


@pytest.mark.parametrize("claims,expected", [
    ({}, "fail"),
    ({"4 free previews a month": ""}, "fail"),
    ({"5 free previews a month": "plans.py:10"}, "fail"),
    ({"4 free previews a month": "plans.py:10"}, "pass"),
])
def test_numbers_need_a_matching_source(claims, expected):
    s = screen(("heading", "One selfie", None), ("text", "4 free previews a month. No card needed.", None),
               ("action", "Try it free", None))
    got = results(mc.check(s, claims))
    assert got["Every claim has a source"] == expected
    assert got["Offer has a number"] == "pass"


def test_source_for_one_number_does_not_cover_another():
    s = screen(("text", "4 free previews and 90% off", None), ("action", "Try it", None))
    assert results(mc.check(s, {"4 free previews": "x"}))["Every claim has a source"] == "fail"


def test_offer_number_must_be_in_the_same_sentence_as_the_offer():
    s = screen(("text", "Start free. Loved by 900 people.", None), ("action", "Try it", None))
    assert results(mc.check(s))["Offer has a number"] == "fail"


def test_fake_pressure_fails_and_a_sourced_limit_passes():
    s = screen(("text", "Only 3 left", None), ("action", "Try it", None))
    assert results(mc.check(s))["No fake pressure"] == "fail"
    assert results(mc.check(s, {"Only 3 left": "stock.py:4"}))["No fake pressure"] == "pass"


def test_seen_needs_evidence_not_just_a_yes():
    s = screen(("heading", "Hi", None), ("action", "Try it", None))
    assert results(mc.check(s, seen={"range": True}))["Shows more than one outcome"] == "unknown"
    assert results(mc.check(s, seen={"range": [True, ""]}))["Shows more than one outcome"] == "unknown"
    assert results(mc.check(s, seen={"range": [True, "five thumbnails"]}))["Shows more than one outcome"] == "pass"


def test_html_reads_visible_copy_only_and_survives_unclosed_tags():
    page = mc.read_html("<head><title>T</title></head><nav><a>Home</a></nav><script>var a='<p>no</p>'</script>"
                        "<h1>Build <em>it</em></h1><ul><li>one<li>two</ul><p>a<p>b<a href=x>Try it</a>")
    assert [(i["kind"], i["text"]) for i in page["items"]] == [
        ("heading", "Build it"), ("text", "one"), ("text", "two"), ("text", "a"), ("text", "b"), ("action", "Try it")]
    assert mc.read_html("<head><title>T</title><body><h1>Hi</h1>")["items"][0]["text"] == "Hi"


def test_cli_exit_codes_and_url_scheme(tmp_path, capsys):
    dump = tmp_path / "w.xml"
    dump.write_text(YUKI, encoding="utf-8")
    assert mc.main(["check", "--android", str(dump), "--density", "320", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["judged"] == 10
    empty = tmp_path / "e.html"
    empty.write_text("<div id=root></div>", encoding="utf-8")
    assert mc.main(["check", "--html", str(empty)]) == 2
    assert mc.main(["probe"]) == 0
    with pytest.raises(SystemExit):
        mc.main(["check", "--url", "file:///etc/passwd"])


def test_without_layout_the_main_button_is_unknown_not_guessed():
    page = mc.read_html("<a href=#main>Skip to main content</a><h1>Hi</h1><a>Log in</a><a>Try it free</a>")
    got = results(mc.check(page))
    assert got["Main button says what you get"] == got["Something to try before signing in"] == "unknown"
    wall = results(mc.check(mc.read_html("<a>Skip to main content</a><h1>Hi</h1><a>Sign in</a>")))
    assert wall["Main button says what you get"] == wall["Something to try before signing in"] == "fail"


def test_step_labels_are_not_claims_but_real_numbers_are():
    assert results(mc.check(screen(("text", "01 / Streetwear", None))))["Every claim has a source"] == "pass"
    assert results(mc.check(screen(("text", "32-bit look", None))))["Every claim has a source"] == "pass"
    for claim in ("30-day trial", "Save 0.5 hours", "10 looks", "$1,200 saved"):
        assert results(mc.check(screen(("text", claim, None))))["Every claim has a source"] == "fail"


def test_android_headline_is_the_biggest_type_not_the_first_text():
    s = screen(("text", "Before", [16, 923, 98, 956]), ("text", "One selfie. Any character.", [40, 1124, 511, 1302]),
               ("text", "4 free previews a month. No card needed.", [40, 1322, 631, 1360]))
    evidence = {c["check"]: c["evidence"] for c in mc.check(s)["checks"]}["Headline is short"]
    assert "One selfie" in evidence


def test_a_source_covers_only_its_own_words_even_when_the_number_repeats():
    s = screen(("text", "4 free previews, trusted by 4 studios", None))
    report = mc.check(s, {"4 free previews": "plans.py:10"})
    assert results(report)["Every claim has a source"] == "fail"
    both = {"4 free previews": "plans.py:10", "trusted by 4 studios": "customers.md"}
    assert results(mc.check(s, both))["Every claim has a source"] == "pass"


def test_every_pressure_line_is_checked_not_just_the_first():
    s = screen(("text", "Only 3 left. Hurry, offer ends soon.", None))
    assert results(mc.check(s, {"Only 3 left": "stock.py:4"}))["No fake pressure"] == "fail"


def test_sign_up_counts_as_an_account_wall():
    s = screen(("heading", "Hi", None), ("action", "Sign up", [0, 0, 300, 60]), ("action", "Log in", [0, 70, 100, 100]))
    assert results(mc.check(s))["Something to try before signing in"] == "fail"


def page_items(html):
    return [(i["kind"], i["text"]) for i in mc.read_html(html)["items"]]


def test_buttons_named_by_value_label_or_picture_are_read():
    html = ('<input type="submit" value="Get my photo"><button aria-label="Try it free"><svg><path/></svg></button>'
            '<a href="/b"><img alt="Buy now"></a><input type="email" value="x"><a>Sign in</a>')
    assert [t for k, t in page_items(html) if k == "action"] == ["Get my photo", "Try it free", "Buy now", "Sign in"]
    got = results(mc.check(mc.read_html(html)))
    assert got["Main button says what you get"] == got["Something to try before signing in"] == "unknown"


def test_hidden_and_template_text_is_not_copy():
    html = ('<h1 hidden>Old</h1><h1>New</h1><template><p>tpl</p></template><div aria-hidden="true"><div><p>a</p></div><p>b</p></div>'
            '<div style="display: none"><p>c</p></div><img hidden alt="d"><p hidden>e<p>Seen</p>')
    assert page_items(html) == [("heading", "New"), ("text", "Seen")]


@pytest.mark.parametrize("box,expected", [([900, 100, 1200, 160], "fail"), ([-50, 100, 200, 160], "fail"),
                                          ([20, 780, 380, 840], "fail"), ([20, 700, 380, 760], "pass")])
def test_main_button_must_fit_on_every_side(box, expected):
    assert results(mc.check(screen(("action", "Try it free", box))))["Main button is on the first screen"] == expected


@pytest.mark.parametrize("bad,why", [
    ({"items": [{"kind": "text", "text": " "}]}, "no text"), ({"density": 0, "items": []}, "density"),
    ({"items": [{"kind": "link", "text": "a"}]}, "kind"), ({"items": [{"kind": "text", "text": "a", "box": [1]}]}, "box"),
    ([], "items"), ({"width": "wide", "items": []}, "width")])
def test_a_bad_hand_written_screen_gets_a_plain_message(tmp_path, bad, why):
    f = tmp_path / "s.json"
    f.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(SystemExit, match=why):
        mc.main(["check", "--screen", str(f)])


@pytest.mark.parametrize("copy, expected", [
    ("No refunds.", "fail"), ("All sales are non-refundable.", "fail"), ("We don\u2019t offer refunds.", "fail"),
    ("We do not give any refunds.", "fail"), ("Refunds are not available.", "fail"), ("You can't cancel anytime.", "fail"),
    ("Full refund within 30 days.", "pass"), ("No questions asked refund.", "pass"), ("Not happy? Get a refund.", "pass"),
    ("Refund if you are not happy.", "pass"), ("No refunds after 30 days. No credit card needed.", "pass"),
    ("No card. Cancel anytime.", "pass"), ("Refunds not available", "fail"), ("We do not process refunds", "fail"),
    ("You won't get a refund", "fail"), ("No exchanges or refunds", "fail"), ("Refunds: none", "fail"),
    ("All sales are non\u2011refundable", "fail"), ("Refunds are no longer available", "fail"),
    ("Refunds are not a problem", "pass"), ("Refunds are never questioned", "pass"), ("Never pay without a refund", "pass"),
    ("We never refuse a refund", "pass"), ("Why not get a refund?", "pass"), ("No refund fees", "pass"),
    ("Refunds: no questions asked", "pass"), ("We don't make refunds hard", "pass")])
def test_refusing_a_refund_does_not_take_away_a_worry(copy, expected):
    s = screen(("heading", "Hi", None), ("text", copy, None), ("action", "Try it", None))
    assert results(mc.check(s))["Takes away a worry"] == expected


@pytest.mark.parametrize("html", [
    "<h3>Is there a contract? No</h3><p>Cancel anytime.</p>", "<h2>Full refund</h2><p>Can't decide? Try three looks.</p>"])
def test_a_refusal_in_one_piece_of_copy_is_not_about_the_next(html):
    assert results(mc.check(mc.read_html(html + "<button>Try it</button>")))["Takes away a worry"] == "pass"


@pytest.mark.parametrize("claim, copy", [
    ("the team\u2019s 40 stores", "Used in the team's 40 stores"), ("the team's 40 stores", "Used in the team\u2019s 40 stores"),
    ("\u201cbest\u201d of 2026", 'Voted "best" of 2026')])
def test_curly_and_straight_quotes_in_a_claim_are_the_same(claim, copy):
    s = screen(("heading", copy, None), ("action", "Try it", None))
    assert results(mc.check(s, {claim: "https://example.com"}))["Every claim has a source"] == "pass"
    assert results(mc.check(s))["Every claim has a source"] == "fail"


@pytest.mark.parametrize("url", ["http://127.0.0.1:9/a b", "http://[bad", "http://127.0.0.1:port/", "http://127.0.0.1:9/caf\u00e9"])
def test_an_unusable_address_gets_a_plain_message(url):
    with pytest.raises(SystemExit, match="Could not read"):
        mc.main(["check", "--url", url])
