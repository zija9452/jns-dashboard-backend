#!/usr/bin/env python3
"""
Typo-tolerant product search (src/utils/product_search.py):
- Installs the pg_trgm extension (word_similarity for spelling mistakes).
- Adds trigram GIN indexes on products.name and shop_orders.product_name so the
  word searches (ILIKE '%word%') and the fuzzy fallback stay fast.

Runs on every branch database (schemas must stay identical). Idempotent.
"""
import asyncio
import os

import asyncpg
from dotenv import load_dotenv

load_dotenv()

DB_ENVS = ["DATABASE_URL", "DATABASE_URL_KARIMABAD"]

STATEMENTS = [
    "CREATE EXTENSION IF NOT EXISTS pg_trgm;",
    "CREATE INDEX IF NOT EXISTS ix_products_name_trgm ON products USING gin (name gin_trgm_ops);",
    "CREATE INDEX IF NOT EXISTS ix_shop_orders_product_name_trgm ON shop_orders USING gin (product_name gin_trgm_ops);",
]


async def migrate(env: str, url: str):
    if url.startswith("postgresql+asyncpg"):
        url = url.replace("postgresql+asyncpg://", "postgresql://", 1)
    conn = await asyncpg.connect(url)
    try:
        async with conn.transaction():
            for sql in STATEMENTS:
                await conn.execute(sql)
                print(f"[{env}] OK: {sql}")
        version = await conn.fetchval("SELECT extversion FROM pg_extension WHERE extname = 'pg_trgm'")
        print(f"[{env}] pg_trgm version {version}")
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


if __name__ == "__main__":
    asyncio.run(main())
