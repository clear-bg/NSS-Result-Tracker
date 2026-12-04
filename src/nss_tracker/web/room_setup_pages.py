"""専用部屋の設定画面(/private-rooms/new、Issue #528)。

専用部屋を始めるときに、タイトル・主催者名と部屋のメンバー(プレイヤー名+ゲーム内の
名前)を入力して部屋を作る。見た目はArtifactのモックアップ(案C-1: メンバーの表の下に
「部屋を作成すると」の確認の一覧を横に並べ、一番下の右に「部屋を作成」)をユーザーと選んだ。

- 起動時に専用部屋を選んで「確認完了・接続開始」を押すとこの画面へ移り、「部屋を作成」で
  起動確認(startup_gate.confirm_start)を行う(OBS・YouTubeへの接続はここから始まる)
- 起動後に/adminで専用部屋へ切り替えたとき・「新しい専用部屋を始める」を押したとき・
  大会の「新しい部屋」を選んだときもこの画面へ移る。大会の「続き」では出さない
- 閉じた(作成しなかった)ときは何も保存しない。部屋を作らないまま専用部屋の試合を記録した
  場合は、従来どおり自動で部屋を作る
- メンバーの入力欄は8行から始め、「＋ メンバーを追加」で増やす。「名前と同じ」に
  チェックするとゲーム内の名前の欄を暗くして入力できなくする(空欄=後で入力と区別するため)
- 照合の状態(登録済み/新規追加/エイリアス)は、ページに埋め込んだ名前・エイリアスの一覧
  から入力のたびにブラウザで出す。保存時にはサーバー側でも同じ検証をする
  (database/room_members.py)

メンバーの入力欄(テンプレート`_room_members_form.html`)は、部屋のページのメンバー編集
(server.pyのPOST /private-rooms/{id}/members)でも使う。
"""

import logging
import sqlite3
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from nss_tracker import match_activity, private_room, startup_gate
from nss_tracker import players as player_rules
from nss_tracker.config import ConfigError, get_room_type
from nss_tracker.database import db
from nss_tracker.database import room_members as room_member_db
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.players import PlayerInputError
from nss_tracker.tournaments import core as tournament_core

_logger = logging.getLogger("nss_tracker.web")

# 最初に出す入力欄の行数(足りなければ「＋ メンバーを追加」で増やす)
INITIAL_ROWS = 8


def empty_rows(count: int = INITIAL_ROWS) -> list[dict]:
    return [{"player_name": "", "game_name": "", "same": False, "register": False} for _ in range(count)]


def rows_from_members(members: list[room_member_db.RoomMember]) -> list[dict]:
    """保存済みのメンバーを入力欄の行にする(部屋のページのメンバー編集の初期値)。"""
    rows = []
    for member in members:
        # 「名前と同じ」で保存した行のプレイヤー名がエイリアスで照合されていた場合(入力した名前と
        # プレイヤーの名前が違う)、プレイヤーの名前と同じにはならないためゲーム内の名前として出す
        same = member.same_as_name and player_rules.name_key(member.game_name or "") == player_rules.name_key(
            member.player_name
        )
        rows.append(
            {"player_name": member.player_name, "game_name": member.game_name or "", "same": same, "register": False}
        )
    return rows


def rows_from_form(form) -> list[dict]:
    """送信されたフォームの各行を、入力欄に戻せる形にする(誤りがあったときの再表示用)。"""
    player_names = form.getlist("player_name")
    game_names = form.getlist("game_name")
    same_flags = form.getlist("same_as_name")
    register_flags = form.getlist("register_alias")

    def _at(values: list, index: int, default: str) -> str:
        return values[index] if index < len(values) else default

    return [
        {
            "player_name": name,
            "game_name": _at(game_names, index, ""),
            "same": _at(same_flags, index, "0") == "1",
            "register": _at(register_flags, index, "0") == "1",
        }
        for index, name in enumerate(player_names)
    ]


def parse_members(form) -> list[room_member_db.MemberInput]:
    """送信されたフォームからメンバーの入力を作る。誤りがあればPlayerInputError。"""
    return room_member_db.parse_member_rows(
        form.getlist("player_name"),
        form.getlist("game_name"),
        form.getlist("same_as_name"),
        form.getlist("register_alias"),
    )


