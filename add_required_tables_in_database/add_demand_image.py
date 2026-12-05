#!/usr/bin/env python3
"""
Demand picture (optional):
- demands.image_url: Cloudinary URL of the article picture the customer showed /
  the cashier took. NULL = no picture (old demands stay NULL).

Runs on every branch database (schemas must stay identical). Idempotent.
"""
import asyncio
import os

import asyncpg
from dotenv import load_dotenv

load_dotenv()

DB_ENVS = ["DATABASE_URL", "DATABASE_URL_KARIMABAD"]


async def migrate(env: str, url: str):
    if url.startswith("postgresql+asyncpg"):
        url = url.replace("postgresql+asyncpg://", "postgresql://", 1)
    conn = await asyncpg.connect(url)
    try:
        exists = await conn.fetchval("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'demands' AND column_name = 'image_url'
            );
        """)
        if exists:
            print(f"[{env}] demands.image_url already exists")
            return
        await conn.execute("ALTER TABLE demands ADD COLUMN image_url VARCHAR(500);")
        print(f"[{env}] Added demands.image_url")
    finally:
        await conn.close()


async def main():
    for env in DB_ENVS:
        url = os.getenv(env)
        if not url:
            print(f"[{env}] not set - skipped")
            continue
        try:
            await migrate(env, url)
        except Exception as e:
            print(f"[{env}] FAILED: {e}")
            raise


if __name__ == "__main__":
    asyncio.run(main())
