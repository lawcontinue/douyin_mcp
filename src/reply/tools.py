"""
智能回复模块MCP工具注册

说明：本模块提供回复模板管理、AI 回复生成与回复记录管理工具。
平台实际发送能力不在本仓库范围内——`douyin_send_reply` 等工具只创建
PENDING 状态的回复记录，由外部平台发送器消费。
"""

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from loguru import logger
from sqlalchemy import func, select

from ..core.tool_registry import tool_registry, ToolDefinition, ToolParameter
from ..config.database import get_db
from ..config.settings import settings
from ..monitor.models import CommentData, MonitorTask
from .models import ReplyRecord, ReplyStatus, ReplyTemplate, ReplyType


async def create_reply_template(
    account_id: int,
    template_name: str,
    category: str,
    content: str,
    subcategory: Optional[str] = None,
    variables: Optional[List[str]] = None,
    keywords: Optional[List[str]] = None,
    sentiment: Optional[str] = None,
    priority: int = 0,
    is_active: bool = True,
) -> Dict[str, Any]:
    """创建回复模板"""
    try:
        async for db in get_db():
            template = ReplyTemplate(
                account_id=account_id,
                template_name=template_name,
                category=category,
                subcategory=subcategory,
                content=content,
                variables=variables,
                keywords=keywords,
                sentiment=sentiment,
                priority=priority,
                is_active=is_active,
            )
            db.add(template)
            await db.commit()
            await db.refresh(template)
            return {
                "success": True,
                "message": "回复模板创建成功",
                "template": {
                    "id": template.id,
                    "account_id": template.account_id,
                    "template_name": template.template_name,
                    "category": template.category,
                },
            }
    except Exception as e:
        logger.error(f"创建回复模板失败: {e}")
        return {"success": False, "message": f"创建回复模板失败: {e}"}


async def get_reply_templates(
    account_id: int, category: Optional[str] = None
) -> Dict[str, Any]:
    """获取回复模板列表"""
    try:
        async for db in get_db():
            query = select(ReplyTemplate).where(ReplyTemplate.account_id == account_id)
            if category:
                query = query.where(ReplyTemplate.category == category)
            result = await db.execute(query.order_by(ReplyTemplate.priority.desc()))
            templates = result.scalars().all()
            return {
                "success": True,
                "count": len(templates),
                "templates": [
                    {
                        "id": t.id,
                        "template_name": t.template_name,
                        "category": t.category,
                        "content": t.content,
                        "keywords": t.keywords,
                        "priority": t.priority,
                        "is_active": t.is_active,
                    }
                    for t in templates
                ],
            }
    except Exception as e:
        logger.error(f"获取回复模板失败: {e}")
        return {"success": False, "message": f"获取回复模板失败: {e}"}


async def generate_ai_reply(
    comment_content: str,
    reply_style: str = "professional",
    max_length: int = 200,
    include_call_to_action: bool = True,
) -> Dict[str, Any]:
    """生成AI回复（未配置 OPENAI_API_KEY 时回退到规则模板）"""
    api_key = getattr(settings, "OPENAI_API_KEY", None)
    if api_key:
        try:
            from openai import AsyncOpenAI

            client = AsyncOpenAI(
                api_key=api_key,
                base_url=getattr(settings, "OPENAI_BASE_URL", "https://api.openai.com/v1"),
            )
            prompt = (
                f"你是律师账号的评论区助手。请以{reply_style}风格回复以下评论，"
                f"不超过{max_length}字。"
                + ("结尾附一句引导私信咨询的提示。" if include_call_to_action else "")
                + f"\n评论：{comment_content}"
            )
            resp = await client.chat.completions.create(
                model=getattr(settings, "OPENAI_MODEL", "gpt-3.5-turbo"),
                messages=[{"role": "user", "content": prompt}],
                max_tokens=max_length,
            )
            content = (resp.choices[0].message.content or "").strip()
            if content:
                return {
                    "success": True,
                    "source": "openai",
                    "reply_content": content,
                    "category": None,
                    "confidence_score": None,
                }
        except Exception as e:
            logger.error(f"AI生成回复失败，回退到模板: {e}")

    fallback = f"感谢留言！关于您提到的内容，建议私信进一步沟通，我们会尽快回复。"
    if len(fallback) > max_length:
        fallback = fallback[:max_length]
    return {
        "success": True,
        "source": "fallback",
        "reply_content": fallback,
        "category": None,
        "confidence_score": None,
    }


