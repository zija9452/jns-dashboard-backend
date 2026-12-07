#!/usr/bin/env python3
"""
Cashier comment on online payments (Payments Record, issue 4):
- cashier_comment: the cashier's explanation of the pay slip (amount difference etc.)
- cashier_comment_by / cashier_comment_at: who wrote it and when
- Lock is decided by the status (maker-checker): open while MISSING / REJECTED,
  locked while PENDING / APPROVED. The early cashier_comment_locked column is dropped.

The Admin / Sales comment stays in the existing `notes` column.

Runs on every branch database (schemas must stay identical). Idempotent.
"""
import asyncio
import os

import asyncpg
from dotenv import load_dotenv

load_dotenv()

DB_ENVS = ["DATABASE_URL", "DATABASE_URL_KARIMABAD"]

STATEMENTS = [
    "ALTER TABLE payment_proofs ADD COLUMN IF NOT EXISTS cashier_comment VARCHAR(500) NULL;",
    "ALTER TABLE payment_proofs ADD COLUMN IF NOT EXISTS cashier_comment_by UUID NULL REFERENCES users(id);",
    "ALTER TABLE payment_proofs ADD COLUMN IF NOT EXISTS cashier_comment_at TIMESTAMP NULL;",
    "ALTER TABLE payment_proofs DROP COLUMN IF EXISTS cashier_comment_locked;",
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
        cols = await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'payment_proofs' AND column_name LIKE 'cashier_comment%' ORDER BY 1"
        )
        print(f"[{env}] columns: {[c['column_name'] for c in cols]}")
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
