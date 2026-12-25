from tortoise import connections


async def create_upload_chunk_and_update_file_codes_table():
    conn = connections.get("default")
    # SQLite executescript 可能在迁移登记前已提交了部分 DDL。
    columns = {row[1] for row in (await conn.execute_query('PRAGMA table_info("filecodes")'))[1]}
    for name, definition in (
        ("file_hash", "VARCHAR(128)"),
        ("is_chunked", "BOOL NOT NULL DEFAULT False"),
        ("upload_id", "VARCHAR(128)"),
    ):
        if name not in columns:
            await conn.execute_query(f'ALTER TABLE "filecodes" ADD "{name}" {definition}')
    await conn.execute_script(
        """
        CREATE TABLE IF NOT EXISTS "uploadchunk" (
            id  INTEGER  not null   primary key autoincrement,
            "upload_id" VARCHAR(36) NOT NULL,
            "chunk_index" INT NOT NULL,
            "chunk_hash" VARCHAR(128) NOT NULL,
            "total_chunks" INT NOT NULL,
            "file_size" BIGINT NOT NULL,
            "chunk_size" INT NOT NULL,
            "created_at" TIMESTAMPTZ NOT NULL,
            "file_name" VARCHAR(255) NOT NULL,
            "completed" BOOL NOT NULL
        );
    """
    )


async def migrate():
    await create_upload_chunk_and_update_file_codes_table()
