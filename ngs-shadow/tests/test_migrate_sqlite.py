import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor"))
from migrate_sqlite import chunk_utf8


@pytest.mark.parametrize(
    "text,limit", [("a" * 4 + "é" + "z", 5), ("é" * 12, 5), ("🙂" * 7, 5)]
)
def test_chunk_utf8_preserves_characters(text, limit):
    parts = chunk_utf8(text, limit)
    assert "".join(parts) == text
    assert all(len(part.encode("utf-8")) <= limit for part in parts)
    assert "\ufffd" not in "".join(parts)


def test_chunk_utf8_rejects_too_small_limit():
    with pytest.raises(ValueError):
        chunk_utf8("🙂" * 2, 3)
