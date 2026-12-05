"""Issue #519: /adminで大会の練習・本番を選んで部屋を始める仕組みのテスト。

大会名はすべて架空のもの。
"""

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nss_tracker import match_activity, private_room
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.database.db import (
    connect,
    create_session,
    save_match_result,
    set_private_room_tournament,
    update_match_fields,
)
from nss_tracker.private_room import TournamentSelection
from nss_tracker.state.match_state import MatchResult
from nss_tracker.timeutil import JST, now_jst
from nss_tracker.tournaments import core
from nss_tracker.web.server import create_app

_BASE_TIME = datetime(2026, 12, 1, 22, 0, tzinfo=JST)


@pytest.fixture(autouse=True)
def _private_room_type(monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    monkeypatch.setattr(match_activity, "_in_progress", False)


def _tournament(conn, code="cup", name="架空カップ", days=()):
    return tournament_db.create_tournament(
        conn, code, core.parse_tournament_input(name=name, entry_format="team4", host_name="", memo="", days=days)
    )


def _save(conn, session_id, minutes=0, detected_at=None):
    return save_match_result(
        conn,
        MatchResult(
            result="win",
            rank_before=None,
            rank_after=None,
            league_changed=None,
            detected_at=detected_at or _BASE_TIME + timedelta(minutes=minutes),
        ),
        session_id=session_id,
    )


def _room(conn, match_id):
    return conn.execute(
        "SELECT r.id, r.tournament_id, r.tournament_kind FROM matches m JOIN private_rooms r ON r.id = m.private_room_id "
        "WHERE m.id = ?",
        (match_id,),
    ).fetchone()


# --- 保存時の部屋の割り当て ---------------------------------------------------


def test_new_tournament_room_is_created_once_and_continued():
    conn = connect(":memory:")
    tournament_id = _tournament(conn)
    session_id = create_session(conn)
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "practice"))

    first = _room(conn, _save(conn, session_id, 0))
    second = _room(conn, _save(conn, session_id, 5))

    assert (first["tournament_id"], first["tournament_kind"]) == (tournament_id, "practice")
    assert second["id"] == first["id"]
    assert private_room.get_tournament_selection().room_id == first["id"]


def test_continue_room_across_sessions_and_new_room_request_is_ignored():
    conn = connect(":memory:")
    tournament_id = _tournament(conn)
    old_room = _room(conn, _save(conn, create_session(conn)))["id"]
    set_private_room_tournament(conn, old_room, tournament_id=tournament_id, tournament_kind="main", stage_name=None)

    private_room.set_tournament_selection(TournamentSelection(tournament_id, "main", old_room))
    private_room.request_new_room()  # ランクを賭けた試合で立つ要求より大会の選択を優先する
    match_id = _save(conn, create_session(conn), 300)

    assert _room(conn, match_id)["id"] == old_room


def test_normal_private_room_skips_tournament_rooms():
    conn = connect(":memory:")
    tournament_id = _tournament(conn)
    session_id = create_session(conn)
    normal_room = _room(conn, _save(conn, session_id, 0))["id"]

    private_room.set_tournament_selection(TournamentSelection(tournament_id, "practice"))
    tournament_room = _room(conn, _save(conn, session_id, 10))["id"]
    assert tournament_room != normal_room

    # 大会から普通の専用部屋へ戻すと、大会の前の部屋ではなく新しい部屋になる
    private_room.set_tournament_selection(None)
    back_room = _room(conn, _save(conn, session_id, 20))
    assert back_room["tournament_id"] is None
    assert back_room["id"] not in (normal_room, tournament_room)
    # その後は普通の専用部屋の続き
    assert _room(conn, _save(conn, session_id, 25))["id"] == back_room["id"]


def test_health_check_fix_does_not_join_tournament_room(monkeypatch):
    conn = connect(":memory:")
    tournament_id = _tournament(conn)
    session_id = create_session(conn)
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "practice"))
    tournament_room = _room(conn, _save(conn, session_id, 0))["id"]
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    random_match = _save(conn, session_id, 5)

    update_match_fields(conn, random_match, room_type="private")

    fixed = _room(conn, random_match)
    assert fixed["id"] != tournament_room
    assert fixed["tournament_id"] is None


def test_ranked_match_keeps_tournament_selection():
    private_room.set_tournament_selection(TournamentSelection(1, "practice", 3))
    private_room.notify_ranked_match(now_jst())
    assert private_room.get_tournament_selection() == TournamentSelection(1, "practice", 3)


# --- /admin -------------------------------------------------------------------


