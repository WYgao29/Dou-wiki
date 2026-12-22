import sqlite3
from contextlib import closing

import pytest

from douyin_wiki import state_upgrade
from douyin_wiki.database import SCHEMA, Database
from douyin_wiki.errors import JobStateError


@pytest.mark.parametrize(
    ("table", "additions"),
    [
        ("research_topics", ["creation_digest TEXT"]),
        (
            "topic_artifacts",
            [
                "note_type TEXT NOT NULL DEFAULT 'review' CHECK(note_type IN ('review','memo'))",
                "open_questions_json TEXT NOT NULL DEFAULT '[]'",
            ],
        ),
    ],
)
def test_only_known_v16_topic_column_orders_are_migratable(table, additions):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        query = f"PRAGMA table_info({table})"
        fresh = db.execute(query).fetchall()
        matches = state_upgrade._matches_v16_layout
        assert matches(table, fresh, fresh)
        for column in additions:
            db.execute(f"ALTER TABLE {table} DROP COLUMN {column.split()[0]}")
        assert not matches(table, db.execute(query).fetchall(), fresh)
        for column in additions:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
        upgraded = db.execute(query).fetchall()
        assert upgraded != fresh and matches(table, upgraded, fresh)
        assert not matches("jobs", upgraded, fresh)
        swapped = [upgraded[1], upgraded[0], *upgraded[2:]]
        assert not matches(table, [(i, *row[1:]) for i, row in enumerate(swapped)], fresh)
        invalid = [*upgraded[:-1], (*upgraded[-1][:2], "BLOB", *upgraded[-1][3:])]
        assert not matches(table, invalid, fresh)
        db.execute(f"ALTER TABLE {table} ADD COLUMN unexpected TEXT")
        assert not matches(table, db.execute(query).fetchall(), fresh)


def test_old_connection_and_wrong_epoch_cannot_write(config):
    db = Database(config.database_path)
    db.initialize()
    db.set_index_metadata("test", "original")
    with closing(sqlite3.connect(db.path)) as conn:
        with pytest.raises(sqlite3.OperationalError, match="douku_epoch"):
            conn.execute("UPDATE index_metadata SET value='unexpected'")
        conn.rollback()
        conn.create_function("douku_epoch", 0, lambda: "retired")
        with pytest.raises(sqlite3.IntegrityError, match="incompatible"):
            conn.execute("DELETE FROM index_metadata")
    assert db.get_index_metadata("test") == "original"
    with db.connect() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE state_runtime SET mode='maintenance'")
    with pytest.raises(JobStateError, match="维护"):
        state_upgrade.set_mode(config.vault_path, "maintenance", quiescent=lambda: True)


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TRIGGER guard_jobs_v17_UPDATE",
        "CREATE VIEW jobs AS SELECT * FROM jobs_v17",
        "DROP TABLE favorites_daily_reads",
    ],
)
def test_damaged_guards_rejected_before_writes(config, sql):
    db = Database(config.database_path)
    db.initialize()
    with db.connect() as conn:
        conn.execute(sql)
    with pytest.raises(JobStateError):
        db.set_index_metadata("test", "new")
    with pytest.raises(JobStateError):
        Database(db.path).initialize()


def test_pending_file_operation_blocks_maintenance(config):
    db = Database(config.database_path)
    db.initialize()
    del db
    intent = config.database_path.parent / "file-publication"
    intent.mkdir()
    (intent / "intent.json").write_text("uncommitted")
    with pytest.raises(JobStateError, match="文件发布"):
        state_upgrade.set_mode(config.vault_path, "maintenance", quiescent=lambda: True)
    assert (intent / "intent.json").read_text() == "uncommitted"


@pytest.mark.parametrize(
    "pending", ["daily-publications/2026-12-20/prior", "trash/entries/item/manifest.json"]
)
def test_pending_vault_writes_prevent_a_mode_switch(config, pending):
    db = Database(config.database_path)
    db.initialize()
    del db
    path = config.database_path.parent / pending
    path.parent.mkdir(parents=True)
    path.write_text('{"phase":"restoring"}')
    with pytest.raises(JobStateError):
        state_upgrade.set_mode(config.vault_path, "maintenance", quiescent=lambda: True)
    assert path.read_text() == '{"phase":"restoring"}'
    Database(config.database_path).initialize()


def test_lazy_connections_and_readonly_sessions_participate_in_maintenance(config):
    db = Database(config.database_path)
    db.initialize()
    del db
    root = config.vault_path
    lazy = Database(config.database_path)
    with lazy.connect(), pytest.raises(JobStateError):
        state_upgrade.set_mode(root, "maintenance", quiescent=lambda: True)
    del lazy
    state_upgrade.set_mode(root, "maintenance", quiescent=lambda: True)
    with state_upgrade.readonly(root), pytest.raises(JobStateError):
        state_upgrade.set_mode(root, "active", quiescent=lambda: True)
    state_upgrade.set_mode(root, "active", quiescent=lambda: True)
    Database(config.database_path).initialize()
