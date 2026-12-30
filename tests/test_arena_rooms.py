"""Issue #569: /adminでアリーナを選んで部屋を始め、セッションと紐付ける仕組みのテスト。

プレイヤー名はすべて架空のもの。
"""

import logging
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main
from nss_tracker import config, match_activity, private_room, startup_gate
from nss_tracker.arena import core
from nss_tracker.arena.core import ArenaInputError
from nss_tracker.database import arena as arena_db
from nss_tracker.database import arena_order as arena_order_db
from nss_tracker.database import arena_rooms as arena_room_db
from nss_tracker.database import room_members as room_member_db
from nss_tracker.database.db import (
    connect,
    create_private_room_from_setup,
    create_session,
    fetch_adjacent_private_rooms,
    fetch_private_rooms,
    save_match_result,
    set_private_room_tournament,
    split_private_room,
    update_match_fields,
)
from nss_tracker.database.room_members import MemberInput
from nss_tracker.private_room import ArenaSelection, TournamentSelection
from nss_tracker.state.match_state import LiveMatchView, MatchResult
from nss_tracker.timeutil import JST
from nss_tracker.web.server import create_app

_BASE_TIME = datetime(2026, 12, 30, 21, 0, tzinfo=JST)
_NAMES = [f"架空{index}" for index in range(8)]
_ALL_BLUE = [core.BLUE] * core.TOTAL_ROUNDS


@pytest.fixture(autouse=True)
def _private_room_type(monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    monkeypatch.setattr(match_activity, "_in_progress", False)
    monkeypatch.setattr(startup_gate, "_obs_scene_switching_confirmed", False)
    monkeypatch.setattr(startup_gate, "_confirmed_event", threading.Event())


def _save(conn, session_id, minutes=0):
    return save_match_result(
        conn,
        MatchResult(
            result="win",
            rank_before=None,
            rank_after=None,
            league_changed=None,
            detected_at=_BASE_TIME + timedelta(minutes=minutes),
        ),
        session_id=session_id,
    )


def _room_of(conn, match_id):
    return conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (match_id,)).fetchone()[0]


def _members(names=_NAMES):
    return [MemberInput(name, None, False, False) for name in names]


def _create_room(conn, session_id=None, names=_NAMES):
    private_room.set_room_selection(ArenaSelection())
    return create_private_room_from_setup(
        conn, session_id, title=None, host_name=None, members=_members(names), arena=True
    )


# --- 部屋の割り当て -----------------------------------------------------------


def test_setup_room_is_bound_and_matches_go_into_it():
    conn = connect(":memory:")
    session_id = create_session(conn)
    room_id = _create_room(conn, session_id)
    assert private_room.get_arena_selection() == ArenaSelection(room_id)
    assert _room_of(conn, _save(conn, session_id)) == room_id
    # アプリを再起動しても(別の起動でも)、続きを選べば同じ部屋に入る
    assert _room_of(conn, _save(conn, create_session(conn), 120)) == room_id
    room = arena_room_db.fetch_room(conn, room_id)
    assert (room.match_count, room.filled_rounds, room.session_id) == (2, 0, None)
    assert [member.player_name for member in room_member_db.fetch_room_members(conn, room_id)] == _NAMES


def test_match_without_setup_creates_one_arena_room():
    conn = connect(":memory:")
    session_id = create_session(conn)
    private_room.set_room_selection(ArenaSelection())
    first, second = (_room_of(conn, _save(conn, session_id, minutes)) for minutes in (0, 5))
    assert first == second == private_room.get_arena_selection().room_id
    assert arena_room_db.fetch_room(conn, first) is not None


@pytest.mark.parametrize("count", [0, 7])
def test_setup_requires_eight_members(count):
    conn = connect(":memory:")
    with pytest.raises(ArenaInputError):
        _create_room(conn, names=_NAMES[:count])
    assert conn.execute("SELECT COUNT(*) FROM private_rooms").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM players").fetchone()[0] == 0


def test_normal_private_room_is_kept_apart_from_arena_room():
    conn = connect(":memory:")
    session_id = create_session(conn)
    normal = _room_of(conn, _save(conn, session_id, 0))
    arena = _create_room(conn, session_id)
    arena_match = _save(conn, session_id, 10)
    private_room.set_room_selection(None)
    after = _room_of(conn, _save(conn, session_id, 20))
    assert len({normal, arena, after}) == 3
    # 一覧・合計・つなげる相手には出さない
    assert {row["id"] for row in fetch_private_rooms(conn)} == {normal, after}
    assert fetch_adjacent_private_rooms(conn, arena) == (None, None)
    # 野良に直してから専用部屋に戻しても、アリーナの部屋には自動で入れない
    update_match_fields(conn, arena_match, room_type="random")
    update_match_fields(conn, arena_match, room_type="private")
    assert _room_of(conn, arena_match) != arena


