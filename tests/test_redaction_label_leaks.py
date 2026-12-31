"""Credential values that used to survive ``redact_content`` under a clear label.

One test per rule (R1-R10). Values are generated, never real. The older fixture
pads values with one repeated letter, which cannot show a value being cut in
half, so these use mixed characters and check that no piece is left.
"""

import json
import random
import shutil
import string
import subprocess
import time
from pathlib import Path

import pytest

from nougen_shards.brain_scan.redaction import redact_content

ALNUM = string.ascii_letters + string.digits
SYMBOLS = "!@#$%^*?&:,;|"
NAMES = ["password", "DB_PASSWORD", "api_key", "x-api-key", "apiKey", "client_secret",
         "NGS_NODE_TOKEN", "accessToken", "private_key", "secretKey", "OPENAI_API_KEY_BACKUP"]
ENV_NAMES = ["PASSWORD", "DB_PASSWORD", "NGS_NODE_TOKEN", "SOME_SECRET_KEY", "api_key", "x-api-key"]
ROOT = Path(__file__).resolve().parents[1]


def _value(rng, chars, low=8, high=40):
    """Starts with a letter so a value never reads as a reference or a link."""
    return rng.choice(ALNUM) + "".join(rng.choice(chars) for _ in range(rng.randint(low, high) - 1))


def _left(value, out, size=5):
    return [value[i:i + size] for i in range(len(value) - size + 1) if value[i:i + size] in out]


def _cases(seed, count=400):
    rng = random.Random(seed)
    for _ in range(count):
        yield rng


def test_r1_named_value_in_json_or_dict_is_gone():
    for rng in _cases(1):
        name, value = rng.choice(NAMES), _value(rng, ALNUM + SYMBOLS + "\"'\\ ,;(){}")
        for text in (json.dumps({name: value}), json.dumps({name: value}, separators=(",", ":")),
                     repr({name: value})):
            assert not _left(value, redact_content(text)), text


def test_r1_value_cut_off_before_its_closing_quote_is_gone():
    for rng in _cases(2):
        value = _value(rng, ALNUM + SYMBOLS)
        text = json.dumps({rng.choice(NAMES): value})[:-2]
        assert not _left(value, redact_content(text)), text


def test_r1_accented_key_name():
    assert redact_content('{"cl\u00e9_token": "aB3dE5gH!x"}') == '{"cl\u00e9_token": "<REDACTED_SECRET>"}'


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_r2_named_value_in_json_inside_a_json_string_is_gone(depth):
    for rng in _cases(3):
        value = _value(rng, ALNUM + SYMBOLS + "\"'\\ ")
        inner = json.dumps({rng.choice(NAMES): value, "user": "mel"})
        for _ in range(depth):
            inner = json.dumps({"content": inner})
        out = redact_content(inner)
        assert not _left(value, out), inner
        for _ in range(depth):
            out = json.loads(out)["content"]
        assert json.loads(out)["user"] == "mel"


@pytest.mark.parametrize("ending", ["\\", "\\\\", '"', '\\"', "'"])
def test_r3_nested_value_ending_in_an_escape_keeps_its_neighbours(ending):
    for fields in ({"password": "abcdefgh" + ending, "user": "mel"}, {"user": "mel", "password": "abcdefgh" + ending}):
        out = redact_content(json.dumps({"content": json.dumps(fields)}))
        assert json.loads(json.loads(out)["content"]) == {**fields, "password": "<REDACTED_SECRET>"}


def test_r3_json_still_parses_and_only_the_value_changes():
    for rng in _cases(4):
        name = rng.choice(NAMES)
        value = _value(rng, ALNUM + SYMBOLS + "\"\\ ")
        before = {"user": "mel", name: value, "host": "db.example.com", "port": 5432}
        assert json.loads(redact_content(json.dumps(before))) == {**before, name: "<REDACTED_SECRET>"}


def test_r4_named_value_with_symbols_is_gone():
    for rng in _cases(5):
        name, value = rng.choice(ENV_NAMES), _value(rng, ALNUM + SYMBOLS)
        for text in (f"{name}={value}", f"{name}: {value}", f'{name}="{value}"', f"{name}='{value}' next"):
            out = redact_content(text)
            assert not _left(value, out), text
            assert out.startswith(name)
        assert redact_content(f"{name}='{value}' next").endswith(" next")


