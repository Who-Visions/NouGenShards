"""Create reviewable, unregistered data-tool scaffolds."""

import argparse
import ast
import json
import keyword
import re
import shutil
import subprocess
from pathlib import Path

TYPES = {"str", "int", "float", "bool", "datetime", "json"}
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _identifier(value: object, label: str) -> str:
    """Check a Python-safe identifier."""
    if (
        not isinstance(value, str)
        or not IDENT.fullmatch(value)
        or keyword.iskeyword(value)
    ):
        raise ValueError(f"invalid {label}: {value!r}")
    return value


def validate_spec(spec: object, root: Path = Path(".nougen-tools")) -> dict:
    """Validate the exact scaffold schema and reject name collisions."""
    if not isinstance(spec, dict) or set(spec) != {"name", "description", "fields"}:
        raise ValueError("spec must contain only name, description, fields")
    name = _identifier(spec["name"], "tool name")
    if not isinstance(spec["description"], str) or not spec["description"].strip():
        raise ValueError("description must be nonempty text")
    fields = spec["fields"]
    if not isinstance(fields, list) or not 1 <= len(fields) <= 20:
        raise ValueError("fields must contain 1 to 20 entries")
    seen = {"id"}  # The generated SQLite primary key already owns this name.
    for field in fields:
        if not isinstance(field, dict) or set(field) != {"name", "type", "required"}:
            raise ValueError("each field must contain only name, type, required")
        field_name = _identifier(field["name"], "field name")
        normalized_name = field_name.casefold()
        if normalized_name in seen:
            raise ValueError(f"duplicate or reserved field name: {field_name}")
        seen.add(normalized_name)
        if field["type"] not in TYPES:
            raise ValueError(f"unsupported type for {field_name}: {field['type']!r}")
        if type(field["required"]) is not bool:
            raise ValueError(f"required must be boolean for {field_name}")
    if (root / name).exists():
        raise ValueError(f"tool name already exists: {name}")
    source_root = Path(__file__).parent
    for path in source_root.rglob("*.py"):
        if path == Path(__file__):
            continue
        try:
            tree = ast.parse(path.read_text())
        except (OSError, SyntaxError, UnicodeError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr == "tool"
                ):
                    registered = next(
                        (
                            kw.value.value
                            for kw in decorator.keywords
                            if kw.arg == "name" and isinstance(kw.value, ast.Constant)
                        ),
                        node.name,
                    )
                    if name == registered or any(
                        f"{name}_{action}" == registered
                        for action in (
                            "create",
                            "get",
                            "list_items",
                            "update",
                            "delete",
                        )
                    ):
                        raise ValueError(f"tool name already registered: {registered}")
    return spec


def parse_fields(value: str) -> list[dict]:
    """Parse the compact CLI field notation."""
    fields = []
    for item in value.split(","):
        parts = item.split(":")
        if len(parts) != 2:
            raise ValueError(f"invalid field declaration: {item!r}; use name:type")
        fields.append(
            {"name": parts[0].strip(), "type": parts[1].strip(), "required": True}
        )
    return fields


def propose_spec(description: str, name: str) -> dict:
    """Ask an available local provider for a JSON proposal."""
    from .models_client import get_best_available_client

    client = get_best_available_client()
    if not client.is_alive():
        raise ValueError("no free local LLM available; pass --fields a:str,b:int")
    model = client.find_best_edge_model()
    if model is None:
        raise ValueError("no free local LLM available; pass --fields a:str,b:int")
    prompt = (
        "Return only JSON with name, description, fields. Each field has name, "
        "type (str,int,float,bool,datetime,json), required (boolean). "
        f"Tool name: {name}. Description: {description}"
    )
    try:
        answer = client.chat(model.model_name, [{"role": "user", "content": prompt}])
        return json.loads(answer)
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"local LLM produced no valid JSON spec: {exc}") from exc


