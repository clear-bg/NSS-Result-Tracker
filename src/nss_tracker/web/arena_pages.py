"""アリーナの集計ページ(/arena、Issue #554)。

NSS-Order-Estimatorの「アリーナ集計」タブを移したもの。OBSには載せない。

- **集計表はExcelに近い元の見た目をそのまま再現する**(ユーザーがこだわって作った見た目のため。
  セルの大きさ・色・罫線は元のXAMLの値、`static/arena.css`参照)。表のまわり(ボタン・開催日時・
  履歴)はこのリポジトリの他のページに合わせる(ユーザーとの相談で決定)
- 表の勝ち印・Win・Rankは、ラウンドごとの勝利チームのボタンを押すたびにブラウザ(`static/arena.js`)
  で出し直す。サーバーは保存時に同じ計算(`arena.core`)をやり直す
- プレイヤー名はプレイヤーDB(/players)の名前かエイリアスで入力する。未登録の名前は、保存する前の
  確認で追加するかエイリアスにするかを選ぶ(Issue #580、arena_entry.py)
- 保存後は、保存した内容を表に出したままにする(元と同じ。保存してから画像をコピーできるように)。
  そのまま二重に保存しないよう、内容を変えるまで保存ボタンは押せない
- 入力の途中の内容はブラウザのlocalStorageに残す(1セッションは1時間ほどかかり、途中で
  ページを閉じる・読み込み直すと14ラウンド分の入力が消えるため。元はデスクトップアプリで
  この心配が無かった)
- 自動更新はしない(入力途中の表が差し替わらないように)

Issue #569: アリーナの部屋(/adminでアリーナを選んで作った専用部屋)の途中のセッションは
`/arena?room=N`で入力する。名前は部屋のメンバーの並び順で書き換えられず、勝利チーム・開催日時・
メモは入力のたびにDBへ保存する(localStorageの下書きは使わない)。保存すると普通のセッションと
同じく`arena_sessions`に入る。

Issue #570: アリーナの部屋では、試合の記録から決まる勝利チームを自動で入れる
(`database/arena_rooms.py`)。ページは`/api/arena/rooms/{id}/auto`を2秒ごとに読み、手で入れて
いないラウンドだけを書き換える(名前・メモ等の入力途中には触らない)。
`/arena`だけで入力する従来の使い方は変えていない。

Issue #571: 配信画面の枠(/overlay/arena)に勝敗を出す「自分」を、部屋の入力ページで選べる。
普段は自動で決まり、名前を読めなかったときだけ選ぶ想定。

Issue #580: 保存した回は/arena/sessions/{id}/editで後から直せる(入力ページと同じ表を使う)。
アリーナの部屋から保存した回は、名前だけは直せない。
"""

import logging
import sqlite3
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from nss_tracker import players as player_rules
from nss_tracker import private_room
from nss_tracker.arena import auto_fill, core
from nss_tracker.arena.core import ArenaInputError
from nss_tracker.database import arena as arena_db
from nss_tracker.database import arena_rooms as arena_room_db
from nss_tracker.database import players as player_db
from nss_tracker.database import room_members as room_member_db
from nss_tracker.timeutil import now_jst
from nss_tracker.web import (
    arena_data_pages,
    arena_entry,
    arena_order_pages,
    arena_overlay_pages,
    arena_season_pages,
)
from nss_tracker.web.arena_entry import HELD_AT_FORMAT, ROUNDS, Confirmation, parse_held_at, parse_winners

_logger = logging.getLogger("nss_tracker.web")

_SLOTS = tuple(range(core.SLOT_COUNT))
# 行ごとのチーム(スロット → 1ラウンド目から順のチーム)。表の背景色に使う
_TEAMS_BY_SLOT = tuple(tuple(core.team_of(round_no, slot) for round_no in ROUNDS) for slot in _SLOTS)
_STATUS_MESSAGES = {
    "saved": "結果を保存しました。",
    "edited": "この回を直しました。",
    "deleted": "セッションを削除しました。",
    "memo_saved": "メモを保存しました。",
    "discarded": "途中のセッションを「記録しない」にしました。",
}


