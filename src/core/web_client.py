"""
抖音网页内部 API 客户端

背景（2026-12 实测）：
- 抖音开放平台 OpenAPI（douyin-open-cli 所用）已下线多项能力，
  返回 err_no=28001056「该能力API已下线，不再支持调用」：
  user/profile、user/following、user/mutuals、user/follower-count、
  search/video、user/likes、history/video、history/live、
  video/get、comment/list 等。
- 但网页端内部 API 在已登录的浏览器会话中仍可用（status_code=0）：
  /webcast/user/me/                → 当前登录用户资料
  /aweme/v1/web/aweme/post/        → 本人作品列表
  /aweme/v1/web/comment/list/      → 作品评论列表
  这三条正好覆盖了 CLI 已下线、而 MCP 真正需要的核心能力。
- 已确认同样被平台下线（返回 Unsupported path(Janus)）的内部路径：
  aweme/like/list、history/list、discover/search。

实现要点：请求在页面上下文内发起（同源、带 cookie），**归一化也在页面内完成**，
只把裁剪后的小结果回传给 Python——作品列表原始响应可达 500KB，
整段回传会导致 Chromium 渲染进程崩溃（Target crashed）。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from loguru import logger

# 抖音网页内部接口基址
_BASE = "https://www.douyin.com"

# 已登录会话下实测可用的内部接口
_USER_INFO_PATH = "/webcast/user/me/?aid=6383"
_AWEME_POST_PATH = "/aweme/v1/web/aweme/post/"
_COMMENT_LIST_PATH = "/aweme/v1/web/comment/list/"
_COMMENT_REPLY_PATH = "/aweme/v1/web/comment/list/reply/"


class DouyinWebAPIError(Exception):
    """网页内部 API 调用失败"""


# 在页面上下文中执行的取数脚本：抓取 → 解析 → 归一化 → 只回传小结果
_FETCH_SCRIPT = """
async ([url, mode, timeoutMs]) => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    let resp, text;
    try {
        resp = await fetch(url, {
            credentials: 'include',
            signal: controller.signal,
            headers: {'referer': 'https://www.douyin.com/', 'accept': 'application/json'},
        });
        text = await resp.text();
    } catch (e) {
        return {error: 'fetch-aborted-or-network', snippet: String(e).slice(0, 120)};
    } finally {
        clearTimeout(timer);
    }
    if (resp.status !== 200) {
        return {error: 'HTTP ' + resp.status, snippet: text.slice(0, 120)};
    }
    let j;
    try { j = JSON.parse(text); } catch (e) {
        return {error: 'not-json', snippet: text.slice(0, 120)};
    }
    if (j.status_code !== 0) {
        return {error: 'status_code=' + j.status_code, snippet: JSON.stringify(j).slice(0, 120)};
    }
    if (mode === 'profile') {
        const d = j.data || {};
        return {profile: {
            sec_uid: d.sec_uid || '', uid: d.uid || null, short_id: d.short_id || null,
            nickname: d.nickname || '', signature: (d.signature || '').slice(0, 200),
            avatar: ((d.avatar_thumb || {}).url_list || [null])[0],
            ip_location: d.ip_location || '',
        }};
    }
    if (mode === 'videos') {
        const out = [];
        for (const a of (j.aweme_list || [])) {
            const st = a.statistics || {};
            out.push({
                aweme_id: a.aweme_id, desc: (a.desc || '').slice(0, 200),
                create_time: a.create_time,
                author_name: (a.author || {}).nickname || '',
                author_id: (a.author || {}).sec_uid || '',
                video_url: 'https://www.douyin.com/video/' + a.aweme_id,
                cover_url: (((a.video || {}).cover || {}).url_list || [null])[0],
                play_count: st.play_count || 0, comment_count: st.comment_count || 0,
                like_count: st.digg_count || 0,
            });
        }
        return {videos: out, has_more: !!j.has_more, max_cursor: j.max_cursor || 0};
    }
    if (mode === 'comments') {
        const out = [];
        for (const c of (j.comments || [])) {
            const u = c.user || {};
            out.push({
                comment_id: c.cid, content: (c.text || '').slice(0, 1000),
                author_name: u.nickname || '未知用户',
                author_id: u.sec_uid || u.uid || '',
                author_avatar: ((u.avatar_thumb || {}).url_list || [null])[0],
                like_count: c.digg_count || 0, reply_count: c.reply_comment_total || 0,
                create_time: c.create_time || 0, is_author_liked: !!c.is_author_digg,
            });
        }
        return {comments: out, has_more: !!j.has_more, cursor: j.cursor || 0, total: j.total || 0};
    }
    if (mode === 'replies') {
        const out = [];
        for (const c of (j.comments || [])) {
            const u = c.user || {};
            out.push({
                comment_id: c.cid, content: (c.text || '').slice(0, 1000),
                author_name: u.nickname || '未知用户',
                author_id: u.sec_uid || u.uid || '',
                create_time: c.create_time || 0,
            });
        }
        return {replies: out, has_more: !!j.has_more};
    }
    return {error: 'unknown mode'};
}
"""


class DouyinWebClient:
    """在已登录的浏览器上下文中调用抖音网页内部 API。

    用法::

        client = DouyinWebClient(page)
        profile = await client.get_user_profile()
        videos = await client.list_user_videos(profile["sec_uid"])
        comments = await client.list_comments(videos[0]["aweme_id"])
    """

    def __init__(self, page, timeout_seconds: float = 25.0):
        self.page = page
        self.timeout_seconds = timeout_seconds

    async def _call(self, path: str, mode: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = path
        if params:
            query = urlencode({k: v for k, v in params.items() if v is not None})
            url = f"{path}?{query}"
        try:
            result = await asyncio.wait_for(
                self.page.evaluate(_FETCH_SCRIPT, [f"{_BASE}{url}", mode, int(self.timeout_seconds * 1000)]),
                timeout=self.timeout_seconds + 2,
            )
        except asyncio.TimeoutError as e:
            raise DouyinWebAPIError(f"请求超时（{self.timeout_seconds + 2}s）: {path}") from e
        if not isinstance(result, dict):
            raise DouyinWebAPIError(f"页面返回异常: {str(result)[:120]}")
        if result.get("error"):
            raise DouyinWebAPIError(f"{result['error']}: {result.get('snippet', '')[:120]}")
        return result

    async def get_user_profile(self) -> Dict[str, Any]:
        """获取当前登录用户的资料（含 sec_uid / nickname / 签名等）。"""
        result = await self._call(_USER_INFO_PATH, "profile")
        profile = result.get("profile") or {}
        if not profile.get("nickname") and not profile.get("sec_uid"):
            raise DouyinWebAPIError("未返回用户资料，可能登录态已失效")
        return profile

    async def list_user_videos(
        self, sec_uid: str, cursor: int = 0, count: int = 10
    ) -> Dict[str, Any]:
        """获取指定用户的作品列表（用于监测自己的作品）。"""
        return await self._call(
            _AWEME_POST_PATH,
            "videos",
            {
                "device_platform": "webapp",
                "aid": 6383,
                "channel": "channel_pc_web",
                "sec_user_id": sec_uid,
                "max_cursor": cursor,
                "count": count,
            },
        )

    async def list_comments(
        self, aweme_id: str, cursor: int = 0, count: int = 20
    ) -> Dict[str, Any]:
        """获取作品的评论列表。"""
        return await self._call(
            _COMMENT_LIST_PATH,
            "comments",
            {
                "device_platform": "webapp",
                "aid": 6383,
                "channel": "channel_pc_web",
                "aweme_id": aweme_id,
                "cursor": cursor,
                "count": count,
            },
        )

    async def list_comment_replies(
        self, item_id: str, item_type: int = 0, cursor: int = 0, count: int = 10
    ) -> Dict[str, Any]:
        """获取某条评论下的回复列表。

        注意：平台该接口在部分环境会长时间不响应（Crit 实测挂起），
        已加页面内 AbortController + Python evaluate 双重超时保护，
        当前未接入自动回复链路。
        """
        return await self._call(
            _COMMENT_REPLY_PATH,
            "replies",
            {
                "device_platform": "webapp",
                "aid": 6383,
                "channel": "channel_pc_web",
                "item_id": item_id,
                "item_type": item_type,
                "cursor": cursor,
                "count": count,
            },
        )

    # ---------- 兼容旧调用的静态归一化 ----------

    @staticmethod
    def normalize_comments(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """把评论接口返回的原始结构压平为统一字段（页面内已归一化时为幂等操作）。"""
        if "comments" in payload and payload["comments"] and isinstance(payload["comments"][0], dict) \
                and "comment_id" in payload["comments"][0]:
            return payload["comments"]
        out: List[Dict[str, Any]] = []
        for c in payload.get("comments") or []:
            user = c.get("user") or {}
            out.append(
                {
                    "comment_id": c.get("cid"),
                    "content": c.get("text") or "",
                    "author_name": user.get("nickname") or "未知用户",
                    "author_id": user.get("sec_uid") or user.get("uid"),
                    "author_avatar": (user.get("avatar_thumb") or {}).get("url_list", [None])[0],
                    "like_count": c.get("digg_count", 0),
                    "reply_count": c.get("reply_comment_total", 0),
                    "create_time": c.get("create_time"),
                    "is_author_liked": c.get("is_author_digg", False),
                }
            )
        return out

    @staticmethod
    def normalize_videos(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """把作品列表接口返回的原始结构压平为统一字段（页面内已归一化时为幂等操作）。"""
        if "videos" in payload:
            return payload["videos"]
        out: List[Dict[str, Any]] = []
        for a in payload.get("aweme_list") or []:
            author = a.get("author") or {}
            stats = a.get("statistics") or {}
            out.append(
                {
                    "aweme_id": a.get("aweme_id"),
                    "desc": a.get("desc") or "",
                    "create_time": a.get("create_time"),
                    "author_name": author.get("nickname") or "",
                    "author_id": author.get("sec_uid"),
                    "video_url": f"{_BASE}/video/{a.get('aweme_id')}",
                    "cover_url": ((a.get("video") or {}).get("cover") or {})
                    .get("url_list", [None])[0],
                    "play_count": stats.get("play_count", 0),
                    "comment_count": stats.get("comment_count", 0),
                    "like_count": stats.get("digg_count", 0),
                }
            )
        return out