def generate(spec: dict, destination: Path) -> list[Path]:
    """Write standalone collection, MCP wrapper, tests and spec."""
    validate_spec(spec, destination.parent)
    if destination.exists():
        raise ValueError(f"output already exists: {destination}")
    destination.mkdir(parents=True)
    fields = spec["fields"]
    columns = ", ".join(
        f'"{f["name"]}" {"INTEGER" if f["type"] in ("int", "bool") else "REAL" if f["type"] == "float" else "TEXT"}'
        for f in fields
    )
    names = [f["name"] for f in fields]
    source = '''"""Typed SQLite collection. Generated for review; not registered."""
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

FIELDS = __FIELDS__
NAMES = __NAMES__
SCHEMA = __SCHEMA__


class Collection:
    """Local SQLite CRUD store."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        with self._connect() as db:
            db.execute(SCHEMA)

    def _connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def _encode(self, values, partial=False):
        if not isinstance(values, dict) or set(values) - set(NAMES):
            raise ValueError("unknown fields")
        if not partial and any(f["required"] and f["name"] not in values for f in FIELDS):
            raise ValueError("missing required field")
        encoded = {}
        for f in FIELDS:
            key = f["name"]
            if key not in values:
                continue
            value = values[key]
            typ = f["type"]
            if value is None and not f["required"]:
                encoded[key] = None
            elif typ == "datetime" and isinstance(value, datetime):
                encoded[key] = value.isoformat()
            elif typ == "json":
                encoded[key] = json.dumps(value)
            elif typ == "bool" and type(value) is bool:
                encoded[key] = int(value)
            elif typ == "float" and type(value) in (int, float):
                encoded[key] = float(value)
            elif type(value) is {"str": str, "int": int, "float": float, "bool": bool,
                                   "datetime": str}.get(typ):
                encoded[key] = value
            else:
                raise ValueError(f"invalid type for {key}: expected {typ}")
        return encoded

    @staticmethod
    def _decode(row):
        if row is None:
            return None
        item = dict(row)
        for f in FIELDS:
            key = f["name"]
            if item[key] is not None and f["type"] == "json":
                item[key] = json.loads(item[key])
            elif item[key] is not None and f["type"] == "bool":
                item[key] = bool(item[key])
        return item

    def create(self, values: dict[str, Any]) -> dict:
        data = self._encode(values)
        keys = list(data)
        with self._connect() as db:
            if keys:
                cursor = db.execute(f'INSERT INTO "items" ({", ".join(chr(34) + k + chr(34) for k in keys)}) VALUES ({", ".join("?" for _ in keys)})', list(data.values()))
            else:
                cursor = db.execute('INSERT INTO "items" DEFAULT VALUES')
            item_id = cursor.lastrowid
        return self.get(item_id)

    def get(self, item_id: int) -> dict | None:
        with self._connect() as db:
            return self._decode(db.execute('SELECT * FROM "items" WHERE "id" = ?', (item_id,)).fetchone())

    def list(self, limit: int = 50, offset: int = 0) -> list[dict]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("limit must be 1..100 and offset >= 0")
        with self._connect() as db:
            return [self._decode(row) for row in db.execute('SELECT * FROM "items" ORDER BY "id" LIMIT ? OFFSET ?', (limit, offset))]

    def update(self, item_id: int, values: dict[str, Any]) -> dict | None:
        data = self._encode(values, partial=True)
        if not data:
            raise ValueError("update requires fields")
        with self._connect() as db:
            db.execute(f'UPDATE "items" SET {", ".join(chr(34) + k + chr(34) + " = ?" for k in data)} WHERE "id" = ?', [*data.values(), item_id])
        return self.get(item_id)

    def delete(self, item_id: int) -> bool:
        with self._connect() as db:
            return db.execute('DELETE FROM "items" WHERE "id" = ?', (item_id,)).rowcount > 0
'''
    source = (
        source.replace("__FIELDS__", repr(fields))
        .replace("__NAMES__", repr(names))
        .replace(
            "__SCHEMA__",
            repr(
                'CREATE TABLE IF NOT EXISTS "items" ("id" INTEGER PRIMARY KEY, '
                + columns
                + ")"
            ),
        )
    )
    mcp = '''"""MCP wrappers. Import and register only after review."""
from collection import Collection


def register(mcp, path):
    """Register CRUD functions explicitly after human review."""
    store = Collection(path)

    @mcp.tool()
    def __NAME___create(values: dict) -> dict:
        return store.create(values)

    @mcp.tool()
    def __NAME___get(item_id: int) -> dict | None:
        return store.get(item_id)

    @mcp.tool()
    def __NAME___list_items(limit: int = 50, offset: int = 0) -> list[dict]:
        return store.list(limit, offset)

    @mcp.tool()
    def __NAME___update(item_id: int, values: dict) -> dict | None:
        return store.update(item_id, values)

    @mcp.tool()
    def __NAME___delete(item_id: int) -> bool:
        return store.delete(item_id)
'''
    test = '''"""Generated collection smoke test."""
from collection import Collection


def test_crud(tmp_path):
    store = Collection(tmp_path / "items.sqlite")
    values = __VALUES__
    item = store.create(values)
    assert item["id"] == 1
    assert store.get(1) == item
    assert store.list(limit=1, offset=0) == [item]
    assert store.update(1, {next(iter(values)): next(iter(values.values()))}) == item
    assert store.delete(1)
    assert store.get(1) is None
'''
    examples = {
        f["name"]: {
            "str": "sample",
            "int": 1,
            "float": 1.5,
            "bool": True,
            "datetime": "2026-01-01T00:00:00",
            "json": {"ok": True},
        }[f["type"]]
        for f in fields
    }
    files = {
        "collection.py": source,
        "mcp_tool.py": mcp.replace("__NAME__", spec["name"]),
        "test_collection.py": test.replace("__VALUES__", repr(examples)),
        "spec.json": json.dumps(spec, indent=2) + "\n",
    }
    for name, content in files.items():
        (destination / name).write_text(content)
    formatter = shutil.which("ruff")
    if formatter:
        subprocess.run(
            [
                formatter,
                "format",
                *[str(destination / name) for name in files if name.endswith(".py")],
            ],
            check=True,
            capture_output=True,
        )
    return [destination / name for name in files]