async def send_reply(
    comment_id: int,
    account_id: int,
    reply_content: str,
    template_id: Optional[int] = None,
) -> Dict[str, Any]:
    """创建回复记录（入队 PENDING；平台发送由外部发送器处理）"""
    try:
        async for db in get_db():
            record = ReplyRecord(
                account_id=account_id,
                comment_id=comment_id,
                template_id=template_id,
                reply_content=reply_content,
                reply_type=ReplyType.TEMPLATE.value if template_id else ReplyType.MANUAL.value,
                status=ReplyStatus.PENDING.value,
            )
            db.add(record)
            await db.commit()
            await db.refresh(record)
            return {
                "success": True,
                "message": "回复记录已创建，等待平台发送器处理",
                "record_id": record.id,
                "status": record.status,
            }
    except Exception as e:
        logger.error(f"创建回复记录失败: {e}")
        return {"success": False, "message": f"创建回复记录失败: {e}"}


async def auto_reply_comments(account_id: int, limit: int = 10) -> Dict[str, Any]:
    """为未回复评论按模板生成待发送回复记录"""
    try:
        async for db in get_db():
            template_result = await db.execute(
                select(ReplyTemplate)
                .where(
                    ReplyTemplate.account_id == account_id,
                    ReplyTemplate.is_active == True,  # noqa: E712
                )
                .order_by(ReplyTemplate.priority.desc())
            )
            templates = template_result.scalars().all()
            if not templates:
                return {"success": False, "message": "该账号没有可用的回复模板"}

            comment_result = await db.execute(
                select(CommentData)
                .join(MonitorTask, CommentData.monitor_task_id == MonitorTask.id)
                .where(
                    MonitorTask.account_id == account_id,
                    CommentData.is_replied == False,  # noqa: E712
                    CommentData.is_processed == False,  # noqa: E712
                )
                .order_by(CommentData.created_at.asc())
                .limit(limit)
            )
            comments = comment_result.scalars().all()

            queued = 0
            for comment in comments:
                template = _match_template(templates, comment)
                content = _render_template(template.content if template else "", comment)
                record = ReplyRecord(
                    account_id=account_id,
                    comment_id=comment.id,
                    template_id=template.id if template else None,
                    reply_content=content,
                    reply_type=ReplyType.TEMPLATE.value if template else ReplyType.AUTO.value,
                    status=ReplyStatus.PENDING.value,
                    original_comment=comment.content,
                    original_author=comment.author_name,
                    comment_category=comment.category,
                )
                db.add(record)
                comment.is_processed = True
                if template:
                    template.usage_count = (template.usage_count or 0) + 1
                queued += 1

            await db.commit()
            return {
                "success": True,
                "queued": queued,
                "message": f"已为 {queued} 条评论创建待发送回复记录",
            }
    except Exception as e:
        logger.error(f"自动回复处理失败: {e}")
        return {"success": False, "message": f"自动回复处理失败: {e}"}


def _match_template(templates: List[ReplyTemplate], comment: CommentData) -> Optional[ReplyTemplate]:
    """按评论分类/关键词匹配模板，否则返回优先级最高的模板"""
    for t in templates:
        if comment.category and t.category and t.category == comment.category:
            return t
    for t in templates:
        if t.keywords and any(k in (comment.content or "") for k in t.keywords):
            return t
    return templates[0] if templates else None


