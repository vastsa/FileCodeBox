from tortoise import connections

# Phase 2 tables: multi-file parcels and reverse collect boxes.
# Idempotent CREATE TABLE IF NOT EXISTS statements matching apps/base/models.py.


async def migrate():
    conn = connections.get("default")
    await conn.execute_script(
        """
        CREATE TABLE IF NOT EXISTS parcels (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            code VARCHAR(255) NOT NULL UNIQUE,
            title VARCHAR(255) NOT NULL DEFAULT '',
            note TEXT,
            total_size BIGINT NOT NULL DEFAULT 0,
            file_count INT NOT NULL DEFAULT 0,
            expired_at TIMESTAMP,
            expired_count INT NOT NULL DEFAULT -1,
            used_count INT NOT NULL DEFAULT 0,
            status VARCHAR(20) NOT NULL DEFAULT 'draft',
            draft_token_hash VARCHAR(64),
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_parcels_code ON parcels (code);
        CREATE INDEX IF NOT EXISTS idx_parcels_expired_at ON parcels (expired_at);
        CREATE INDEX IF NOT EXISTS idx_parcels_status ON parcels (status);
        CREATE INDEX IF NOT EXISTS idx_parcels_created_at ON parcels (created_at);

        CREATE TABLE IF NOT EXISTS parcelitems (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            parcel_id INT NOT NULL,
            file_name VARCHAR(255) NOT NULL,
            prefix VARCHAR(255) NOT NULL DEFAULT '',
            suffix VARCHAR(255) NOT NULL DEFAULT '',
            uuid_file_name VARCHAR(255) NOT NULL,
            file_path VARCHAR(255) NOT NULL,
            size BIGINT NOT NULL DEFAULT 0,
            content_type VARCHAR(128) NOT NULL DEFAULT 'application/octet-stream',
            sort_order INT NOT NULL DEFAULT 0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_parcelitems_parcel_id ON parcelitems (parcel_id);

        CREATE TABLE IF NOT EXISTS collectboxes (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            drop_code VARCHAR(64) NOT NULL UNIQUE,
            manage_token_hash VARCHAR(64) NOT NULL UNIQUE,
            title VARCHAR(120) NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            max_files INT NOT NULL DEFAULT 20,
            max_file_size BIGINT NOT NULL DEFAULT 0,
            allowed_exts TEXT NOT NULL DEFAULT '[]',
            submitted_count INT NOT NULL DEFAULT 0,
            total_size BIGINT NOT NULL DEFAULT 0,
            expires_at TIMESTAMP,
            is_closed BOOL NOT NULL DEFAULT 0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_collectboxes_drop_code ON collectboxes (drop_code);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_collectboxes_manage_token_hash ON collectboxes (manage_token_hash);
        CREATE INDEX IF NOT EXISTS idx_collectboxes_expires_at ON collectboxes (expires_at);
        CREATE INDEX IF NOT EXISTS idx_collectboxes_is_closed ON collectboxes (is_closed);
        CREATE INDEX IF NOT EXISTS idx_collectboxes_created_at ON collectboxes (created_at);

        CREATE TABLE IF NOT EXISTS collectsubmissions (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            box_id INT NOT NULL,
            file_name VARCHAR(255) NOT NULL DEFAULT '',
            prefix VARCHAR(255) NOT NULL DEFAULT '',
            suffix VARCHAR(255) NOT NULL DEFAULT '',
            uuid_file_name VARCHAR(255),
            file_path VARCHAR(255),
            text TEXT,
            size BIGINT NOT NULL DEFAULT 0,
            content_type VARCHAR(128) NOT NULL DEFAULT 'application/octet-stream',
            sender_note VARCHAR(200) NOT NULL DEFAULT '',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_collectsubmissions_box_id ON collectsubmissions (box_id);
        CREATE INDEX IF NOT EXISTS idx_collectsubmissions_created_at ON collectsubmissions (created_at);
        """
    )