def main(argv: list[str] | None = None) -> int:
    """Run ``nougen tool new``."""
    parser = argparse.ArgumentParser(prog="nougen tool")
    sub = parser.add_subparsers(dest="action", required=True)
    new = sub.add_parser("new")
    new.add_argument("description")
    new.add_argument("--name")
    new.add_argument("--fields")
    new.add_argument("--out", type=Path)
    new.add_argument("--no-llm", action="store_true")
    args = parser.parse_args(argv)
    try:
        name = (
            args.name
            or re.sub(r"[^a-z0-9]+", "_", args.description.lower()).strip("_")[:40]
        )
        root = Path(".nougen-tools")
        spec = (
            {
                "name": name,
                "description": args.description,
                "fields": parse_fields(args.fields)
                if args.fields
                else [{"name": "value", "type": "str", "required": True}],
            }
            if args.fields or args.no_llm
            else propose_spec(args.description, name)
        )
        if args.name:
            spec["name"] = args.name
        validate_spec(spec, root)
        if args.out and (args.out.is_absolute() or ".." in args.out.parts):
            raise ValueError("--out must be a relative path within .nougen-tools")
        output = root / (args.out or spec["name"])
        if output.resolve() == root.resolve() or not output.resolve().is_relative_to(
            root.resolve()
        ):
            raise ValueError("--out must remain within .nougen-tools")
        if output.exists():
            raise ValueError(f"output already exists: {output}")
        files = generate(spec, output)
    except ValueError as exc:
        parser.error(str(exc))
    print("Generated for review:")
    for path in files:
        print(path)
    print("Next: review the files and generated tests before registering the MCP tool.")
    return 0
