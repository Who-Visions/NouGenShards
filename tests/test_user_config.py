"""`nougen config set|get|list|unset`: a real JSON store (it used to print success and save nothing)."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from nougen_shards import user_config as uc  # noqa: E402


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    path = tmp_path / "nested" / "config.json"
    monkeypatch.setenv("NOUGEN_CONFIG_FILE", str(path))
    return path


def test_set_persists_to_disk_and_a_fresh_read_sees_it(cfg):
    uc.set_value("theme", "tokyo")
    assert json.loads(cfg.read_text(encoding="utf-8")) == {"theme": "tokyo"}
    assert uc.get("theme") == "tokyo"          # read back from the file, not memory


def test_absent_key_means_the_default_not_an_invented_value(cfg):
    assert uc.get("nope", default="fallback") == "fallback"
    with pytest.raises(KeyError):
        uc.get("nope")
    assert not cfg.exists()                    # reading never creates the file


@pytest.mark.parametrize("text,expected", [("3", 3), ("1.5", 1.5), ("true", True), ("null", None), ('["a", 2]', ["a", 2]), ("hello", "hello"), ("2026-12-01", "2026-12-01")])
def test_values_parse_as_json_literals_else_plain_strings(text, expected):
    assert uc.parse_value(text) == expected


def test_unset_removes_the_key_and_an_absent_key_is_not_an_error(cfg):
    uc.set_value("a", 1)
    uc.set_value("b", 2)
    assert uc.unset("a") is True
    assert uc.items() == {"b": 2}
    assert uc.unset("a") is False


def test_list_is_sorted(cfg):
    for k in ("zeta", "alpha", "mid"):
        uc.set_value(k, 1)
    assert list(uc.items()) == ["alpha", "mid", "zeta"]


@pytest.mark.parametrize("key", ["api_key", "OPENROUTER_API_KEY", "github_token", "db.password", "client_secret", "private-key"])
def test_credential_shaped_keys_are_refused_and_nothing_is_written(cfg, key):
    with pytest.raises(uc.ConfigError, match="keymaker"):
        uc.set_value(key, "abc")
    assert not cfg.exists()


@pytest.mark.parametrize("key", ["", "-lead", ".lead", "has space", "x" * 129, "semi;colon"])
def test_invalid_keys_are_refused(cfg, key):
    with pytest.raises(uc.ConfigError):
        uc.set_value(key, 1)


def test_a_corrupt_file_is_reported_and_never_overwritten(cfg):
    cfg.parent.mkdir(parents=True)
    cfg.write_text("{ not json", encoding="utf-8")
    with pytest.raises(uc.ConfigError, match="not valid JSON"):
        uc.set_value("a", 1)
    assert cfg.read_text(encoding="utf-8") == "{ not json"      # untouched


def test_a_non_object_file_is_reported_and_never_overwritten(cfg):
    cfg.parent.mkdir(parents=True)
    cfg.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(uc.ConfigError, match="JSON object"):
        uc.unset("a")
    assert cfg.read_text(encoding="utf-8") == "[1, 2]"


def test_write_is_atomic_and_leaves_no_temp_file(cfg):
    uc.set_value("a", 1)
    uc.set_value("b", 2)
    assert sorted(p.name for p in cfg.parent.iterdir()) == ["config.json"]


def test_a_failed_write_keeps_the_old_file_intact(cfg, monkeypatch):
    uc.set_value("keep", "me")
    real = os.replace

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        uc.set_value("new", 1)
    monkeypatch.setattr(os, "replace", real)
    assert uc.items() == {"keep": "me"}
    assert sorted(p.name for p in cfg.parent.iterdir()) == ["config.json"]   # the temp file was cleaned up


def test_default_location_follows_the_active_home(monkeypatch, tmp_path):
    monkeypatch.delenv("NOUGEN_CONFIG_FILE", raising=False)
    monkeypatch.setenv("NOUGEN_ROOT", str(tmp_path))
    assert uc.config_path() == tmp_path / "config.json"


def _cli(args, env):
    return subprocess.run([sys.executable, "-m", "nougen_shards.cli", "config", *args], capture_output=True, text=True,
                          cwd=str(ROOT), env={**os.environ, **env, "PYTHONPATH": str(ROOT / "src"), "PYTHONIOENCODING": "utf-8"}, timeout=120)


def test_cli_round_trip_across_separate_processes(tmp_path):
    env = {"NOUGEN_CONFIG_FILE": str(tmp_path / "c.json")}
    assert _cli(["set", "retries", "3"], env).returncode == 0
    got = _cli(["get", "retries"], env)
    assert got.returncode == 0 and got.stdout.strip().splitlines()[-1] == "3"
    assert _cli(["get", "missing"], env).returncode == 1
    assert _cli(["set", "api_key", "x"], env).returncode == 2
    as_json = _cli(["list", "--json"], env)
    assert json.loads(as_json.stdout[as_json.stdout.index("{"):]) == {"retries": 3}
    assert _cli(["unset", "retries"], env).returncode == 0
    assert _cli(["get", "retries"], env).returncode == 1


@pytest.mark.parametrize("key", ["max_tokens", "token_budget", "tokenizer", "num_tokens", "max_token", "context_token_limit", "tokens"])
def test_token_count_options_are_not_credentials(cfg, key):
    # Ordinary model settings that merely contain the word must be storable.
    assert uc.validate_key(key) == key


@pytest.mark.parametrize("key", ["token", "github_token", "access_token", "auth.token", "API-TOKEN", "githubToken"])
def test_whole_word_token_keys_are_still_refused(cfg, key):
    with pytest.raises(uc.ConfigError):
        uc.validate_key(key)

@pytest.mark.parametrize("key", ["access_key", "signing_key", "encryption.key", "auth.key", "bearer_value", "db-passphrase", "secretKey"])
def test_other_credential_shapes_are_refused_too(cfg, key):
    """A false negative stores a secret in a plaintext file; these slipped past the first guard."""
    with pytest.raises(uc.ConfigError, match="keymaker"):
        uc.set_value(key, "x")
    assert not cfg.exists()


@pytest.mark.parametrize("key", ["sort_key", "keyboard_layout", "monkey", "context_window_tokens", "num_tokens"])
def test_widening_the_guard_does_not_refuse_ordinary_names(cfg, key):
    uc.set_value(key, 1)
    assert uc.get(key) == 1
