"""Small key/value settings kept in the database, so they survive server restarts and sleep.

The table has its own metadata and is created the first time a setting is saved.
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Column, DateTime, String, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import declarative_base

SettingsBase = declarative_base()


class AppSetting(SettingsBase):
    __tablename__ = "app_settings"

    key = Column(String, primary_key=True)
    value = Column(String, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


async def get_setting(db: AsyncSession, key: str) -> Optional[str]:
    conn = await db.connection()
    if not await conn.run_sync(lambda c: inspect(c).has_table(AppSetting.__tablename__)):
        return None
    res = await db.execute(select(AppSetting.value).where(AppSetting.key == key))
    return res.scalar_one_or_none()


async def save_setting(db: AsyncSession, key: str, value: str) -> None:
    conn = await db.connection()
    await conn.run_sync(lambda c: AppSetting.__table__.create(c, checkfirst=True))
    await db.merge(AppSetting(key=key, value=value))
    await db.commit()
