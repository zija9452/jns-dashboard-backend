#!/usr/bin/env python3
"""
Demand pictures (multiple, max 5):
- demands.image_urls: JSONB array of Cloudinary URLs, default [].
- Old single pictures (demands.image_url) are copied into image_urls.
  image_url itself is left as it is (not dropped) so old code keeps working
  until the new code is deployed; the new code no longer reads it.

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
        async with conn.transaction():
            exists = await conn.fetchval("""
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'demands' AND column_name = 'image_urls'
                );
            """)
            if exists:
                print(f"[{env}] demands.image_urls already exists")
            else:
                await conn.execute(
                    "ALTER TABLE demands ADD COLUMN image_urls JSONB NOT NULL DEFAULT '[]'::jsonb;"
                )
                print(f"[{env}] Added demands.image_urls")

            # Copy old single picture in (only where image_urls is still empty)
            copied = await conn.execute("""
                UPDATE demands
                SET image_urls = jsonb_build_array(image_url)
                WHERE image_url IS NOT NULL AND image_url <> ''
                  AND image_urls = '[]'::jsonb;
            """)
            print(f"[{env}] Copied old pictures: {copied}")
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
