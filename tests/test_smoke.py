"""Import + tool-registration smoke & regression tests (no real DB / network / browser needed)."""

import asyncio
import inspect
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_core_imports():
    from src.core.mcp_server import mcp_server  # noqa: F401
    from src.core.tool_registry import tool_registry  # noqa: F401
    assert mcp_server is not None
    assert tool_registry is not None


def test_cold_import_orders_no_circular_import():
    """子进程独立冷导入，防止包 __init__ 引入循环依赖（P1-1 回归）"""
    for mod in (
        "src.auth.tools",
        "src.auth.browser_manager",
        "src.monitor.monitor_engine",
        "src.core.main",
        "start_mcp",
    ):
        if mod == "start_mcp":
            # start_mcp 顶层会启动服务，仅编译检查
            code = f"import py_compile; py_compile.compile(r'{ROOT / 'start_mcp.py'}', doraise=True)"
        else:
            code = f"import sys; sys.path.insert(0, r'{ROOT}'); import {mod}"
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        assert proc.returncode == 0, f"{mod} cold import failed: {proc.stderr[-300:]}"


def test_all_tool_modules_register():
    from src.core.tool_registry import tool_registry

    async def _register():
        for name in ("auth", "monitor", "reply", "analytics", "content"):
            module = __import__(f"src.{name}.tools", fromlist=[f"register_{name}_tools"])
            await getattr(module, f"register_{name}_tools")()
        from src.core.web_tools import register_web_tools
        await register_web_tools()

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
        "douyin_web_user_profile",
        "douyin_web_list_videos",
        "douyin_web_list_comments",
        "douyin_cli_capability_check",
    ):
        assert required in tool_registry.tools, required
    # 所有 handler 必须是协程函数（变异：换成同步 handler 时此处必红，P2-6 回归）
    for name, tool in tool_registry.tools.items():
        assert inspect.iscoroutinefunction(tool.handler), f"{name} handler must be async"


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


def test_web_client_encodes_query_params():
    """URL 查询参数必须 URL 编码，防 &/# 注入覆盖参数（P2-4 回归）"""
    from src.core.web_client import DouyinWebClient

    captured = {}

    class _Page:
        async def evaluate(self, script, args):
            captured["url"] = args[0]
            return {"videos": []}

    client = DouyinWebClient(_Page())
    asyncio.run(client.list_user_videos("abc&aid=9999#frag", count=10))
    assert "sec_user_id=abc%26aid%3D9999%23frag" in captured["url"]
    assert "aid=9999" not in captured["url"].split("?", 1)[1]
    assert "#frag" not in captured["url"]


def test_web_client_timeout_raises_web_error():
    """页面 evaluate 挂起时必须在限定时间内抛 DouyinWebAPIError（P1-4 回归）"""
    from src.core.web_client import DouyinWebClient, DouyinWebAPIError

    class _HangPage:
        async def evaluate(self, script, args):
            await asyncio.sleep(60)

    client = DouyinWebClient(_HangPage(), timeout_seconds=0.05)
    try:
        asyncio.run(asyncio.wait_for(client.get_user_profile(), timeout=5))
        raise AssertionError("expected timeout error")
    except DouyinWebAPIError as e:
        assert "超时" in str(e)


def test_run_cli_handles_surrounding_noise():
    """CLI stdout 首尾含日志/升级提示时仍能解析 JSON（P2-5 回归）"""
    from src.core import web_tools

    payloads = [
        'Checking config {"env": "prod"}...\n{"ok": true, "data": {"items": [1]}}\n',
        '{"ok": true, "data": {"items": [1]}}\nTip: upgrade available\n',
    ]
    with patch.object(web_tools, "_cli_path", return_value="fake-cli"), \
         patch.object(web_tools.subprocess, "run") as mock_run:
        for out in payloads:
            mock_run.return_value = MagicMock(stdout=out, stderr="")
            res = web_tools.run_cli(["video", "list"])
            assert res.get("ok") is True, res
            assert res["data"]["items"] == [1]