def test_split_arena_room_becomes_normal_room_and_cannot_join_tournament():
    conn = connect(":memory:")
    session_id = create_session(conn)
    room_id = _create_room(conn, session_id)
    _save(conn, session_id, 0)
    second = _save(conn, session_id, 5)
    new_room_id = split_private_room(conn, room_id, second)
    assert arena_room_db.fetch_room(conn, new_room_id) is None
    conn.execute("INSERT INTO tournaments (id, code, name, entry_format, created_at, updated_at) "
                 "VALUES (1, 'cup', '架空カップ', 'team4', 'x', 'x')")
    with pytest.raises(ValueError):
        set_private_room_tournament(conn, room_id, tournament_id=1, tournament_kind="main", stage_name=None)


def test_tournament_and_arena_selections_are_exclusive():
    private_room.set_room_selection(TournamentSelection(1, "main", 3))
    private_room.set_room_selection(ArenaSelection(5))
    assert private_room.get_tournament_selection() is None
    assert private_room.get_room_selection() == ArenaSelection(5)
    private_room.set_tournament_selection(TournamentSelection(1, "main", 3))
    assert private_room.get_arena_selection() is None


# --- 途中のセッション ---------------------------------------------------------


def test_draft_is_not_counted_until_saved_and_comes_back_after_delete():
    conn = connect(":memory:")
    season = arena_db.ensure_first_season(conn)
    room_id = _create_room(conn)
    arena_room_db.save_draft(conn, room_id, [1, 0, 2] + [0] * 11, None, " メモ ")
    room = arena_room_db.fetch_room(conn, room_id)
    assert room.winners[:3] == (1, 0, 2)
    assert (room.filled_rounds, room.memo, room.is_finished) == (2, "メモ", False)
    assert arena_db.fetch_sessions(conn) == []
    assert arena_db.fetch_standings(conn) == {}
    assert arena_order_db.fetch_lineups(conn) == []
    # 途中の内容では保存できない
    with pytest.raises(ArenaInputError):
        arena_room_db.save_as_session(conn, room_id, season.id, _BASE_TIME, room.winners, "")

    session_id = arena_room_db.save_as_session(conn, room_id, season.id, _BASE_TIME, _ALL_BLUE, "")
    (session,) = arena_db.fetch_sessions(conn)
    assert [player.name for player in session.players] == _NAMES
    assert arena_room_db.fetch_unfinished_rooms(conn) == []
    assert arena_room_db.fetch_room_id_of_session(conn, session_id) == room_id
    with pytest.raises(ArenaInputError):
        arena_room_db.save_draft(conn, room_id, [0] * 14, None, "")

    arena_db.delete_session(conn, session_id)
    (room,) = arena_room_db.fetch_unfinished_rooms(conn)
    assert (room.session_id, list(room.winners)) == (None, _ALL_BLUE)


# --- ランクを賭けた試合の検知 -------------------------------------------------


def _finish_by_matches(conn, session_id, room_id):
    for minutes in range(core.TOTAL_ROUNDS):
        _save(conn, session_id, minutes * 4)


def _finish_by_rounds(conn, session_id, room_id):
    arena_room_db.save_draft(conn, room_id, _ALL_BLUE, None, "")


def test_ranked_match_during_arena_only_warns(caplog):
    conn = connect(":memory:")
    session_id = create_session(conn)
    room_id = _create_room(conn, session_id)
    for minutes in range(core.TOTAL_ROUNDS - 1):
        _save(conn, session_id, minutes * 4)
    with caplog.at_level(logging.WARNING, logger="nss_tracker"):
        # nss_trackerロガーはmain.pyの設定でpropagateしないことがあるため、直接つなぐ
        logging.getLogger("nss_tracker").addHandler(caplog.handler)
        try:
            main._handle_ranked_match(conn)
        finally:
            logging.getLogger("nss_tracker").removeHandler(caplog.handler)
    assert "アリーナの途中(記録済み13試合)" in caplog.text
    assert config.get_room_type() == "private"
    assert private_room.get_arena_selection() == ArenaSelection(room_id)
    assert not private_room.is_new_room_requested()
    assert private_room.get_auto_switched_at() is None


