from tortoise import connections


async def migrate():
    conn = connections.get("default")
    await conn.execute_script(
        """
        CREATE TABLE IF NOT EXISTS uploadgrant (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            code_hash VARCHAR(64) NOT NULL UNIQUE,
            code_hint VARCHAR(16) NOT NULL,
            note VARCHAR(100) NOT NULL DEFAULT '',
            expires_at TIMESTAMP NOT NULL,
            max_uses INT NOT NULL,
            used_count INT NOT NULL DEFAULT 0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_uploadgrant_expires_at
            ON uploadgrant (expires_at);
        """
    )
