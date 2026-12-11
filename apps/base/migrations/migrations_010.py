"""Record isolated presign namespaces and potentially in-flight copies."""
from tortoise import connections


async def migrate():
    conn = connections.get("default")
    _, rows = await conn.execute_query("PRAGMA table_info(presignuploadsession)")
    columns = {row[1] for row in rows}
    if "presign_namespace" not in columns:
        await conn.execute_query(
            "ALTER TABLE presignuploadsession ADD COLUMN presign_namespace VARCHAR(512)"
        )
    if "staging_key" not in columns:
        await conn.execute_query(
            "ALTER TABLE presignuploadsession ADD COLUMN staging_key VARCHAR(1024)"
        )
    await conn.execute_script("""
        CREATE TABLE IF NOT EXISTS presignuploadattempt (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            upload_id VARCHAR(36) NOT NULL,
            owner VARCHAR(32) NOT NULL UNIQUE,
            object_key VARCHAR(1024) NOT NULL,
            size BIGINT NOT NULL,
            copy_completed INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_presignattempt_upload_id ON presignuploadattempt (upload_id);
        CREATE INDEX IF NOT EXISTS idx_presignattempt_created_at ON presignuploadattempt (created_at);
    """)
    _, attempt_rows = await conn.execute_query("PRAGMA table_info(presignuploadattempt)")
    if "copy_completed" not in {row[1] for row in attempt_rows}:
        await conn.execute_query(
            "ALTER TABLE presignuploadattempt ADD COLUMN copy_completed INTEGER NOT NULL DEFAULT 0"
        )
