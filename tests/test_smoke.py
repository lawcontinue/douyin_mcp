"""Import + tool-registration smoke tests (no DB / network / browser needed)."""

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_core_imports():
    from src.core.mcp_server import mcp_server  # noqa: F401
    from src.core.tool_registry import tool_registry  # noqa: F401
    assert mcp_server is not None
    assert tool_registry is not None


def test_all_tool_modules_register():
    from src.core.tool_registry import tool_registry

    async def _register():
        for name in ("auth", "monitor", "reply", "analytics", "content"):
            module = __import__(f"src.{name}.tools", fromlist=[f"register_{name}_tools"])
            await getattr(module, f"register_{name}_tools")()

    asyncio.run(_register())
    assert len(tool_registry.tools) >= 30
    for required in (
        "douyin_create_reply_template",
        "douyin_get_reply_templates",
        "douyin_generate_ai_reply",
        "douyin_send_reply",
        "douyin_auto_reply_comments",
        "douyin_get_reply_stats",
        "douyin_get_recent_replies",
    ):
        assert required in tool_registry.tools, required


def test_reply_tokenize_helpers():
    from src.reply.tools import _match_template, _render_template

    class _T:
        def __init__(self, category="", keywords=None, content="{keyword}", priority=0):
            self.category = category
            self.keywords = keywords
            self.content = content
            self.priority = priority

    class _C:
        def __init__(self, category=None, content="", author_name="a"):
            self.category = category
            self.content = content
            self.author_name = author_name

    t1, t2 = _T("other"), _T("legal", ["合同"])
    assert _match_template([t1, t2], _C("legal", "x")).category == "legal"
    assert _match_template([t1, t2], _C(None, "合同问题")).category == "legal"
    assert _render_template("hi {keyword}", _C("legal", "x")).startswith("hi ")


def test_web_tools_register():
    from src.core.tool_registry import tool_registry
    from src.core.web_tools import register_web_tools

    asyncio.run(register_web_tools())
    for required in (
        "douyin_web_user_profile",
        "douyin_web_list_videos",
        "douyin_web_list_comments",
        "douyin_cli_capability_check",
    ):
        assert required in tool_registry.tools, required
