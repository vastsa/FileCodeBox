"""Add direct-confirmation ownership and durable result metadata."""
from tortoise import connections


async def migrate():
    conn = connections.get("default")
    _, rows = await conn.execute_query("PRAGMA table_info(presignuploadsession)")
    columns = {row[1] for row in rows}
    # Check each column independently: a crash can occur between ALTERs and
    # registration of the migration by the startup migration runner.
    if "confirm_owner" not in columns:
        await conn.execute_query(
            "ALTER TABLE presignuploadsession ADD COLUMN confirm_owner VARCHAR(32)"
        )
    if "result_file_id" not in columns:
        await conn.execute_query(
            "ALTER TABLE presignuploadsession ADD COLUMN result_file_id INTEGER"
        )
