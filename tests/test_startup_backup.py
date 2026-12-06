"""起動時のDBの自動バックアップ(Issue #481)のテスト。"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from nss_tracker.database import startup_backup
from nss_tracker.database.startup_backup import backup_on_startup, startup_backup_path
from nss_tracker.timeutil import JST

_NOW = datetime(2026, 12, 6, 19, 30, 12, tzinfo=JST)


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (v INTEGER)")
    conn.execute("INSERT INTO t VALUES (42)")
    conn.commit()
    conn.close()


def test_backup_copies_database_contents(tmp_path: Path) -> None:
    db_path = tmp_path / "nss_tracker.db"
    _make_db(db_path)

    dest = backup_on_startup(db_path, _NOW)

    assert dest == tmp_path / "backups" / "nss_tracker_startup_20261206_193012.db"
    conn = sqlite3.connect(dest)
    assert conn.execute("SELECT v FROM t").fetchall() == [(42,)]
    conn.close()


def test_backup_does_not_run_migrations_on_source(tmp_path: Path) -> None:
    # 素の接続で読むため、元のDBにもバックアップにもアプリのテーブルは作られない
    db_path = tmp_path / "nss_tracker.db"
    _make_db(db_path)

    dest = backup_on_startup(db_path, _NOW)

    for path in (db_path, dest):
        conn = sqlite3.connect(path)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        conn.close()
        assert tables == {"t"}


def test_no_backup_when_database_does_not_exist(tmp_path: Path) -> None:
    db_path = tmp_path / "nss_tracker.db"

    assert backup_on_startup(db_path, _NOW) is None
    assert not db_path.exists()
    assert not (tmp_path / "backups").exists()


def test_failure_is_logged_and_does_not_raise(tmp_path: Path, monkeypatch, caplog) -> None:
    db_path = tmp_path / "nss_tracker.db"
    _make_db(db_path)

    def _fail(conn, dest):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(startup_backup, "backup_database", _fail)
    with caplog.at_level(logging.WARNING, logger="nss_tracker.database"):
        assert backup_on_startup(db_path, _NOW) is None
    assert "バックアップに失敗しました" in caplog.text


def test_keeps_only_latest_startup_backups(tmp_path: Path) -> None:
    db_path = tmp_path / "nss_tracker.db"
    _make_db(db_path)
    times = [_NOW + timedelta(hours=i) for i in range(5)]

    for t in times:
        backup_on_startup(db_path, t, max_backups=3)

    remaining = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert remaining == sorted(startup_backup_path(db_path, t).name for t in times[2:])


def test_retention_ignores_other_backups(tmp_path: Path) -> None:
    # 記録漏れ試合の追加(Issue #489)の直前に取ったものや、手で取ったものは消さない
    db_path = tmp_path / "nss_tracker.db"
    _make_db(db_path)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    others = [
        backup_dir / "nss_tracker_20200101_000000_before_match_entry.db",
        backup_dir / "nss_tracker_20200101_000000_before_session81_fix.db",
    ]
    for other in others:
        other.write_bytes(b"")

    for i in range(3):
        backup_on_startup(db_path, _NOW + timedelta(hours=i), max_backups=1)

    assert all(other.exists() for other in others)
    assert len(list(backup_dir.glob("nss_tracker_startup_*.db"))) == 1