def test_r4_value_that_starts_with_symbols_is_gone():
    for value in ("**aB3dE5gH7jK9", "!!aB3dE5gH7jK9", "**aB3dE5gH**jK9", "$aB3!dE5gH7jK9", "$4aB3dE5gH7jK9"):
        out = redact_content(f"PASSWORD={value}")
        assert out == "PASSWORD=<REDACTED_SECRET>", value


def test_r4_quoted_value_with_spaces_is_gone():
    assert redact_content('PASSWORD="aB3!dE5gH7 jK9mN2pQ" next') == 'PASSWORD="<REDACTED_SECRET>" next'


def test_r4_next_setting_on_the_line_survives():
    out = redact_content("Password=aB3,dE5!gH7jK9;Server=db.example.com;User=mel")
    assert out == "Password=<REDACTED_SECRET>;Server=db.example.com;User=mel"


def test_r5_bracketed_url_parameter_survives():
    out = redact_content("https://x.test/?api_key=abcdefgh12345678&filter[name]=bob&a%5Bb%5D=1")
    assert out == "https://x.test/?api_key=<REDACTED_SECRET>&filter[name]=bob&a%5Bb%5D=1"


@pytest.mark.parametrize("value", [
    "aB3!xY9z,Q7wE2rT5", "aB3!x,Q7wE2rT5", "aB3!xY9z:Q7wE2rT5", "$aB3,dE5gH7!jK9",
    "aB3dE5gH\\jK9mN2pQ", "aB3!\\dE5gH7jK9", "**aB3**,dE5gH7jK9",
])
def test_r4_value_before_another_setting_is_gone(value):
    assert redact_content(f"-e PASSWORD={value} -e HOST=db") == "-e PASSWORD=<REDACTED_SECRET> -e HOST=db"


def test_r4_only_the_value_goes_when_a_json_newline_follows():
    text = json.dumps({"log": "PASSWORD=aB3!dE5gH7\nready to serve"})
    assert json.loads(redact_content(text)) == {"log": "PASSWORD=<REDACTED_SECRET>\nready to serve"}


@pytest.mark.parametrize("data", [
    ["Enter password:", 12345678, "x"],
    ["Enter password:", "a longer second entry"],
    {"note": "password: 'tis a secret", "other": "it's"},
    {"c": json.dumps({"note": "password: 'tis a secret", "other": "it's"})},
])
@pytest.mark.parametrize("separators", [(", ", ": "), (",", ":")])
def test_r3_prose_ending_in_a_label_does_not_break_json(data, separators):
    text = json.dumps(data, separators=separators)
    assert redact_content(text) == text


def test_r5_dollar_url_parameter_survives():
    out = redact_content("https://x.test/?api_key=abcdefgh12345678&$filter=name")
    assert out == "https://x.test/?api_key=<REDACTED_SECRET>&$filter=name"


def test_r5_the_next_url_parameter_survives():
    out = redact_content("https://x.test/v1?api_key=" + "aB3$dE5g" * 3 + "&page=2&sort=name")
    assert out == "https://x.test/v1?api_key=<REDACTED_SECRET>&page=2&sort=name"


def test_r6_gitlab_token_of_any_length_is_gone():
    for rng in _cases(6):
        body = "".join(rng.choice(ALNUM + "_-") for _ in range(rng.randint(20, 60)))
        tail = rng.choice(["", ".01." + "".join(rng.choice(ALNUM) for _ in range(9))])
        assert redact_content(f"use {'gl' + 'pat-'}{body}{tail} now") == "use <REDACTED_GITLAB_TOKEN> now"


