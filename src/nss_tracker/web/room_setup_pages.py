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

Issue #529: 大会の新しい部屋では、対戦の組み合わせ(自チーム側・相手チーム側のエントリー、
テンプレート`_room_sides_form.html`)も選ぶ。VS画面の名前を割り当てる候補を絞るため。
自チーム側の既定は「自分のチーム」、相手チーム側を選ばなければ自チーム側以外の全エントリーから
探す。部屋のページ(POST /private-rooms/{id}/sides)でも直せる。

Issue #536: 大会の新しい部屋では、最初の出場メンバー(チームごとに4人まで、テンプレート
`_room_lineup_form.html`)も選ぶ。自分のチームのメンバーが4人以下なら自チームに入れておく。
選ばなければ、部屋の最初の試合で4人とも決まったチームの出場者を使う。

Issue #569: アリーナの新しい部屋では、参加者8人をアリーナの並び順(1番目が部屋主)で入力する。
行数は8行で固定し、8人そろっていなければ作れない。並び順の推定(/arena/order)の予測は
`/private-rooms/new?p=..`(8つ)で受け取り、プレイヤー名の欄に入れておく。
"""

import logging
import sqlite3
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from nss_tracker import match_activity, private_room, startup_gate
from nss_tracker import players as player_rules
from nss_tracker.arena import core as arena_core
from nss_tracker.arena.core import ArenaInputError
from nss_tracker.config import ConfigError, get_room_type
from nss_tracker.database import db
from nss_tracker.database import participants as participant_db
from nss_tracker.database import room_members as room_member_db
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.lineups import LineupInputError
from nss_tracker.players import PlayerInputError
from nss_tracker.tournaments import core as tournament_core
from nss_tracker.web import room_lineup_pages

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


def members_form_context(conn: sqlite3.Connection, rows: list[dict], *, arena: bool = False) -> dict:
    """メンバーの入力欄(_room_members_form.html)に渡す値。アリーナの部屋は8行で固定する(Issue #569)。"""
    if arena:
        rows = rows + empty_rows(arena_core.SLOT_COUNT - len(rows))
    return {"member_rows": rows, "name_lookup": room_member_db.name_lookup(conn), "arena_members": arena}


class SideEntryError(ValueError):
    """対戦の組み合わせの入力の誤り。"""


def side_entry_rows(
    conn: sqlite3.Connection, tournament_id: int, chosen: Optional[dict[str, list[int]]] = None
) -> list[dict]:
    """対戦の組み合わせの入力欄の行(エントリーごと)。chosenがNoneなら既定(自分のチームを自チーム側)。

    Issue #542: 入力欄はプレイヤー名で探してエントリーを選ぶため、メンバーの名前とエイリアスも持たせる。
    エントリーの名前は仮の名前(「チーム1」等)のことが多いため、名前があるエントリーは
    メンバーを添えた表示(summary)も持たせる。
    """
    aliases: dict[int, list[str]] = {}
    for player_id, alias in conn.execute(
        "SELECT a.player_id, a.alias FROM player_aliases a JOIN tournament_entry_members m "
        "ON m.player_id = a.player_id WHERE m.tournament_id = ? ORDER BY a.id",
        (tournament_id,),
    ):
        aliases.setdefault(player_id, []).append(alias)
    labels = participant_db.entry_labels(conn, tournament_id)
    rows = []
    for entry in tournament_db.fetch_entries(conn, tournament_id):
        if chosen is None:
            mine, opponent = entry.is_mine, False
        else:
            mine, opponent = entry.id in chosen.get("mine", []), entry.id in chosen.get("opponent", [])
        member_text = "・".join(member.name for member in entry.members)
        label = labels.get(entry.id, "（名前未設定）")
        rows.append(
            {
                "id": entry.id,
                "label": label,
                # 名前が無いエントリーはlabel自体がメンバーの名前のため、重ねて出さない
                "member_text": member_text if entry.name else "",
                "summary": f"{label}（{member_text}）" if entry.name and member_text else label,
                "members": [
                    {"name": member.name, "aliases": aliases.get(member.player_id, [])} for member in entry.members
                ],
                "is_mine": entry.is_mine,
                "mine": mine,
                "opponent": opponent,
            }
        )
    return rows


def parse_side_entries(conn: sqlite3.Connection, tournament_id: int, form) -> dict[str, list[int]]:
    """送信された対戦の組み合わせを読む。同じエントリーが両方の陣営にあればSideEntryError。"""
    valid = set(participant_db.entry_labels(conn, tournament_id))
    chosen: dict[str, list[int]] = {}
    for side, key in (("mine", "mine_entry"), ("opponent", "opponent_entry")):
        ids = []
        for value in form.getlist(key):
            try:
                entry_id = int(value)
            except ValueError:
                raise SideEntryError("対戦の組み合わせの値が正しくありません。") from None
            if entry_id not in valid:
                raise SideEntryError("この大会のエントリーではないものが選ばれています。")
            ids.append(entry_id)
        chosen[side] = list(dict.fromkeys(ids))
    if set(chosen["mine"]) & set(chosen["opponent"]):
        raise SideEntryError("同じエントリーを自チーム側と相手チーム側の両方には選べません。")
    return chosen


def chosen_from_form(form) -> dict[str, list[int]]:
    """誤りがあったときの再表示用に、送信された選択をそのまま読む。"""
    result = {}
    for side, key in (("mine", "mine_entry"), ("opponent", "opponent_entry")):
        result[side] = [int(value) for value in form.getlist(key) if value.isdigit()]
    return result


def _selection_label(conn: sqlite3.Connection) -> Optional[str]:
    selection = private_room.get_room_selection()
    if selection is None:
        return None
    if isinstance(selection, private_room.ArenaSelection):
        return "アリーナ(新しい部屋)"
    tournament = tournament_db.fetch_tournament(conn, selection.tournament_id)
    kind = tournament_core.ROOM_KINDS.get(selection.kind, selection.kind)
    return f"{tournament.name if tournament else '大会'}の{kind}(新しい部屋)"


def _unavailable_reason() -> Optional[str]:
    """この画面で部屋を作れない理由(作れるならNone)。"""
    if get_room_type() != "private":
        return "専用部屋を選んでいるときだけ部屋を作れます。/adminで専用部屋を選んでください。"
    selection = private_room.get_room_selection()
    if selection is not None and selection.room_id is not None:
        kind = "アリーナ" if isinstance(selection, private_room.ArenaSelection) else "大会"
        return f"{kind}の部屋の「続き」を選んでいます。新しい部屋にするときは/adminで「新しい部屋」を選んでください。"
    return None


def register_routes(
    app: FastAPI,
    db_path: Path,
    templates: Jinja2Templates,
    static_asset_version: Callable[[str], str],
    connect: Callable[[Path], sqlite3.Connection],
) -> None:
    def _render(
        request: Request,
        *,
        rows: list[dict],
        title: str,
        host_name: str,
        error: Optional[str],
        chosen_sides: Optional[dict[str, list[int]]] = None,
        chosen_lineup: Optional[dict[str, list[int]]] = None,
    ):
        conn = connect(db_path)
        try:
            selection = private_room.get_tournament_selection()
            arena = private_room.get_arena_selection() is not None
            new_tournament_room = selection is not None and selection.room_id is None
            context = {
                # Issue #536: 大会の新しい部屋は最初の出場メンバーも選ぶ
                "lineup_sides": (
                    room_lineup_pages.setup_lineup_sides(conn, selection.tournament_id, chosen_lineup)
                    if new_tournament_room
                    else []
                ),
                **members_form_context(conn, rows, arena=arena),
                # Issue #529: 大会の新しい部屋は対戦の組み合わせも選ぶ
                "side_entries": (
                    side_entry_rows(conn, selection.tournament_id, chosen_sides)
                    if selection is not None and selection.room_id is None
                    else []
                ),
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
    def private_room_new(request: Request, p: list[str] = Query(default=[])):
        """部屋の設定画面(Issue #528)。`p`はアリーナの並び順の推定から渡されたプレイヤー名(Issue #569)。"""
        rows = empty_rows()
        for row, name in zip(rows, p):
            row["player_name"] = name.strip()
        return _render(request, rows=rows, title="", host_name="", error=None)

    @app.post("/private-rooms/new")
    async def private_room_create(request: Request):
        """部屋を作る。誤りがあれば入力を残したまま同じ画面で知らせる(リダイレクトしない)。"""
        form = await request.form()
        title = str(form.get("title", "")).strip()
        host_name = str(form.get("host_name", "")).strip()
        rows = rows_from_form(form)

        def _error(message: str):
            _logger.warning("部屋の設定画面からの部屋の作成を受け付けませんでした: %s", message)
            return _render(
                request,
                rows=rows,
                title=title,
                host_name=host_name,
                error=message,
                chosen_sides=chosen_from_form(form),
                chosen_lineup=room_lineup_pages.selected_from_form(form),
            )

        unavailable = _unavailable_reason()
        if unavailable:
            return _error(unavailable)
        if match_activity.is_in_progress():
            return _error("試合の処理中は部屋を作れません。試合が終わってから押してください。")
        try:
            members = parse_members(form)
        except PlayerInputError as exc:
            return _error(str(exc))
        selection = private_room.get_tournament_selection()
        conn = connect(db_path)
        try:
            sides = None
            lineup = None
            if selection is not None:
                try:
                    sides = parse_side_entries(conn, selection.tournament_id, form)
                    lineup = room_lineup_pages.parse_lineup(form)
                    room_lineup_pages.check_setup_lineup(conn, selection.tournament_id, lineup, sides)
                except (SideEntryError, LineupInputError) as exc:
                    return _error(str(exc))
            room_id = db.create_private_room_from_setup(
                conn,
                db.fetch_current_session_id(conn),
                title=title or None,
                host_name=host_name or None,
                members=members,
                tournament=selection,
                arena=private_room.get_arena_selection() is not None,
            )
            if sides is not None and (sides["mine"] or sides["opponent"]):
                participant_db.replace_room_side_entries(conn, room_id, sides["mine"], sides["opponent"])
            if lineup is not None and sides is not None:
                room_lineup_pages.save_setup_lineup(conn, room_id, selection.tournament_id, lineup, sides)
        except (PlayerInputError, ArenaInputError) as exc:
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
