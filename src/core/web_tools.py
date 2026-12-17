"""
网页直连工具（CLI 能力缺口的替代通道）

2026-12 实测：抖音开放平台 OpenAPI 已下线多项能力（douyin-open-cli 调用返回
err_no=28001056「该能力API已下线，不再支持调用」），包括 user/profile、
comment/list、video/get、search/video、user/likes、history/* 等；
而网页端内部 API 在已登录会话中仍可用。

本模块把「网页内部 API」暴露为 MCP 工具，并提供 douyin-open-cli 作为
次级通道（CLI 仍可用的能力如 video list / favorites 走 CLI，
CLI 下线的走网页内部 API），构成互补。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any, Dict, List, Optional

from loguru import logger

from .tool_registry import tool_registry, ToolDefinition, ToolParameter
from ..config.database import get_db
from ..auth.browser_manager import BrowserManager
from .web_client import DouyinWebClient, DouyinWebAPIError

# douyin-open-cli 可执行文件候选位置
_CLI_CANDIDATES = [
    os.path.join(
        os.path.expanduser("~"),
        "AppData",
        "Local",
        "douyin-open-cli",
        "bin",
        "douyin-open-cli.exe",
    ),
    shutil.which("douyin-open-cli") or "",
]


def _cli_path() -> Optional[str]:
    for c in _CLI_CANDIDATES:
        if c and os.path.exists(c):
            return c
    return None


def run_cli(args: List[str], timeout: int = 60) -> Dict[str, Any]:
    """调用 douyin-open-cli 并解析 JSON 输出。

    CLI 已下线的能力会返回 ok=false 且 err_no=28001056，本函数原样透传，
    由调用方决定是否降级到网页内部 API。
    """
    exe = _cli_path()
    if not exe:
        return {"ok": False, "error": "douyin-open-cli 未安装或不在预期路径"}
    try:
        proc = subprocess.run(
            [exe] + args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"CLI 超时（{timeout}s）"}
    out = proc.stdout.strip()
    if not out:
        return {"ok": False, "error": (proc.stderr or "无输出")[:200]}
    # 逐行从后往前解析最后一个 JSON 对象，兼容首尾升级提示/日志噪声
    lines = out.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i].strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                pass
    # 兜底：从最后一个 { 开始尝试 raw_decode，兼容多行 JSON + 尾部提示
    idx = out.rfind("{")
    if idx >= 0:
        try:
            obj, _ = json.JSONDecoder().raw_decode(out[idx:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {"ok": False, "error": out[:200]}


async def web_user_profile() -> Dict[str, Any]:
    """获取当前登录用户资料（网页内部 API，CLI 的 user profile 已下线）"""
    bm = BrowserManager()
    page = None
    try:
        await bm.initialize()
        cookies = await bm.load_cookies_from_file()
        if cookies:
            await bm.set_cookies(cookies)
        page = await bm.context.new_page()
        await page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(2000)
        profile = await DouyinWebClient(page).get_user_profile()
        return {"success": True, "source": "web_api", "profile": profile}
    except Exception as e:
        logger.error(f"获取用户资料失败: {e}")
        return {"success": False, "source": "web_api", "message": str(e)[:200]}
    finally:
        if page and not page.is_closed():
            await page.close()
        await bm.cleanup()


async def web_list_videos(sec_uid: str = "", count: int = 10) -> Dict[str, Any]:
    """获取作品列表（网页内部 API；CLI 的 video get 已下线，video list 仍可用）"""
    bm = BrowserManager()
    page = None
    try:
        await bm.initialize()
        cookies = await bm.load_cookies_from_file()
        if cookies:
            await bm.set_cookies(cookies)
        page = await bm.context.new_page()
        await page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(2000)
        web = DouyinWebClient(page)
        if not sec_uid:
            sec_uid = (await web.get_user_profile()).get("sec_uid") or ""
        if not sec_uid:
            return {"success": False, "message": "缺少 sec_uid"}
        payload = await web.list_user_videos(sec_uid, count=count)
        return {
            "success": True,
            "source": "web_api",
            "videos": web.normalize_videos(payload),
            "has_more": payload.get("has_more"),
        }
    except Exception as e:
        logger.error(f"获取作品列表失败: {e}")
        return {"success": False, "source": "web_api", "message": str(e)[:200]}
    finally:
        if page and not page.is_closed():
            await page.close()
        await bm.cleanup()


async def web_list_comments(video_id: str, count: int = 20) -> Dict[str, Any]:
    """获取作品评论（网页内部 API；CLI 的 comment list 已下线）"""
    bm = BrowserManager()
    page = None
    try:
        await bm.initialize()
        cookies = await bm.load_cookies_from_file()
        if cookies:
            await bm.set_cookies(cookies)
        page = await bm.context.new_page()
        await page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(2000)
        payload = await DouyinWebClient(page).list_comments(video_id, count=count)
        return {
            "success": True,
            "source": "web_api",
            "comments": DouyinWebClient.normalize_comments(payload),
            "total": payload.get("total"),
        }
    except Exception as e:
        logger.error(f"获取评论失败: {e}")
        return {"success": False, "source": "web_api", "message": str(e)[:200]}
    finally:
        if page and not page.is_closed():
            await page.close()
        await bm.cleanup()


async def cli_capability_check() -> Dict[str, Any]:
    """探测 douyin-open-cli 各能力当前是否仍可用（一次读操作批量探测）"""
    import asyncio

    # 先从 video list 提取一个真实作品 ID，用于探测 comment_list
    video_id = ""
    vl = await asyncio.to_thread(run_cli, ["video", "list"], 45)
    if vl.get("ok"):
        inner = (vl.get("data") or {}).get("data") or {}
        ids = inner.get("ItemIds") or []
        if ids:
            video_id = str(ids[0])
    results = {"video_list": "available" if vl.get("ok") else "error"}

    probes = [
        ("user_favorites", ["user", "favorites"]),
        ("user_profile", ["user", "profile"]),
        ("search_video", ["search", "video", "--keyword", "test", "--count", "1"]),
        ("history_video", ["history", "video"]),
    ]
    if video_id:
        probes.append(("comment_list", ["comment", "list", "--video-id", video_id, "--page-size", "1"]))
    for name, args in probes:
        r = await asyncio.to_thread(run_cli, args, 45)
        if r.get("ok"):
            results[name] = "available"
        else:
            err = str(r.get("error") or r.get("data") or "")
            if "28001056" in err or "已下线" in err or "Unsupported path" in err:
                results[name] = "offline"
            else:
                results[name] = "error: " + err[:80]
    return {
        "success": True,
        "cli_path": _cli_path(),
        "capabilities": results,
        "note": "offline = 抖音侧已下线该能力（err_no 28001056 / Unsupported path(Janus)）",
    }


async def register_web_tools() -> None:
    """注册网页直连工具"""
    try:
        profile_tool = ToolDefinition(
            name="douyin_web_user_profile",
            description="获取当前登录用户资料（网页内部 API，CLI 已下线该能力）",
            parameters=[],
            category="web",
            handler=web_user_profile,
        )

        videos_tool = ToolDefinition(
            name="douyin_web_list_videos",
            description="获取作品列表（网页内部 API）",
            parameters=[
                ToolParameter(
                    name="sec_uid",
                    type="string",
                    description="目标用户 sec_uid，留空取当前登录用户",
                    required=False,
                ),
                ToolParameter(
                    name="count", type="integer", description="数量", required=False, default=10
                ),
            ],
            category="web",
            handler=web_list_videos,
        )

        comments_tool = ToolDefinition(
            name="douyin_web_list_comments",
            description="获取作品评论列表（网页内部 API，CLI 已下线该能力）",
            parameters=[
                ToolParameter(
                    name="video_id", type="string", description="作品 ID", required=True
                ),
                ToolParameter(
                    name="count", type="integer", description="数量", required=False, default=20
                ),
            ],
            category="web",
            handler=web_list_comments,
        )

        capability_tool = ToolDefinition(
            name="douyin_cli_capability_check",
            description="探测 douyin-open-cli 各能力当前是否仍可用",
            parameters=[],
            category="web",
            handler=cli_capability_check,
        )

        tools = [profile_tool, videos_tool, comments_tool, capability_tool]
        for tool in tools:
            tool_registry.register_tool(tool)
        logger.info(f"网页直连工具注册完成，共注册 {len(tools)} 个工具")
    except Exception as e:
        logger.error(f"注册网页工具失败: {e}")
        raise