@pytest.mark.parametrize("finish", [_finish_by_matches, _finish_by_rounds])
def test_ranked_match_after_arena_switches_and_forgets_selection(finish):
    conn = connect(":memory:")
    session_id = create_session(conn)
    room_id = _create_room(conn, session_id)
    finish(conn, session_id, room_id)
    main._handle_ranked_match(conn)
    assert config.get_room_type() == "random"
    assert private_room.get_room_selection() is None


# --- 画面 ---------------------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    env_path = tmp_path / ".env"
    values = {
        "ALLOWED_PLAYERS": "",
        "GOAL_RECORD_MODE": "all",
        "RANK_GRAPH_MATCH_LIMIT": "all",
        "RANK_DELTA_DISTRIBUTION_SCOPE": "all",
        "OBS_SCENE_SWITCHING_ENABLED": "true",
        "NSS_TRACKER_LOG_LEVEL": "INFO",
    }
    env_path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    monkeypatch.setattr("nss_tracker.config.find_dotenv", lambda: str(env_path))
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    db_path = tmp_path / "test.db"
    test_client = TestClient(create_app(db_path), follow_redirects=False)
    test_client.get("/arena")
    return test_client, db_path


def _setup_form(names=_NAMES):
    return {
        "title": "",
        "host_name": "",
        "player_name": names,
        "game_name": [""] * len(names),
        "same_as_name": ["0"] * len(names),
        "register_alias": ["0"] * len(names),
    }


def test_setup_page_creates_arena_room(client):
    test_client, db_path = client
    private_room.set_room_selection(ArenaSelection())
    page = test_client.get("/private-rooms/new", params={"p": _NAMES})
    assert "アリーナ(新しい部屋)" in page.text
    assert "rm-members-fixed" in page.text
    assert 'value="架空7"' in page.text
    # 7人では作れず、入力は残る
    error = test_client.post("/private-rooms/new", data=_setup_form(_NAMES[:7] + [""]))
    assert error.status_code == 200
    assert "参加者8人" in error.text and 'value="架空6"' in error.text
    created = test_client.post("/private-rooms/new", data=_setup_form())
    assert created.status_code == 303
    room_id = private_room.get_arena_selection().room_id
    assert created.headers["location"].startswith(f"/private-rooms/{room_id}?status=created")
    page = test_client.get(f"/private-rooms/{room_id}").text
    assert f"/arena?room={room_id}" in page
    assert 'name="tournament_id"' not in page
    # 部屋のページのメンバー編集でも8人から減らせない
    members = test_client.post(f"/private-rooms/{room_id}/members", data=_setup_form(_NAMES[:7]))
    assert "参加者8人" in members.text
    # 編集欄に大会の選択が無くても、タイトルの保存はできる
    saved = test_client.post(f"/private-rooms/{room_id}", data={"title": "架空アリーナ"})
    assert saved.headers["location"].endswith("status=saved")


def test_arena_page_edits_room_draft_and_saves(client):
    test_client, db_path = client
    conn = connect(db_path)
    room_id = _create_room(conn)
    assert f"/arena?room={room_id}" in test_client.get("/arena").text

    draft = {"manual_1": "1", "manual_2": "2", "held_at": "2026-12-30T21:30", "memo": "途中"}
    assert test_client.post(f"/arena/rooms/{room_id}/draft", data=draft).status_code == 200
    page = test_client.get(f"/arena?room={room_id}").text
    assert f'data-room="{room_id}"' in page
    assert 'value="2026-12-30T21:30"' in page and 'value="途中"' in page
    assert page.count(" readonly>") == 8

    form = {f"winner_{round_no}": "1" for round_no in range(1, 15)}
    form.update({"room_id": str(room_id), "held_at": "2026-12-30T21:30", "season_id": "1", "memo": ""})
    # 送られてきた名前ではなく、部屋のメンバーを参加者にする
    form.update({f"name_{slot}": "別の名前" for slot in range(8)})
    response = test_client.post("/arena", data=form)
    assert response.headers["location"] == "/arena?season=1&status=saved&saved=1"
    (session,) = arena_db.fetch_sessions(conn)
    assert [player.name for player in session.players] == _NAMES
    assert 'data-keep-draft="true"' in test_client.get(response.headers["location"]).text
    assert test_client.get(f"/arena?room={room_id}").headers["location"] == "/arena/sessions/1"
    assert f"/private-rooms/{room_id}" in test_client.get("/arena/sessions/1").text
    assert test_client.post(f"/arena/rooms/{room_id}/draft", data=draft).status_code == 409
    conn.close()