def _summary(session: arena_db.ArenaSession) -> str:
    """履歴の1行に出す要約(部屋主と上位3人)。"""
    top = sorted(session.players, key=lambda player: (player.rank, player.slot))[:3]
    ranks = "、".join(f"{player.rank}位: {player.name}" for player in top)
    return f"部屋主: {session.host.name} | {ranks}"


def _sheet_rows(names: list[str], winners: list[int]) -> list[dict]:
    """集計表の8行(名前・ラウンドごとのチームと勝ち印・勝数・順位)。"""
    wins = core.count_wins(winners)
    ranks = core.rank_by_wins(wins)
    return [
        {
            "slot": slot,
            "name": names[slot],
            "placeholder": chr(ord("A") + slot),
            "cells": [
                {"team": team, "won": winners[index] == team} for index, team in enumerate(_TEAMS_BY_SLOT[slot])
            ],
            "wins": wins[slot],
            "rank": ranks[slot],
        }
        for slot in _SLOTS
    ]


def _room_label(room: arena_room_db.ArenaRoom) -> str:
    started = f"{room.created_at:%Y/%m/%d %H:%M} 開始"
    return f"{room.title}({started})" if room.title else started


def _auto_payload(room: arena_room_db.ArenaRoom, live: Optional[auto_fill.LiveFill]) -> dict:
    """自動入力の内容(ページの埋め込みと/api/arena/rooms/{id}/autoで共通、Issue #570)。"""
    live_text = None
    can_confirm = False
    if live is not None:
        if live.blue_score is None:
            score = "スコアはまだ分かりません"
        else:
            leader = {core.BLUE: "青がリード", core.ORANGE: "オレンジがリード"}.get(live.winner, "同点")
            score = f"青{live.blue_score}-{live.orange_score}オレンジ({leader})"
        live_text = f"記録前の試合: R{live.round_no} {score}"
        # 最後のラウンドを途中で切り上げると、次のVS画面が来るまで記録されないため、ここで確定できるようにする
        can_confirm = live.round_no == core.TOTAL_ROUNDS and live.winner != 0
    return {
        "rounds": [{"winner": fill.winner, "state": fill.state, "note": fill.note} for fill in room.auto.rounds],
        "notices": list(room.auto.notices),
        "live": {"text": live_text, "round": live.round_no, "winner": live.winner if can_confirm else 0}
        if live is not None
        else None,
    }


