from nougen_shards.tool_catalog import META_TOOLS, ToolIndex


def test_catalog_cache_refreshes_when_registry_changes():
    import asyncio
    from types import SimpleNamespace
    from nougen_shards.mcp import _catalog_index

    class Registry:
        def __init__(self):
            self.tools = [SimpleNamespace(name="recall_memory", description="Recall", input_schema={})]

        async def list_tools(self):
            return self.tools

    registry = Registry()
    first = asyncio.run(_catalog_index(registry))
    assert asyncio.run(_catalog_index(registry)) is first
    registry.tools.append(SimpleNamespace(name="node_status", description="Health", input_schema={}))
    second = asyncio.run(_catalog_index(registry))
    assert second is not first and "node_status" in second.names()

TOOLS = [
    {"name": "relay_create", "description": "Create a relay handoff leg for another lane.\nMore text.",
     "inputSchema": {"properties": {"goal": {}, "lane": {}}}},
    {"name": "shards_search", "description": "Keyword search over the shard grid.",
     "inputSchema": {"properties": {"query": {}, "limit": {}}}},
    {"name": "recall_memory", "description": "Recall shards from fleet memory by topic.",
     "inputSchema": {"properties": {"query": {}}}},
    {"name": "node_status", "description": "Health of one fleet node.", "inputSchema": {"properties": {}}},
    {"name": "tool_search", "description": "meta", "inputSchema": {}},
]


def idx():
    return ToolIndex(TOOLS)


def test_name_hit_outranks_prose_hit():
    hits = idx().search("relay")
    assert hits[0]["name"] == "relay_create"


def test_summary_is_first_line_only():
    assert idx().search("relay")[0]["summary"] == "Create a relay handoff leg for another lane."


def test_prefix_match_needs_three_chars():
    assert idx().search("recal")[0]["name"] == "recall_memory"
    assert idx().search("re") == []


def test_param_names_are_searchable():
    assert idx().search("goal")[0]["name"] == "relay_create"


def test_empty_and_unmatched_queries_return_nothing_not_everything():
    assert idx().search("") == [] and idx().search("   ") == []
    assert idx().search("zzzzqqq") == []


def test_meta_tools_are_never_indexed_or_returned():
    i = idx()
    assert len(i) == 4 and "tool_search" not in i.names()
    assert all(h["name"] not in META_TOOLS for h in i.search("tool meta search"))


def test_limit_is_clamped_and_order_is_deterministic():
    assert len(idx().search("fleet", limit=1)) == 1
    assert idx().search("fleet", limit=99) == idx().search("fleet", limit=99)


def test_describe_returns_schema_or_none():
    d = idx().describe("shards_search")
    assert d["name"] == "shards_search" and "query" in d["inputSchema"]["properties"]
    assert idx().describe("nope") is None and idx().describe(None) is None  # type: ignore[arg-type]


def test_malformed_descriptors_are_skipped():
    i = ToolIndex([{"name": 5}, {"description": "x"}, "junk", {"name": "ok_tool", "description": "fine"}])  # type: ignore[list-item]
    assert i.names() == ["ok_tool"]


def test_filler_words_do_not_outweigh_the_meaningful_term():
    tools = [{"name": "alpha_tool", "description": "Use this to do the thing for another user."},
             {"name": "relay_create", "description": "Create a handoff."}]
    assert ToolIndex(tools).search("hand off to another relay")[0]["name"] == "relay_create"


def test_query_of_only_common_words_still_searches():
    assert isinstance(ToolIndex(TOOLS).search("to the"), list)  # raw terms kept; must not raise