def test_discard_hides_unfinished_room_except_current(client):
    test_client, db_path = client
    conn = connect(db_path)
    room_id = _create_room(conn)
    assert test_client.post(f"/arena/rooms/{room_id}/discard").status_code == 409
    private_room.set_room_selection(None)
    assert test_client.post(f"/arena/rooms/{room_id}/discard").status_code == 303
    assert arena_room_db.fetch_unfinished_rooms(conn) == []
    assert f"/arena?room={room_id}" not in test_client.get("/arena").text
    conn.close()


def _admin_form(**extra):
    settings = config.get_editable_settings()
    return {
        "room_type": "private",
        "room_type_rendered": "private",
        "goal_record_mode": settings["GOAL_RECORD_MODE"],
        "rank_graph_match_limit": settings["RANK_GRAPH_MATCH_LIMIT"],
        "rank_delta_distribution_scope": settings["RANK_DELTA_DISTRIBUTION_SCOPE"],
        "obs_scene_switching_enabled": "true",
        "tournament_selection_rendered": "normal",
        **extra,
    }


def test_admin_selects_arena_new_and_continue(client, monkeypatch):
    test_client, db_path = client
    response = test_client.post("/admin", data=_admin_form(room_mode="arena", arena_room="new"))
    assert response.headers["location"] == "/private-rooms/new"
    assert private_room.get_room_selection() == ArenaSelection()

    conn = connect(db_path)
    room_id = _create_room(conn)
    private_room.set_room_selection(None)
    page = test_client.get("/admin").text
    # 今日作った途中の部屋の続きが既定になる
    assert f'<option value="{room_id}" selected>続き:' in page
    response = test_client.post("/admin", data=_admin_form(room_mode="arena", arena_room=str(room_id)))
    assert response.headers["location"] == "/admin?status=confirmed"
    assert private_room.get_room_selection() == ArenaSelection(room_id)
    status = test_client.get("/api/private-room-status").json()
    assert status["tournament_label"] == "アリーナ(続きの部屋)"

    # 試合の処理中は変えられない
    monkeypatch.setattr(match_activity, "_in_progress", True)
    test_client.post(
        "/admin", data=_admin_form(room_mode="normal", tournament_selection_rendered=f"arena:{room_id}")
    )
    assert private_room.get_room_selection() == ArenaSelection(room_id)

    # 保存済みの部屋は「続き」に選べない
    monkeypatch.setattr(match_activity, "_in_progress", False)
    arena_room_db.save_as_session(conn, room_id, 1, _BASE_TIME, _ALL_BLUE, "")
    private_room.set_room_selection(None)
    response = test_client.post("/admin", data=_admin_form(room_mode="arena", arena_room=str(room_id)))
    assert "error=" in response.headers["location"]
    assert private_room.get_room_selection() is None
    conn.close()


def test_order_page_hands_prediction_to_room_setup(client):
    test_client, _ = client
    params = {"p": _NAMES}
    assert "/private-rooms/new?p=" not in test_client.get("/arena/order", params=params).text
    private_room.set_room_selection(ArenaSelection())
    assert "/private-rooms/new?p=" in test_client.get("/arena/order", params=params).text


# --- 勝利チームの自動入力(Issue #570) ------------------------------------------


class _Machine:
    """main._publish_live_match()に渡す、進行中の試合の内容だけを持つ代わり。"""

    def __init__(self, view):
        self._view = view

    def live_view(self):
        return self._view


def _names(round_no, mine_blue=True):
    blue = [_NAMES[slot] for slot in core.BLUE_SLOTS[round_no]]
    orange = [name for name in _NAMES if name not in blue]
    return (blue, orange) if mine_blue else (orange, blue)


def _record_round(conn, session_id, round_no, result="win", *, mine_blue=True, interrupted=False, score=None):
    """VS画面で8人とも読めた試合を、main.pyの保存処理で記録する。"""
    mine, opponent = _names(round_no, mine_blue)
    return main._record_match_result(
        conn,
        session_id,
        MatchResult(
            result=result,
            rank_before=None,
            rank_after=None,
            league_changed=None,
            detected_at=_BASE_TIME + timedelta(minutes=round_no * 5),
            session_match_no=round_no,
            vs_mine_names=mine,
            vs_opponent_names=opponent,
            interrupted=interrupted,
            score=score,
        ),
    )


def _publish_live(conn, round_no, score, *, mine_blue=True):
    mine, opponent = _names(round_no, mine_blue)
    main._publish_live_match(
        conn, _Machine(LiveMatchView(round_no, _BASE_TIME + timedelta(hours=2), mine, opponent, [], score))
    )


