"""起動時のDBの自動バックアップ(Issue #481)。

起動のたびに、マイグレーション(`db.connect()`)より前のDBの中身を
`backups/{DBファイル名}_startup_{起動時刻(JST)}.db`へ丸ごと複製する。マイグレーションの
不具合や、/health-check・手動SQLでの操作ミスでデータが壊れたときに戻すためのもの。

- 複製はSQLiteのオンラインバックアップAPI(`db.backup_database()`、Issue #489と共用)で行う。
  マイグレーションを走らせないよう、`db.connect()`ではなく素の接続を開いて読む
- 古いものから消し、直近`MAX_STARTUP_BACKUPS`件だけを残す。消す対象は起動時のバックアップ
  (`_startup_`の付いたもの)だけで、記録漏れ試合の追加(Issue #489)の直前に取ったものや
  手で取ったものは消さない
- バックアップ・古いものの削除に失敗しても起動は止めない(WARNINGログのみ)。
  検知・記録という本来の機能を止めてまで守るものではないため
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from nss_tracker.database.db import backup_database

_logger = logging.getLogger("nss_tracker.database")

# DBファイルと同じフォルダの下に置く(記録漏れ試合の追加のバックアップと同じ場所)
BACKUP_DIR_NAME = "backups"
# 残す世代数。DBは1.4MB程度(2026-12時点)のため30世代でも40MB程度に収まる。
# 配信の前後で何度か起動し直しても、1週間程度前までは遡れる数にした
MAX_STARTUP_BACKUPS = 30
_STARTUP_MARKER = "_startup_"


def startup_backup_path(db_path: Path, now: datetime) -> Path:
    """起動時刻nowのバックアップの保存先を返す。"""
    timestamp = now.strftime("%Y%m%d_%H%M%S")
    return db_path.parent / BACKUP_DIR_NAME / f"{db_path.stem}{_STARTUP_MARKER}{timestamp}.db"


def backup_on_startup(db_path: Path, now: datetime, max_backups: int = MAX_STARTUP_BACKUPS) -> Optional[Path]:
    """DBを複製し、古い起動時のバックアップを消す。複製できたらその保存先を返す。

    DBファイルがまだ無い(初回起動)場合と、複製に失敗した場合はNoneを返す。
    """
    if not db_path.exists():
        _logger.info("DBファイルがまだ無いため、起動時のバックアップは取りません: %s", db_path)
        return None
    dest = startup_backup_path(db_path, now)
    try:
        # 読むだけなので読み取り専用で開く(誤ってDBを作り変えないため)
        source = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            backup_database(source, dest)
        finally:
            source.close()
    except Exception:
        _logger.warning("起動時のDBのバックアップに失敗しました。バックアップ無しで起動を続けます", exc_info=True)
        return None
    _logger.info("起動時にDBをバックアップしました: %s", dest)
    _remove_old_startup_backups(dest.parent, db_path.stem, max_backups)
    return dest


def _remove_old_startup_backups(backup_dir: Path, db_stem: str, max_backups: int) -> None:
    # ファイル名の時刻が「年月日_時分秒」の順のため、名前順がそのまま古い順になる
    backups = sorted(backup_dir.glob(f"{db_stem}{_STARTUP_MARKER}*.db"))
    for old in backups[: max(len(backups) - max_backups, 0)]:
        try:
            old.unlink()
        except OSError:
            _logger.warning("古い起動時のバックアップを削除できませんでした: %s", old, exc_info=True)
        else:
            _logger.debug("古い起動時のバックアップを削除しました: %s", old)
