#!/usr/bin/env python3
"""
数据库初始化脚本
"""

import asyncio
import sys
from pathlib import Path

# 添加项目根目录到Python路径
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from src.config.database import db_config
from src.config.settings import settings
from loguru import logger

async def _migrate_legacy_unique_indexes():
    """将旧版单列唯一索引（全局唯一）无损升级为 (monitor_task_id, id) 复合唯一索引"""
    if not settings.DATABASE_URL.startswith("sqlite"):
        return
    from sqlalchemy import text

    async with db_config.engine.begin() as conn:
        for old_idx, new_idx, table, cols in (
            ("ix_video_data_video_id", "uq_video_task", "video_data", "(monitor_task_id, video_id)"),
            ("ix_comment_data_comment_id", "uq_comment_task", "comment_data", "(monitor_task_id, comment_id)"),
        ):
            row = await conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type='index' AND name=:n"), {"n": old_idx}
            )
            sql = row.scalar_one_or_none()
            if sql and "UNIQUE" in sql.upper():
                await conn.execute(text(f"DROP INDEX IF EXISTS {old_idx}"))
            await conn.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {new_idx} ON {table} {cols}"))

async def init_database():
    """初始化数据库"""
    try:
        print("初始化数据库...")
        
        # 初始化数据库连接
        db_config.initialize()
        
        # 创建所有表并执行索引迁移
        await db_config.create_tables()
        await _migrate_legacy_unique_indexes()
        
        print("数据库初始化完成")
        
    except Exception as e:
        logger.error(f"数据库初始化失败: {e}")
        print(f"数据库初始化失败: {e}")
        sys.exit(1)

def main():
    """主函数"""
    print("抖音律师MCP工具 - 数据库初始化")
    print(f"数据库URL: {settings.DATABASE_URL[:50]}...")
    
    # 运行初始化
    asyncio.run(init_database())

if __name__ == "__main__":
    main()