def test_recorded_matches_fill_winners_and_manual_wins(client):
    test_client, db_path = client
    conn = connect(db_path)
    session_id = create_session(conn)
    room_id = _create_room(conn, session_id)
    _record_round(conn, session_id, 1)
    _record_round(conn, session_id, 2, mine_blue=False)
    third = _record_round(conn, session_id, 3, "lose", interrupted=True, score=(1, 2))
    _record_round(conn, session_id, 4, "draw", interrupted=True, score=(1, 1))
    room = arena_room_db.fetch_room(conn, room_id)
    assert room.winners[:5] == (core.BLUE, core.ORANGE, core.ORANGE, 0, 0)

    data = test_client.get(f"/api/arena/rooms/{room_id}/auto").json()
    assert [item["state"] for item in data["rounds"][:5]] == ["result", "result", "score", "check", None]
    assert data["live"] is None

    # 手で入れた値が優先で、自動の値はDBに書かない
    test_client.post(f"/arena/rooms/{room_id}/draft", data={"manual_1": "2", "manual_4": "1"})
    room = arena_room_db.fetch_room(conn, room_id)
    assert room.winners[:4] == (core.ORANGE, core.ORANGE, core.ORANGE, core.BLUE)
    assert conn.execute("SELECT COUNT(*) FROM arena_room_rounds").fetchone()[0] == 2
    # 手の入力を消すと自動の値に戻り、試合の勝敗を直すと自動の値も直る
    test_client.post(f"/arena/rooms/{room_id}/draft", data={})
    update_match_fields(conn, third, result="win")
    assert arena_room_db.fetch_room(conn, room_id).winners[:4] == (core.BLUE, core.ORANGE, core.BLUE, 0)
    conn.close()


def test_auto_filled_session_is_saved_only_by_hand(client):
    test_client, db_path = client
    conn = connect(db_path)
    session_id = create_session(conn)
    room_id = _create_room(conn, session_id)
    for round_no in range(1, 15):
        _record_round(conn, session_id, round_no)
    room = arena_room_db.fetch_room(conn, room_id)
    assert list(room.winners) == _ALL_BLUE and room.session_id is None
    assert arena_db.fetch_sessions(conn) == []
    form = {f"winner_{r}": "1" for r in range(1, 15)}
    form.update({f"manual_{r}": "" for r in range(1, 15)}, winner_2="2", manual_2="2")
    form.update({"room_id": str(room_id), "held_at": "2026-12-30T21:30", "season_id": "1", "memo": ""})
    assert test_client.post("/arena", data=form).status_code == 303
    (session,) = arena_db.fetch_sessions(conn)
    assert list(session.winners) == [core.BLUE, core.ORANGE] + [core.BLUE] * 12
    # 手で入れたものとして残るのは2ラウンド目だけ
    rows = conn.execute("SELECT round_no, winning_team FROM arena_room_rounds").fetchall()
    assert [tuple(row) for row in rows] == [(2, core.ORANGE)]
    conn.close()


def test_last_round_can_be_confirmed_from_live_score(client):
    test_client, db_path = client
    conn = connect(db_path)
    session_id = create_session(conn)
    room_id = _create_room(conn, session_id)
    for round_no in range(1, 13):
        _record_round(conn, session_id, round_no)
    url = f"/api/arena/rooms/{room_id}/auto"
    # 途中のラウンドは、次のVS画面で記録されるため確定のボタンを出さない
    _publish_live(conn, 13, (1, 0))
    assert test_client.get(url).json()["live"] == {
        "text": "記録前の試合: R13 青1-0オレンジ(青がリード)", "round": 13, "winner": 0
    }
    _record_round(conn, session_id, 13)
    _publish_live(conn, 14, (2, 1), mine_blue=False)
    assert test_client.get(url).json()["live"] == {
        "text": "記録前の試合: R14 青1-2オレンジ(オレンジがリード)", "round": 14, "winner": core.ORANGE
    }
    # 進行中の試合は表には入れない
    assert arena_room_db.fetch_room(conn, room_id).winners[13] == 0
    private_room.set_room_selection(None)
    _publish_live(conn, 14, (2, 1))
    assert test_client.get(url).json()["live"] is None
    conn.close()


def test_recorded_last_round_ends_arena_even_if_some_are_missing():
    conn = connect(":memory:")
    session_id = create_session(conn)
    room_id = _create_room(conn, session_id)
    for round_no in [r for r in range(1, 14) if r != 5]:
        _record_round(conn, session_id, round_no)
    assert not arena_room_db.fetch_room(conn, room_id).is_finished
    _record_round(conn, session_id, 14)
    assert arena_room_db.fetch_room(conn, room_id).is_finished