def register_routes(
    app: FastAPI,
    db_path: Path,
    templates: Jinja2Templates,
    static_asset_version: Callable[[str], str],
    connect: Callable[[Path], sqlite3.Connection],
    overlay_debug_bg_style: Callable[[Request], str],
) -> None:
    """/arena以下のルートをappに登録する(include_routerを使わない理由はplayer_pages参照)。"""
    # Issue #555: シーズン管理(/arena/seasons)は別モジュール
    arena_season_pages.register_routes(app, db_path, templates, static_asset_version, connect)
    # Issue #556: データ(/arena/data)も別モジュール
    arena_data_pages.register_routes(app, db_path, templates, static_asset_version, connect)
    # Issue #557: 並び順の推定(/arena/order)
    arena_order_pages.register_routes(app, db_path, templates, static_asset_version, connect)

    # Issue #571: 配信画面の枠(/overlay/arena)
    arena_overlay_pages.register_routes(
        app, db_path, templates, static_asset_version, connect, overlay_debug_bg_style
    )

    def assets() -> dict:
        return {
            "arena_css_version": static_asset_version("arena.css"),
            "arena_js_version": static_asset_version("arena.js"),
            "rounds": ROUNDS,
        }

    def render(
        request: Request,
        *,
        history_season: Optional[int] = None,
        status: Optional[str] = None,
        error: Optional[str] = None,
        form: Optional[dict] = None,
        saved_session_id: Optional[int] = None,
        room: Optional[arena_room_db.ArenaRoom] = None,
        edit: Optional[arena_db.ArenaSession] = None,
        confirmation: Optional[Confirmation] = None,
        status_code: int = 200,
    ):
        conn = connect(db_path)
        try:
            unfinished = arena_room_db.fetch_unfinished_rooms(conn)
            auto = _auto_payload(room, arena_room_db.fetch_live_fill(conn, room.room_id)) if room else None
            members = room_member_db.fetch_room_members(conn, room.room_id) if room else []
            own = arena_room_db.fetch_own_player(conn, room.room_id) if room else None
            room_names = [member.player_name for member in members]
            room_names = (room_names + [""] * core.SLOT_COUNT)[: core.SLOT_COUNT]
            try:
                active = arena_db.ensure_first_season(conn)
            except ArenaInputError as exc:
                active = None
                error = error or str(exc)
            seasons = arena_db.fetch_seasons(conn)
            season_ids = {season.id for season in seasons}
            if history_season not in season_ids:
                history_season = active.id if active else (seasons[0].id if seasons else None)
            history = arena_db.fetch_sessions(conn, history_season) if history_season is not None else []
            saved = arena_db.fetch_session(conn, saved_session_id) if saved_session_id else None
            saved_from_room = saved is not None and arena_room_db.fetch_room_id_of_session(conn, saved.id) is not None
            edit_from_room = edit is not None and arena_room_db.fetch_room_id_of_session(conn, edit.id) is not None
            players = player_db.fetch_players(conn)
        finally:
            conn.close()
        # 表に出す内容: 入力の誤りで差し戻すときは入力値、保存直後は保存した内容、それ以外は空
        # (空のときはブラウザがlocalStorageの入力途中の内容を戻す)
        from_server = form is not None or saved is not None or room is not None or edit is not None
        if form is None and room is not None:
            form = {
                "names": room_names,
                "winners": list(room.winners),
                "manual": list(room.manual_winners),
                "held_at": room.held_at.strftime(HELD_AT_FORMAT),
                "season_id": active.id if active else None,
                "memo": room.memo,
            }
        shown = edit or saved
        if form is None and shown is not None:
            form = {
                "names": [player.name for player in shown.players],
                "winners": list(shown.winners),
                "held_at": shown.held_at.strftime(HELD_AT_FORMAT),
                "season_id": shown.season_id,
                "memo": "",
            }
        if form is None:
            form = {
                "names": [""] * core.SLOT_COUNT,
                "winners": [0] * core.TOTAL_ROUNDS,
                "held_at": now_jst().strftime(HELD_AT_FORMAT),
                "season_id": active.id if active else None,
                "memo": "",
            }
        # 名前の照合はサーバーと同じ照合キーで行う(ブラウザ側は未登録の名前を知らせるだけ)
        known_names = sorted(
            {player_rules.name_key(player.name) for player in players}
            | {player_rules.name_key(alias.alias) for player in players for alias in player.aliases}
        )
        context = {
            **assets(),
            "rows": _sheet_rows(form["names"], form["winners"]),
            "winners": form["winners"],
            # 手で入れた勝利チーム。部屋を使わない入力ではすべて手で入れたもの(Issue #570)
            "manual_winners": form.get("manual", form["winners"]),
            "auto": auto,
            "form": form,
            "from_server": from_server,
            "room": {"id": room.room_id, "label": _room_label(room)} if room else None,
            "edit": {
                "id": edit.id,
                "held_at": f"{edit.held_at:%Y/%m/%d %H:%M}",
                "names_locked": edit_from_room,
            }
            if edit is not None
            else None,
            "confirmation": confirmation,
            "players": sorted(
                ({"id": player.id, "name": player.name} for player in players),
                key=lambda item: item["name"].casefold(),
            ),
            "own": {
                "members": [{"id": member.player_id, "name": member.player_name} for member in members],
                "chosen": own.player_id if own.is_chosen else None,
                "auto_name": next((m.player_name for m in members if m.player_id == own.player_id), None)
                if not own.is_chosen
                else None,
            }
            if own is not None
            else None,
            "saved_from_room": saved_from_room,
            "unfinished_rooms": [
                {
                    "id": item.room_id,
                    "label": _room_label(item),
                    "progress": f"勝利チーム {item.filled_rounds}/{core.TOTAL_ROUNDS}・{item.match_count}試合",
                    "is_current": private_room.get_arena_selection() == private_room.ArenaSelection(item.room_id),
                }
                for item in unfinished
            ],
            "just_saved": saved is not None and error is None,
            "seasons": [
                {
                    "id": season.id,
                    "name": season.name,
                    "is_active": season.is_active,
                    "start_date": season.start_date.isoformat(),
                }
                for season in seasons
            ],
            "history_season": history_season,
            "history": [
                {
                    "id": session.id,
                    "held_at": f"{session.held_at:%Y/%m/%d %H:%M}",
                    "summary": _summary(session),
                    "memo": session.memo,
                }
                for session in history
            ],
            "player_names": sorted((player.name for player in players), key=str.casefold),
            "known_names": known_names,
            "status_message": _STATUS_MESSAGES.get(status or ""),
            "error": error,
        }
        return templates.TemplateResponse(request, "arena.html", context, status_code=status_code)

    def room_or_404(room_id: int) -> arena_room_db.ArenaRoom:
        conn = connect(db_path)
        try:
            arena_room = arena_room_db.fetch_room(conn, room_id)
        finally:
            conn.close()
        if arena_room is None:
            raise HTTPException(status_code=404, detail="アリーナの部屋が見つかりません")
        return arena_room

    def confirmed_lineup(
        conn: sqlite3.Connection, form: dict, data, held_at, edit: Optional[arena_db.ArenaSession] = None
    ) -> tuple[Optional[arena_entry.Lineup], Confirmation]:
        """8人を決める。確かめてもらうことが残っていれば、Noneと確認画面の内容を返す(Issue #580)。"""
        lineup, unknown = arena_entry.resolve_lineup(conn, form["names"], data)
        if lineup is None:
            return None, Confirmation(names=unknown)
        duplicates = []
        # 直すときは、8人か開催日時を変えたときだけ確かめる
        if (
            edit is None
            or {player.player_id for player in edit.players} != set(lineup.player_ids)
            or edit.held_at != held_at
        ):
            found = arena_entry.find_duplicates(conn, lineup.player_ids, held_at, edit.id if edit else None)
            duplicates = arena_entry.confirm_duplicates(found, data)
        # 選んだ内容は、もう一度送れるよう一緒に出す
        return (None if duplicates else lineup), Confirmation(names=unknown, duplicates=duplicates)

    @app.get("/arena")
    def arena_page(
        request: Request,
        season: Optional[int] = None,
        status: Optional[str] = None,
        saved: Optional[int] = None,
        room: Optional[int] = None,
    ):
        """アリーナの集計表と履歴。roomを渡すと、アリーナの部屋の途中のセッションを入力する(Issue #569)。"""
        if room is not None:
            arena_room = room_or_404(room)
            if arena_room.session_id is not None:
                return RedirectResponse(f"/arena/sessions/{arena_room.session_id}", status_code=303)
            return render(request, history_season=season, status=status, room=arena_room)
        return render(request, history_season=season, status=status, saved_session_id=saved)

    @app.post("/arena")
    async def arena_save(request: Request):
        """集計表の内容を1セッションとして保存する。"""
        data = await request.form()
        form = arena_entry.parse_form(data)
        room_text = str(data.get("room_id", "")).strip()
        room = room_or_404(int(room_text)) if room_text.isdigit() else None
        if room is not None and "manual_1" in data:
            form["manual"] = parse_winners(data, "manual")  # 手で入れた勝利チーム(Issue #570)
        conn = connect(db_path)
        try:
            try:
                held_at = arena_entry.check_basics(conn, form)
                if room is not None:
                    # Issue #569: 参加者は送られてきた名前ではなく、部屋のメンバーから決める
                    session_id = arena_room_db.save_as_session(
                        conn, room.room_id, form["season_id"], held_at, form["winners"], form["memo"], form["manual"]
                    )
                else:
                    lineup, confirmation = confirmed_lineup(conn, form, data, held_at)
                    if lineup is None:
                        return render(request, form=form, confirmation=confirmation)
                    session_id = arena_db.save_session(
                        conn, form["season_id"], held_at, lineup.register(conn), form["winners"], form["memo"]
                    )
            except (ArenaInputError, player_rules.PlayerInputError) as exc:
                _logger.warning("アリーナのセッションを保存できませんでした: %s", exc)
                return render(request, error=str(exc), form=form, room=room, status_code=400)
        finally:
            conn.close()
        return RedirectResponse(
            f"/arena?season={form['season_id']}&status=saved&saved={session_id}", status_code=303
        )

    @app.post("/arena/rooms/{room_id}/draft")
    async def arena_room_draft(request: Request, room_id: int):
        """アリーナの部屋の途中の内容を保存する(Issue #569、入力のたびにarena.jsが送る)。

        勝利チームは手で入れたものだけを受け取る(Issue #570)。
        """
        data = await request.form()
        room_or_404(room_id)
        conn = connect(db_path)
        try:
            held_at_text = str(data.get("held_at", "")).strip()
            arena_room_db.save_draft(
                conn,
                room_id,
                parse_winners(data, "manual"),
                parse_held_at(held_at_text) if held_at_text else None,
                str(data.get("memo", "")),
            )
        except ArenaInputError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        finally:
            conn.close()
        return {"status": "ok"}

    @app.post("/arena/rooms/{room_id}/own")
    def arena_room_own(room_id: int, player_id: str = Form("")):
        """配信画面に勝敗を出す自分を選ぶ(Issue #571)。空欄なら自動に戻す。"""
        room_or_404(room_id)
        if player_id and not player_id.isdigit():
            return JSONResponse({"error": "自分の値が正しくありません"}, status_code=400)
        conn = connect(db_path)
        try:
            arena_room_db.set_own_player(conn, room_id, int(player_id) if player_id else None)
        except ArenaInputError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        finally:
            conn.close()
        return {"status": "ok"}

    @app.get("/api/arena/rooms/{room_id}/auto")
    def arena_room_auto(room_id: int):
        """試合の記録から決まる勝利チーム(Issue #570、arena.jsが2秒ごとに読む)。"""
        arena_room = room_or_404(room_id)
        conn = connect(db_path)
        try:
            return _auto_payload(arena_room, arena_room_db.fetch_live_fill(conn, room_id))
        finally:
            conn.close()

    @app.post("/arena/rooms/{room_id}/discard")
    def arena_room_discard(room_id: int):
        """途中のセッションを「記録しない」にする(Issue #569)。いま記録中の部屋は受け付けない。"""
        room_or_404(room_id)
        if private_room.get_arena_selection() == private_room.ArenaSelection(room_id):
            raise HTTPException(status_code=409, detail="いま記録中の部屋は「記録しない」にできません")
        conn = connect(db_path)
        try:
            arena_room_db.discard(conn, room_id)
        except ArenaInputError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        finally:
            conn.close()
        return RedirectResponse("/arena?status=discarded", status_code=303)

    def session_or_404(conn: sqlite3.Connection, session_id: int) -> arena_db.ArenaSession:
        session = arena_db.fetch_session(conn, session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="セッションが見つかりません")
        return session

    @app.get("/arena/sessions/{session_id}")
    def arena_session_page(request: Request, session_id: int, status: Optional[str] = None):
        """保存済みのセッションの詳細(集計表・メモ)。"""
        conn = connect(db_path)
        try:
            session = session_or_404(conn, session_id)
            season = arena_db.fetch_season(conn, session.season_id)
            room_id = arena_room_db.fetch_room_id_of_session(conn, session_id)
        finally:
            conn.close()
        context = {
            **assets(),
            "session": {
                "id": session.id,
                "held_at": f"{session.held_at:%Y/%m/%d %H:%M}",
                "held_at_file": f"{session.held_at:%Y%m%d_%H%M}",
                "summary": _summary(session),
                "memo": session.memo,
                "season_id": session.season_id,
                "season_name": season.name if season else "?",
            },
            "room_id": room_id,
            "rows": _sheet_rows([player.name for player in session.players], list(session.winners)),
            "status_message": _STATUS_MESSAGES.get(status or ""),
        }
        return templates.TemplateResponse(request, "arena_session.html", context)

    @app.post("/arena/sessions/{session_id}/memo")
    def arena_session_memo(session_id: int, memo: str = Form("")):
        conn = connect(db_path)
        try:
            session_or_404(conn, session_id)
            arena_db.update_session_memo(conn, session_id, memo)
        finally:
            conn.close()
        return RedirectResponse(f"/arena/sessions/{session_id}?status=memo_saved", status_code=303)

    @app.post("/arena/sessions/{session_id}/delete")
    def arena_session_delete(session_id: int):
        conn = connect(db_path)
        try:
            session = session_or_404(conn, session_id)
            arena_db.delete_session(conn, session_id)
        finally:
            conn.close()
        return RedirectResponse(f"/arena?season={session.season_id}&status=deleted", status_code=303)

    def edit_target(session_id: int) -> tuple[arena_db.ArenaSession, bool]:
        """直す回と、アリーナの部屋から保存した回かどうか。"""
        conn = connect(db_path)
        try:
            session = session_or_404(conn, session_id)
            return session, arena_room_db.fetch_room_id_of_session(conn, session_id) is not None
        finally:
            conn.close()

    @app.get("/arena/sessions/{session_id}/edit")
    def arena_session_edit_page(request: Request, session_id: int):
        """保存した回を直すページ(Issue #580)。"""
        return render(request, edit=edit_target(session_id)[0])

    @app.post("/arena/sessions/{session_id}/edit")
    async def arena_session_edit(request: Request, session_id: int):
        data = await request.form()
        edit, from_room = edit_target(session_id)
        form = arena_entry.parse_form(data)
        if from_room:
            form["names"] = [player.name for player in edit.players]
        conn = connect(db_path)
        try:
            try:
                held_at = arena_entry.check_basics(conn, form)
                if held_at == edit.held_at.replace(second=0, microsecond=0):
                    held_at = edit.held_at  # 変えていなければ秒もそのまま残す
                if from_room:
                    player_ids = [player.player_id for player in edit.players]
                else:
                    lineup, confirmation = confirmed_lineup(conn, form, data, held_at, edit)
                    if lineup is None:
                        return render(request, form=form, edit=edit, confirmation=confirmation)
                    player_ids = lineup.register(conn)
                arena_db.update_session(conn, edit.id, form["season_id"], held_at, player_ids, form["winners"])
            except (ArenaInputError, player_rules.PlayerInputError) as exc:
                _logger.warning("アリーナのセッションを直せませんでした: %s", exc)
                return render(request, error=str(exc), form=form, edit=edit, status_code=400)
        finally:
            conn.close()
        return RedirectResponse(f"/arena/sessions/{edit.id}?status=edited", status_code=303)