def _render_template(content: str, comment: CommentData) -> str:
    if not content:
        return f"感谢留言！关于您提到的问题，建议私信进一步沟通。"
    try:
        return content.format(keyword=(comment.category or ""), author=(comment.author_name or ""))
    except (KeyError, IndexError, ValueError):
        return content


async def process_pending_replies(limit: int = 20) -> Dict[str, Any]:
    """查看待发送回复队列（实际平台发送未在本仓库实现）"""
    try:
        async for db in get_db():
            result = await db.execute(
                select(ReplyRecord)
                .where(ReplyRecord.status == ReplyStatus.PENDING.value)
                .order_by(ReplyRecord.created_at.asc())
                .limit(limit)
            )
            pending = result.scalars().all()
            return {
                "success": True,
                "pending_count": len(pending),
                "message": "本仓库不含平台发送器，以下为待发送记录",
                "records": [
                    {
                        "id": r.id,
                        "account_id": r.account_id,
                        "comment_id": r.comment_id,
                        "reply_content": r.reply_content,
                    }
                    for r in pending
                ],
            }
    except Exception as e:
        logger.error(f"获取待发送回复失败: {e}")
        return {"success": False, "message": f"获取待发送回复失败: {e}"}


async def get_reply_stats(account_id: int, days: int = 30) -> Dict[str, Any]:
    """获取回复统计"""
    try:
        async for db in get_db():
            start_date = datetime.utcnow() - timedelta(days=days)
            result = await db.execute(
                select(ReplyRecord.status, func.count(ReplyRecord.id))
                .where(
                    ReplyRecord.account_id == account_id,
                    ReplyRecord.created_at >= start_date,
                )
                .group_by(ReplyRecord.status)
            )
            distribution = {row[0]: row[1] for row in result.all()}
            total = sum(distribution.values())
            sent = distribution.get(ReplyStatus.SENT.value, 0)
            return {
                "success": True,
                "account_id": account_id,
                "days": days,
                "total_replies": total,
                "successful_replies": sent,
                "pending_replies": distribution.get(ReplyStatus.PENDING.value, 0),
                "failed_replies": distribution.get(ReplyStatus.FAILED.value, 0),
                "reply_distribution": distribution,
            }
    except Exception as e:
        logger.error(f"获取回复统计失败: {e}")
        return {"success": False, "message": f"获取回复统计失败: {e}"}


async def get_recent_replies(
    account_id: int, limit: int = 20, status: Optional[str] = None
) -> Dict[str, Any]:
    """获取最近回复记录"""
    try:
        async for db in get_db():
            query = select(ReplyRecord).where(ReplyRecord.account_id == account_id)
            if status:
                query = query.where(ReplyRecord.status == status)
            result = await db.execute(
                query.order_by(ReplyRecord.created_at.desc()).limit(limit)
            )
            records = result.scalars().all()
            return {
                "success": True,
                "count": len(records),
                "records": [
                    {
                        "id": r.id,
                        "comment_id": r.comment_id,
                        "reply_content": r.reply_content,
                        "status": r.status,
                        "reply_type": r.reply_type,
                        "created_at": r.created_at.isoformat() if r.created_at else None,
                    }
                    for r in records
                ],
            }
    except Exception as e:
        logger.error(f"获取回复记录失败: {e}")
        return {"success": False, "message": f"获取回复记录失败: {e}"}


