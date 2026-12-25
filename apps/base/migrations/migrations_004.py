from tortoise import connections


async def add_save_path_to_uploadchunk():
    conn = connections.get("default")
    columns = await conn.execute_query('PRAGMA table_info("uploadchunk")')
    if any(row[1] == "save_path" for row in columns[1]):
        return
    await conn.execute_script(
        """
        ALTER TABLE uploadchunk ADD COLUMN save_path VARCHAR(512) NULL;
        """
    )


async def migrate():
    await add_save_path_to_uploadchunk()
