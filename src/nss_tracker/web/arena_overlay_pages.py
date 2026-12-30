"""アリーナの配信画面の枠(/overlay/arena、Issue #571、見た目はIssue #578)。

1920x1080の1枚のページで、OBSではこの上にゲーム画面を重ねる(位置はGAME_AREA。変えるときはOBS側も
揃える)。ゲームは左上に置き、右の列にロゴ・自分の順位・8人の勝利数の表、下の帯に何試合目か・
14試合の自分の勝敗・勝ち数と負け数・時計を出す。見た目はモックアップでユーザーと決めた。

- **他の参加者の名前は出さない**(ユーザー要望)。JSONにも入れない。順位と勝利数は名前なしで出す
- /adminでアリーナの部屋を選んでいる間だけ勝敗・順位を出す(選んでいなければロゴと時計だけ)。
- ロゴの画像(static/local/arena_logo.png)は手元だけに置き、gitで管理しない。無ければ場所を空ける
  `?debug_bg=1`のときは最新のアリーナの部屋を出し、ゲームを置く位置に文字を入れる
- `<body>`を差し替える他のウィジェットと違い、JSON(`/api/arena/overlay`)を1秒ごとに読んで値だけを
  書き換える(時計が動いているため)
"""

import sqlite3
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, Request
from fastapi.templating import Jinja2Templates

from nss_tracker import private_room
from nss_tracker.arena import core
from nss_tracker.arena.own_record import own_record
from nss_tracker.config import get_room_type
from nss_tracker.database import arena_rooms as arena_room_db

# ゲーム画面を置く位置(左, 上, 幅, 高さ)
GAME_AREA = (0, 0, 1632, 918)
REFRESH_INTERVAL_MS = 1000
_LOGO = "local/arena_logo.png"
_LOGO_PATH = Path(__file__).parent / "static" / _LOGO


def _selected_room_id() -> Optional[int]:
    selection = private_room.get_arena_selection()
    return selection.room_id if selection is not None and get_room_type() == "private" else None


def _state(conn: sqlite3.Connection, room_id: int) -> Optional[dict]:
    room, live = arena_room_db.fetch_room_with_live(conn, room_id)
    if room is None:
        return None
    own_slot = arena_room_db.fetch_own_player(conn, room_id).slot
    record = own_record(
        room.winners, room.manual_winners, room.auto.last_round, live.round_no if live else None, own_slot
    )
    return {
        "current": record.current,
        "cells": list(record.cells),
        "wins": record.wins if own_slot is not None else None,
        "losses": record.losses if own_slot is not None else None,
        "rank": record.rank,
        "standings": [{"rank": row.rank, "wins": row.wins, "own": row.is_own} for row in record.standings],
    }


def register_routes(
    app: FastAPI,
    db_path: Path,
    templates: Jinja2Templates,
    static_asset_version: Callable[[str], str],
    connect: Callable[[Path], sqlite3.Connection],
    overlay_debug_bg_style: Callable[[Request], str],
) -> None:
    @app.get("/api/arena/overlay")
    def arena_overlay_api(latest: Optional[int] = None):
        conn = connect(db_path)
        try:
            room_id = _selected_room_id()
            if room_id is None and latest:
                room_id = arena_room_db.fetch_latest_room_id(conn)
            return {"state": _state(conn, room_id) if room_id is not None else None}
        finally:
            conn.close()

    @app.get("/overlay/arena")
    def arena_overlay(request: Request):
        debug = bool(overlay_debug_bg_style(request))
        return templates.TemplateResponse(
            request,
            "overlay_arena.html",
            {
                "debug": debug,
                "api_url": "/api/arena/overlay" + ("?latest=1" if debug else ""),
                "interval_ms": REFRESH_INTERVAL_MS,
                "total": core.TOTAL_ROUNDS,
                "players": core.SLOT_COUNT,
                "logo_url": f"/static/{_LOGO}?v={static_asset_version(_LOGO)}" if _LOGO_PATH.is_file() else None,
                "game": dict(zip(("left", "top", "width", "height"), GAME_AREA)),
                "css_version": static_asset_version("overlay_arena.css"),
                "js_version": static_asset_version("overlay_arena.js"),
            },
        )
