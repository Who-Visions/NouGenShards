"""Tests for reviewable tool generation."""

import subprocess
import sys

import pytest

from nougen_shards.tool_scaffold import generate, main, validate_spec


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


@pytest.mark.parametrize(
    "names",
    [["ID"], ["Id"], ["Title", "title"], ["title", "TITLE"]],
)
def test_sqlite_case_insensitive_field_collision(tmp_path, names):
    fields = [{"name": name, "type": "str", "required": True} for name in names]
    with pytest.raises(ValueError, match="duplicate or reserved field name"):
        validate_spec(spec(fields=fields), tmp_path)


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


def test_keyword_columns_and_empty_create(tmp_path):
    import importlib.util

    destination = tmp_path / "notes"
    generate(
        spec(fields=[{"name": "select", "type": "str", "required": False}]), destination
    )
    module_spec = importlib.util.spec_from_file_location(
        "collection", destination / "collection.py"
    )
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    store = module.Collection(tmp_path / "data.sqlite")
    assert store.create({})["select"] is None
    assert store.update(1, {"select": "yes"})["select"] == "yes"
    assert store.create({"select": "new"})["select"] == "new"


def test_mcp_names_are_prefixed(tmp_path):
    destination = tmp_path / "notes"
    generate(spec(), destination)
    source = (destination / "mcp_tool.py").read_text()
    for action in ("create", "get", "list_items", "update", "delete"):
        assert f"def notes_{action}(" in source


def test_registered_name_collision(tmp_path):
    with pytest.raises(ValueError, match="already registered"):
        validate_spec(spec("capture_experience"), tmp_path)


@pytest.mark.parametrize("out", ["../escape", "/tmp/escape", ".", "./"])
def test_out_rejects_escape(tmp_path, monkeypatch, out):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        main(["new", "Store notes", "--name", "notes", "--no-llm", "--out", out])


def test_generate_validates_spec(tmp_path):
    with pytest.raises(ValueError, match="invalid field name"):
        generate(
            spec(fields=[{"name": "bad-name", "type": "str", "required": True}]),
            tmp_path / "notes",
        )
    assert not (tmp_path / "notes").exists()