def members_form_context(conn: sqlite3.Connection, rows: list[dict]) -> dict:
    """メンバーの入力欄(_room_members_form.html)に渡す値。"""
    return {"member_rows": rows, "name_lookup": room_member_db.name_lookup(conn)}


def _selection_label(conn: sqlite3.Connection) -> Optional[str]:
    selection = private_room.get_tournament_selection()
    if selection is None:
        return None
    tournament = tournament_db.fetch_tournament(conn, selection.tournament_id)
    kind = tournament_core.ROOM_KINDS.get(selection.kind, selection.kind)
    return f"{tournament.name if tournament else '大会'}の{kind}(新しい部屋)"


def _unavailable_reason() -> Optional[str]:
    """この画面で部屋を作れない理由(作れるならNone)。"""
    if get_room_type() != "private":
        return "専用部屋を選んでいるときだけ部屋を作れます。/adminで専用部屋を選んでください。"
    selection = private_room.get_tournament_selection()
    if selection is not None and selection.room_id is not None:
        return "大会の部屋の「続き」を選んでいます。新しい部屋にするときは/adminで「新しい部屋」を選んでください。"
    return None


def register_routes(
    app: FastAPI,
    db_path: Path,
    templates: Jinja2Templates,
    static_asset_version: Callable[[str], str],
    connect: Callable[[Path], sqlite3.Connection],
) -> None:
    def _render(request: Request, *, rows: list[dict], title: str, host_name: str, error: Optional[str]):
        conn = connect(db_path)
        try:
            context = {
                **members_form_context(conn, rows),
                "tournament_label": _selection_label(conn),
                "title": title,
                "host_name": host_name,
                "error": error,
                "unavailable": _unavailable_reason(),
                "startup": not startup_gate.is_confirmed(),
                "in_progress": match_activity.is_in_progress(),
                "private_rooms_css_version": static_asset_version("private_rooms.css"),
            }
        finally:
            conn.close()
        return templates.TemplateResponse(request, "private_room_new.html", context)

    @app.get("/private-rooms/new")
    def private_room_new(request: Request):
        """部屋の設定画面(Issue #528)。"""
        return _render(request, rows=empty_rows(), title="", host_name="", error=None)

    @app.post("/private-rooms/new")
    async def private_room_create(request: Request):
        """部屋を作る。誤りがあれば入力を残したまま同じ画面で知らせる(リダイレクトしない)。"""
        form = await request.form()
        title = str(form.get("title", "")).strip()
        host_name = str(form.get("host_name", "")).strip()
        rows = rows_from_form(form)

        def _error(message: str):
            _logger.warning("部屋の設定画面からの部屋の作成を受け付けませんでした: %s", message)
            return _render(request, rows=rows, title=title, host_name=host_name, error=message)

        unavailable = _unavailable_reason()
        if unavailable:
            return _error(unavailable)
        if match_activity.is_in_progress():
            return _error("試合の処理中は部屋を作れません。試合が終わってから押してください。")
        try:
            members = parse_members(form)
        except PlayerInputError as exc:
            return _error(str(exc))
        conn = connect(db_path)
        try:
            room_id = db.create_private_room_from_setup(
                conn,
                db.fetch_current_session_id(conn),
                title=title or None,
                host_name=host_name or None,
                members=members,
                tournament=private_room.get_tournament_selection(),
            )
        except PlayerInputError as exc:
            return _error(str(exc))
        finally:
            conn.close()
        if not startup_gate.is_confirmed():
            try:
                startup_gate.confirm_start()
            except ConfigError as exc:
                _logger.warning("部屋の設定画面からの起動確認が拒否されました: %s", exc)
                return RedirectResponse(f"/private-rooms/{room_id}?status=created", status_code=303)
            _logger.info("部屋の設定画面から起動確認が完了しました。OBS・YouTube連携への接続を開始します")
            return RedirectResponse(f"/private-rooms/{room_id}?status=created_and_confirmed", status_code=303)
        return RedirectResponse(f"/private-rooms/{room_id}?status=created", status_code=303)
