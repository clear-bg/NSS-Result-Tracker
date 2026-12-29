"""大会固有のコードの入口(Issue #522)。

大会ごとの独自ルール・表示は`nss_tracker.tournaments.<大会ID>`パッケージに置き、ここの
MODULESに1行足すと、テーブルの作成・試合の保存・ページの登録から呼ばれる。終わった大会の
コードも残す(過去の部屋を見返すため)。

パッケージが持つもの:
- CODE: 大会ID(`tournaments.code`)
- ensure_schema(conn): 独自テーブルを作る。名前は`tournament_<大会ID>_`で始める。match_id列を
  持つテーブルは、試合の削除・試合IDのずらし(Issue #489)で自動的に一緒に扱われる
- on_match_saved(conn, match_id): 試合を保存した後に呼ばれる(どの試合でも呼ばれる)
- register_routes(app, context): ページ・OBSウィジェットを登録する
- OVERLAY_LABELS: 登録する/overlay/xxxの表示名
- ADMIN_LINKS: /adminに並べるページ((パス, 表示名)の並び)
- room_page(room_id): 部屋ごとの独自ページ((パス, 表示名)。無ければNone)
- OBS_SCENES: この大会の部屋を選んでいる間に使うOBSのシーン(TournamentObsScenes、無ければNone。
  tournament_scenes.py参照)

このモジュールはdb.pyからimportされるため、各パッケージのトップレベルではdb.py・web/を
importしない(ページのコードはregister_routesの中でimportする)。
"""

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from nss_tracker.tournaments import zankyo_01
from nss_tracker.tournaments.obs_scenes import TournamentObsScenes

MODULES = (zankyo_01,)


@dataclass(frozen=True)
class WebContext:
    """ページの登録に渡す、web/server.pyの共通処理(循環importを避けるため引数で渡す)。"""

    db_path: Path
    connect: Callable[[Path], sqlite3.Connection]
    static_asset_version: Callable[[str], str]
    overlay_debug_bg_style: Callable
    room_team_colors: Callable[[Optional[str], list], dict]


def obs_scenes(conn: sqlite3.Connection, tournament_id: int) -> Optional[TournamentObsScenes]:
    """大会専用のOBSのシーン。持たない大会ならNone。"""
    row = conn.execute("SELECT code FROM tournaments WHERE id = ?", (tournament_id,)).fetchone()
    for module in MODULES:
        if row is not None and module.CODE == row[0]:
            return module.OBS_SCENES
    return None


def room_page(code: Optional[str], room_id: int) -> Optional[dict]:
    """大会の部屋の独自ページへのリンク。独自ページの無い大会ならNone。"""
    for module in MODULES:
        if module.CODE == code:
            path, label = module.room_page(room_id)
            return {"path": path, "label": label}
    return None
