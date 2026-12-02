"""Issue #509: 専用部屋一覧ページ・最小限の個別ページのテスト。"""

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nss_tracker import private_room
from nss_tracker.database.db import (
    connect,
    create_session,
    fetch_private_room,
    fetch_private_room_matches,
    fetch_private_rooms,
    save_match_result,
    set_match_excluded,
)
from nss_tracker.state.match_state import MatchResult
from nss_tracker.timeutil import JST
from nss_tracker.web.server import _format_private_room_started_at, create_app

_BASE_TIME = datetime(2026, 10, 2, 22, 11, 8, tzinfo=JST)


@pytest.fixture(autouse=True)
def _private_room_type(monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")


def _save(conn, session_id, minutes, result="win", score=None):
    return save_match_result(
        conn,
        MatchResult(
            result=result,
            rank_before=None,
            rank_after=None,
            league_changed=None,
            detected_at=_BASE_TIME + timedelta(minutes=minutes),
            score=score,
        ),
        session_id=session_id,
    )


def _room_of(conn, match_id):
    return conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (match_id,)).fetchone()[0]


def test_format_private_room_started_at_shows_weekday_and_time():
    assert _format_private_room_started_at("2026-10-02T22:11:08.922498+09:00") == "2026/10/02(金) 22:11"


def test_fetch_private_rooms_orders_newest_first_with_counts():
    conn = connect(":memory:")
    session_id = create_session(conn)
    old_first = _save(conn, session_id, 0, "win")
    _save(conn, session_id, 5, "lose")
    private_room.request_new_room()
    new_first = _save(conn, session_id, 60, "draw")

    rooms = fetch_private_rooms(conn)

    assert [row["id"] for row in rooms] == [_room_of(conn, new_first), _room_of(conn, old_first)]
    old_room = rooms[1]
    assert (old_room["total"], old_room["win"], old_room["draw"], old_room["lose"]) == (2, 1, 0, 1)


def test_fetch_private_rooms_uses_entered_started_at_for_order():
    conn = connect(":memory:")
    session_id = create_session(conn)
    old_first = _save(conn, session_id, 0)
    private_room.request_new_room()
    _save(conn, session_id, 60)
    # 古い方の部屋に、新しい部屋より後の開始時刻を入力した場合はそちらが上に来る
    conn.execute(
        "UPDATE private_rooms SET started_at = ? WHERE id = ?",
        ((_BASE_TIME + timedelta(hours=3)).isoformat(), _room_of(conn, old_first)),
    )

    assert fetch_private_rooms(conn)[0]["id"] == _room_of(conn, old_first)


def test_fetch_private_rooms_skips_excluded_matches_and_rooms_without_matches():
    conn = connect(":memory:")
    session_id = create_session(conn)
    only_excluded = _save(conn, session_id, 0)
    set_match_excluded(conn, only_excluded, True)
    private_room.request_new_room()
    kept = _save(conn, session_id, 60)
    excluded = _save(conn, session_id, 65)
    set_match_excluded(conn, excluded, True)

    rooms = fetch_private_rooms(conn)

    assert [row["id"] for row in rooms] == [_room_of(conn, kept)]
    assert rooms[0]["total"] == 1
    assert fetch_private_room(conn, _room_of(conn, only_excluded)) is None
    assert [row["id"] for row in fetch_private_room_matches(conn, _room_of(conn, kept))] == [kept]


@pytest.fixture
def client_and_conn(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = connect(db_path)
    client = TestClient(create_app(db_path))
    yield client, conn
    conn.close()


def test_private_rooms_page_lists_rooms(client_and_conn):
    client, conn = client_and_conn
    session_id = create_session(conn)
    first = _save(conn, session_id, 0, "win")
    _save(conn, session_id, 5, "lose")
    room_id = _room_of(conn, first)
    conn.execute("UPDATE private_rooms SET title = '金曜の部屋', host_name = 'ホスト' WHERE id = ?", (room_id,))
    conn.commit()

    text = client.get("/private-rooms").text

    assert f'href="/private-rooms/{room_id}"' in text
    assert "2026/10/02(金) 22:11" in text
    assert "金曜の部屋" in text and "ホスト" in text
    assert "1-0-1" in text and "50%" in text


def test_private_rooms_page_shows_unset_title(client_and_conn):
    client, conn = client_and_conn
    _save(conn, create_session(conn), 0)

    assert "（未設定）" in client.get("/private-rooms").text


def test_private_rooms_page_without_rooms(client_and_conn):
    client, _ = client_and_conn

    assert "専用部屋の記録はまだありません" in client.get("/private-rooms").text


def test_private_room_page_lists_matches(client_and_conn):
    client, conn = client_and_conn
    session_id = create_session(conn)
    first = _save(conn, session_id, 0, "win", score=(3, 1))
    _save(conn, session_id, 5, "draw")

    response = client.get(f"/private-rooms/{_room_of(conn, first)}")

    assert response.status_code == 200
    assert "22:11:08" in response.text
    assert "3-1" in response.text
    assert "引き分け" in response.text


def test_private_room_page_returns_404_for_unknown_room(client_and_conn):
    client, _ = client_and_conn

    assert client.get("/private-rooms/999").status_code == 404


def test_admin_links_to_private_rooms(client_and_conn, monkeypatch):
    client, _ = client_and_conn

    assert 'href="/private-rooms"' in client.get("/admin").text