async def register_reply_tools() -> None:
    """注册智能回复模块工具"""
    try:
        create_template_tool = ToolDefinition(
            name="douyin_create_reply_template",
            description="创建回复模板",
            parameters=[
                ToolParameter(name="account_id", type="integer", description="账号ID", required=True),
                ToolParameter(name="template_name", type="string", description="模板名称", required=True),
                ToolParameter(name="category", type="string", description="分类", required=True),
                ToolParameter(name="content", type="string", description="模板内容", required=True),
                ToolParameter(name="subcategory", type="string", description="子分类", required=False),
                ToolParameter(name="variables", type="array", description="可替换变量", required=False),
                ToolParameter(name="keywords", type="array", description="关键词", required=False),
                ToolParameter(name="sentiment", type="string", description="情感倾向", required=False),
                ToolParameter(name="priority", type="integer", description="优先级", required=False, default=0),
                ToolParameter(name="is_active", type="boolean", description="是否启用", required=False, default=True),
            ],
            category="reply",
            handler=create_reply_template,
        )

        get_templates_tool = ToolDefinition(
            name="douyin_get_reply_templates",
            description="获取回复模板",
            parameters=[
                ToolParameter(name="account_id", type="integer", description="账号ID", required=True),
                ToolParameter(name="category", type="string", description="分类过滤", required=False),
            ],
            category="reply",
            handler=get_reply_templates,
        )

        ai_reply_tool = ToolDefinition(
            name="douyin_generate_ai_reply",
            description="生成AI回复",
            parameters=[
                ToolParameter(name="comment_content", type="string", description="评论内容", required=True),
                ToolParameter(name="reply_style", type="string", description="回复风格", required=False, default="professional"),
                ToolParameter(name="max_length", type="integer", description="最大长度", required=False, default=200),
                ToolParameter(name="include_call_to_action", type="boolean", description="包含行动召唤", required=False, default=True),
            ],
            category="reply",
            handler=generate_ai_reply,
        )

        send_reply_tool = ToolDefinition(
            name="douyin_send_reply",
            description="创建回复记录（入队待发送）",
            parameters=[
                ToolParameter(name="comment_id", type="integer", description="评论数据库ID", required=True),
                ToolParameter(name="account_id", type="integer", description="账号ID", required=True),
                ToolParameter(name="reply_content", type="string", description="回复内容", required=True),
                ToolParameter(name="template_id", type="integer", description="模板ID", required=False),
            ],
            category="reply",
            handler=send_reply,
        )

        auto_reply_tool = ToolDefinition(
            name="douyin_auto_reply_comments",
            description="为未回复评论按模板生成待发送回复",
            parameters=[
                ToolParameter(name="account_id", type="integer", description="账号ID", required=True),
                ToolParameter(name="limit", type="integer", description="处理数量上限", required=False, default=10),
            ],
            category="reply",
            handler=auto_reply_comments,
        )

        pending_tool = ToolDefinition(
            name="douyin_process_pending_replies",
            description="查看待发送回复队列",
            parameters=[
                ToolParameter(name="limit", type="integer", description="返回数量限制", required=False, default=20),
            ],
            category="reply",
            handler=process_pending_replies,
        )

        stats_tool = ToolDefinition(
            name="douyin_get_reply_stats",
            description="获取回复统计",
            parameters=[
                ToolParameter(name="account_id", type="integer", description="账号ID", required=True),
                ToolParameter(name="days", type="integer", description="统计天数", required=False, default=30),
            ],
            category="reply",
            handler=get_reply_stats,
        )

        recent_tool = ToolDefinition(
            name="douyin_get_recent_replies",
            description="获取回复记录",
            parameters=[
                ToolParameter(name="account_id", type="integer", description="账号ID", required=True),
                ToolParameter(name="limit", type="integer", description="返回数量限制", required=False, default=20),
                ToolParameter(name="status", type="string", description="状态过滤", required=False),
            ],
            category="reply",
            handler=get_recent_replies,
        )

        tools = [
            create_template_tool,
            get_templates_tool,
            ai_reply_tool,
            send_reply_tool,
            auto_reply_tool,
            pending_tool,
            stats_tool,
            recent_tool,
        ]
        for tool in tools:
            tool_registry.register_tool(tool)
        logger.info(f"回复模块工具注册完成，共注册 {len(tools)} 个工具")
    except Exception as e:
        logger.error(f"注册回复工具失败: {e}")
        raise
