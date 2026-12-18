"""Tests for reviewable tool generation."""

import subprocess
import sys

import pytest

from nougen_shards.tool_new import generate, validate_spec


def spec(name="notes", fields=None):
    """Make a small valid spec."""
    return {
        "name": name,
        "description": "Store notes",
        "fields": fields or [{"name": "title", "type": "str", "required": True}],
    }


def test_valid_spec(tmp_path):
    assert validate_spec(spec(), tmp_path)["name"] == "notes"


@pytest.mark.parametrize("name", ["bad-name", "2bad", "class", ""])
def test_invalid_name(tmp_path, name):
    with pytest.raises(ValueError, match="invalid tool name"):
        validate_spec(spec(name), tmp_path)


def test_collision(tmp_path):
    (tmp_path / "notes").mkdir()
    with pytest.raises(ValueError, match="already exists"):
        validate_spec(spec(), tmp_path)


def test_too_many_fields(tmp_path):
    fields = [
        {"name": f"field_{i}", "type": "int", "required": True} for i in range(21)
    ]
    with pytest.raises(ValueError, match="1 to 20"):
        validate_spec(spec(fields=fields), tmp_path)


def test_bad_type(tmp_path):
    with pytest.raises(ValueError, match="unsupported type"):
        validate_spec(
            spec(fields=[{"name": "x", "type": "blob", "required": True}]), tmp_path
        )


def test_generated_tests_run(tmp_path):
    destination = tmp_path / "notes"
    assert len(generate(spec(), destination)) == 4
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "test_collection.py"],
        cwd=destination,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