def _form(**overrides):
    data = {
        "room_type": "private",
        "room_type_rendered": "private",
        "obs_scene_switching_enabled": "false",
        "allowed_players": "",
        "goal_record_mode": "all",
        "rank_graph_match_limit": "all",
        "rank_delta_distribution_scope": "all",
        "room_mode": "normal",
        "tournament_selection_rendered": "normal",
    }
    data.update(overrides)
    return data


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    env_path = tmp_path / ".env"
    env_path.write_text(
        "ALLOWED_PLAYERS=\nGOAL_RECORD_MODE=all\nRANK_GRAPH_MATCH_LIMIT=all\n"
        "RANK_DELTA_DISTRIBUTION_SCOPE=all\nOBS_SCENE_SWITCHING_ENABLED=false\nNSS_TRACKER_LOG_LEVEL=INFO\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("nss_tracker.config.find_dotenv", lambda: str(env_path))
    for key, value in [
        ("ALLOWED_PLAYERS", ""),
        ("GOAL_RECORD_MODE", "all"),
        ("RANK_GRAPH_MATCH_LIMIT", "all"),
        ("RANK_DELTA_DISTRIBUTION_SCOPE", "all"),
        ("OBS_SCENE_SWITCHING_ENABLED", "false"),
        ("NSS_TRACKER_LOG_LEVEL", "INFO"),
    ]:
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("nss_tracker.startup_gate.is_confirmed", lambda: True)
    db_path = tmp_path / "tracker.db"
    return TestClient(create_app(db_path)), db_path


def test_admin_selects_tournament_room_and_hides_new_room_button(client):
    client, db_path = client
    conn = connect(str(db_path))
    tournament_id = _tournament(conn)
    conn.close()

    response = client.post(
        "/admin", data=_form(room_mode="practice", tournament_id=str(tournament_id), tournament_room="new")
    )

    assert "error" not in response.url.params
    # Issue #528: 大会の「新しい部屋」を選んだら部屋の設定画面へ移る
    assert response.url.path == "/private-rooms/new"
    assert private_room.get_tournament_selection() == TournamentSelection(tournament_id, "practice")
    status = client.get("/api/private-room-status").json()
    assert status["tournament_label"] == "架空カップの練習(新しい部屋)"
    assert private_room.is_new_room_requested() is False


def test_admin_lists_only_unfinished_tournaments_with_today_default(client):
    client, db_path = client
    conn = connect(str(db_path))
    upcoming = _tournament(conn, "upcoming", "これからの架空杯", days=["2099-01-01T21:00"])
    _tournament(conn, "finished", "終わった架空杯", days=["2020-01-01T21:00"])
    room_id = _room(conn, _save(conn, create_session(conn), detected_at=now_jst()))["id"]
    set_private_room_tournament(conn, room_id, tournament_id=upcoming, tournament_kind="practice", stage_name=None)
    conn.close()

    text = client.get("/admin").text

    assert "これからの架空杯" in text
    assert "終わった架空杯" not in text
    assert f'"default_room": "{room_id}"' in text


def test_admin_rejects_room_of_other_kind(client):
    client, db_path = client
    conn = connect(str(db_path))
    tournament_id = _tournament(conn)
    room_id = _room(conn, _save(conn, create_session(conn)))["id"]
    set_private_room_tournament(conn, room_id, tournament_id=tournament_id, tournament_kind="practice", stage_name=None)
    conn.close()

    response = client.post(
        "/admin", data=_form(room_mode="main", tournament_id=str(tournament_id), tournament_room=str(room_id))
    )

    assert "その大会・区分の部屋ではありません" in response.url.params["error"]
    assert private_room.get_tournament_selection() is None


def test_admin_rejects_change_while_match_in_progress(client, monkeypatch):
    client, db_path = client
    conn = connect(str(db_path))
    tournament_id = _tournament(conn)
    conn.close()
    monkeypatch.setattr(match_activity, "_in_progress", True)

    response = client.post("/admin", data=_form(room_mode="practice", tournament_id=str(tournament_id)))

    assert "試合の処理中" in response.url.params["error"]
    assert private_room.get_tournament_selection() is None
    # 変えない送信は処理中でも通る
    response = client.post("/admin", data=_form())
    assert "error" not in response.url.params


def test_admin_does_not_resend_stale_new_room(client):
    client, db_path = client
    conn = connect(str(db_path))
    tournament_id = _tournament(conn)
    conn.close()
    stale = f"practice:{tournament_id}:new"
    # ページを開いた後で、最初の試合の部屋(id=7)が選択に書き戻されている
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "practice", 7))

    response = client.post(
        "/admin",
        data=_form(
            room_mode="practice", tournament_id=str(tournament_id), tournament_room="new", tournament_selection_rendered=stale
        ),
    )

    assert "error" not in response.url.params
    assert private_room.get_tournament_selection().room_id == 7
