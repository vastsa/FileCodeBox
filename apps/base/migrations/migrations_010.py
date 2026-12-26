from tortoise import connections

# Phase 4 columns: client-side E2EE metadata & true burn-after-reading flags.
# Idempotent ALTER TABLE checks so upgrades and reruns are always safe.


async def _existing_columns(conn, table: str) -> set[str]:
    result = await conn.execute_query(f"PRAGMA table_info({table})")
    rows = result[1] if result and len(result) > 1 else []
    return {row[1] for row in rows}


async def _add_column_if_missing(conn, table: str, column: str, ddl: str) -> None:
    cols = await _existing_columns(conn, table)
    if column not in cols:
        await conn.execute_query(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


async def migrate():
    conn = connections.get("default")
    await _add_column_if_missing(conn, "filecodes", "is_encrypted", "BOOL NOT NULL DEFAULT 0")
    await _add_column_if_missing(conn, "filecodes", "enc_meta", "TEXT")
    await _add_column_if_missing(conn, "filecodes", "burn_after_view", "BOOL NOT NULL DEFAULT 0")
    await _add_column_if_missing(conn, "parcels", "is_encrypted", "BOOL NOT NULL DEFAULT 0")
    await _add_column_if_missing(conn, "parcels", "enc_meta", "TEXT")