@pytest.mark.parametrize("text", [
    '{"tokenizer": "cl100k_base", "max_tokens": 4096}',
    '{"key": "src/nougen_shards/core.py"}',
    '{"token_url": "https://example.com/oauth/token"}',
    '{"password": "short"}',
    '{"password": ""}, {"user": "someone-else"}',
    '{"password": null, "description": "long enough to notice"}',
    '{"token": "$NGS_NODE_TOKEN"}',
    '{"token": "${NGS_NODE_TOKEN}"}',
    '{"tokens": "tokens.css"}',
    '{"secret_key_path": "/run/secrets/key"}',
    '{"secret-key-name": "main signing key"}',
    '{"token_budget_unit": "engine tokens (chars/4 estimate)"}',
    '{"token_measurement": "unavailable"}',
    "token_usage:fleet:YTD:2026",
    "TOKEN_URL=https://example.com/oauth?x=1",
    "PASSWORD=$DB_PASSWORD",
    'PASSWORD="$DB_PASSWORD"',
    "PASSWORD=${DB_PASSWORD}",
    "PASSWORD=$env:DB_PASSWORD",
    'PASSWORD="$env:DB_PASSWORD"',
    "$token = $response.access_token",
    "TOKEN=$(cat file)",
    "the token: **important** note",
])
def test_r7_ordinary_text_is_not_newly_hidden(text):
    assert redact_content(text) == text


@pytest.mark.parametrize("value,label", [
    ("AI" + "za" + "K" * 35, "GOOGLE_KEY"),
    ("gl" + "pat-" + "K" * 26, "GITLAB_TOKEN"),
    ("sk" + "_live_" + "K" * 24, "STRIPE_KEY"),
    ("npm" + "_" + "K" * 36, "NPM_TOKEN"),
    ("v1" + ".0-" + "K" * 24 + "-" + "K" * 40, "CLOUDFLARE_TOKEN"),
])
def test_r7_a_provider_label_inside_json_is_kept(value, label):
    assert redact_content(json.dumps({"api_key": value})) == '{"api_key": "<REDACTED_%s>"}' % label


def _mixed(seed, count=300):
    for rng in _cases(seed, count):
        name, value = rng.choice(NAMES + ENV_NAMES), _value(rng, ALNUM + SYMBOLS)
        inner = json.dumps({name: value, "n": 1})
        yield rng.choice([inner, repr({name: value}), json.dumps({"c": inner}), f"{name}={value} x",
                          f'{name}="{value}"', "gl" + "pat-" + "aB3_" * rng.randint(5, 12),
                          json.dumps({name: "gl" + "pat-" + "aB3_" * rng.randint(5, 12)})])


def test_r8_redacting_twice_changes_nothing():
    for text in _mixed(8):
        once = redact_content(text)
        assert redact_content(once) == once


@pytest.mark.parametrize("unit", ["\\", "token", '\\"token\\":', "token=", '"', "token=a&b="])
def test_r10_hostile_text_does_not_get_slow(unit):
    """Quadratic matching on 8,000 characters took over half a second per rule set."""
    text = unit * (8000 // len(unit))
    fastest = min(_seconds(text) for _ in range(3))
    assert fastest < 2, f"{fastest:.2f}s for {unit!r}"


def _seconds(text):
    start = time.perf_counter()
    redact_content(text)
    return time.perf_counter() - start


def test_r9_typescript_half_gives_the_same_result(tmp_path):
    source = ROOT / "ts/src/nougen_shards/brain_scan/redaction.ts"
    node = shutil.which("node")
    if not node or not source.exists():
        pytest.skip("needs node and the TypeScript half")
    probe = subprocess.run([node, "-p", "process.features.typescript || ''"], capture_output=True, text=True, check=False)
    if not probe.stdout.strip():
        pytest.skip("this node cannot run TypeScript directly")
    texts = [*_mixed(9), '{"cl\u00e9_token": "aB3dE5gH!x"}', "cl\u00e9_token=aB3!dE5gH7x"]
    (tmp_path / "in.json").write_text(json.dumps(texts), encoding="utf-8")
    script = tmp_path / "run.mjs"
    script.write_text(
        "import { readFileSync } from 'node:fs'\n"
        f"const {{ redact_content }} = await import({json.dumps(source.as_uri())})\n"
        "const rows = JSON.parse(readFileSync(process.argv[2], 'utf8'))\n"
        "process.stdout.write(JSON.stringify(rows.map(t => redact_content(t))))\n", encoding="utf-8")
    done = subprocess.run([node, str(script), str(tmp_path / "in.json")], capture_output=True,
                          text=True, encoding="utf-8", timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [redact_content(t) for t in texts]
    assert "dE5gH" not in done.stdout