def test_stale_cookie_cannot_confirm_qr_login(tmp_path):
    """context 残留旧 sessionid 但未扫码时，不得判 confirmed（P1-2 回归）"""
    from src.auth.browser_manager import BrowserManager

    class _FakePage:
        url = "https://www.douyin.com/"

        def __init__(self, ctx):
            self._ctx = ctx
            self._closed = False

        def is_closed(self):
            return self._closed

        async def close(self):
            self._closed = True

        async def inner_text(self, sel):
            return "扫码登录"

        @property
        def context(self):
            return self._ctx

    class _FakeCtx:
        def __init__(self):
            self._cookies = [{"name": "sessionid", "value": "STALE", "domain": ".douyin.com"}]

        async def cookies(self):
            return list(self._cookies)

    bm = BrowserManager()
    ctx = _FakeCtx()
    page = _FakePage(ctx)
    qr_path = tmp_path / "qr.png"
    qr_path.write_bytes(b"png")
    bm._login_pages["qr_1"] = page
    bm._login_page_meta["qr_1"] = {
        "created_at": datetime.now(),
        "baseline_session": {"sessionid": "STALE"},
        "qr_image_path": str(qr_path),
    }

    res = asyncio.run(bm.check_qrcode_status("qr_1"))
    assert res["status"] == "waiting", res

    # 未扫码但超过 TTL：必须返回 expired 且清理页面与临时二维码（P2-3 回归）
    bm._login_page_meta["qr_1"]["created_at"] = datetime.now() - timedelta(seconds=301)
    res2 = asyncio.run(bm.check_qrcode_status("qr_1"))
    assert res2["status"] == "expired", res2
    assert page._closed is True
    assert "qr_1" not in bm._login_pages
    assert not qr_path.exists()


def test_monitor_round2_rechecks_existing_videos_and_isolates_accounts(tmp_path, monkeypatch):
    """第二轮已入库视频仍返回以复查评论；不同任务同作品/评论互不挤占（P0-1 / P2-1 回归）"""
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
    from src.config.database import Base
    from src.auth.models import DouyinAccount
    from src.monitor.models import MonitorTask, VideoData, CommentData
    from src.monitor.monitor_engine import MonitorEngine
    from src.core.web_client import DouyinWebClient

    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        videos_payload = {
            "videos": [
                {
                    "aweme_id": "V1",
                    "desc": "法律视频",
                    "create_time": 1760000000,
                    "author_name": "A",
                    "author_id": "SEC_1",
                    "video_url": "https://www.douyin.com/video/V1",
                    "play_count": 100,
                    "comment_count": 1,
                    "like_count": 5,
                }
            ],
            "has_more": False,
        }
        comments_round = {"n": 1}

        class _FakeWeb(DouyinWebClient):
            def __init__(self, page=None):
                super().__init__(page=page)

            async def get_user_profile(self):
                return {"sec_uid": "SEC_1", "nickname": "A"}

            async def list_user_videos(self, sec_uid, count=10):
                return videos_payload

            async def list_comments(self, aweme_id, count=50):
                items = [
                    {
                        "comment_id": "C1",
                        "content": "欠钱不还怎么办",
                        "author_name": "用户1",
                        "author_id": "U1",
                        "like_count": 2,
                        "reply_count": 0,
                        "create_time": 1760000100,
                    }
                ]
                if comments_round["n"] == 2:
                    items.append(
                        {
                            "comment_id": "C2",
                            "content": "诉讼时效多久",
                            "author_name": "用户2",
                            "author_id": "U2",
                            "like_count": 0,
                            "reply_count": 0,
                            "create_time": 1760000200,
                        }
                    )
                return {"comments": items, "has_more": False, "total": len(items)}

        monkeypatch.setattr("src.monitor.monitor_engine.DouyinWebClient", _FakeWeb)
        async with Session() as db:
            acct = DouyinAccount(id=1, username="a1", status="active", session_data={"sec_uid": "SEC_1"})
            acct2 = DouyinAccount(id=2, username="a2", status="active", session_data={"sec_uid": "SEC_2"})
            db.add_all([acct, acct2])
            t1 = MonitorTask(id=1, account_id=1, task_name="t1", min_comment_length=4, max_comment_length=500)
            t2 = MonitorTask(id=2, account_id=2, task_name="t2", min_comment_length=4, max_comment_length=500)
            db.add_all([t1, t2])
            await db.commit()

            me = MonitorEngine()
            web = _FakeWeb()
            r1 = await me._get_latest_videos(t1, db, web=web)
            assert len(r1) == 1
            for v in r1:
                await me._check_video_comments(t1, v, db, web=web)

            comments_round["n"] = 2
            # 第二轮：V1 已入库，仍必须返回以检查新增评论 C2
            r2 = await me._get_latest_videos(t1, db, web=web)
            assert [v.video_id for v in r2] == ["V1"]
            for v in r2:
                await me._check_video_comments(t1, v, db, web=web)

            from sqlalchemy import select
            cids = [r[0] for r in (await db.execute(select(CommentData.comment_id))).all()]
            assert sorted(cids) == ["C1", "C2"]
            real_ts = [r[0] for r in (await db.execute(select(CommentData.comment_time))).all()]
            assert all(ts.year == 2025 for ts in real_ts)

            # 任务 2 归属 SEC_2，若当前登录态为 SEC_1，应报账号不匹配而非串号
            try:
                await me._get_latest_videos(t2, db, web=web)
                raise AssertionError("expected account mismatch error")
            except Exception as e:
                assert "账号不匹配" in str(e)

        await engine.dispose()

    asyncio.run(_run())
