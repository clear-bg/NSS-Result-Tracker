"""Issue #506: 専用部屋をひとまとまりとして記録する仕組みのテスト。"""

import sqlite3
from datetime import datetime, timedelta

import pytest

from nss_tracker import private_room
from nss_tracker.config import get_room_type
from nss_tracker.database.db import connect, create_session, save_match_result, update_match_fields
from nss_tracker.state.match_state import MatchResult
from nss_tracker.timeutil import JST

_BASE_TIME = datetime(2026, 12, 1, 22, 0, tzinfo=JST)


@pytest.fixture(autouse=True)
def _private_room_type(monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")


def _match(minutes: float = 0, rank_before=None) -> MatchResult:
    return MatchResult(
        result="win",
        rank_before=rank_before,
        rank_after=None,
        league_changed=None,
        detected_at=_BASE_TIME + timedelta(minutes=minutes),
    )


def _room_id(conn, match_id):
    return conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (match_id,)).fetchone()[0]


def _room_count(conn):
    return conn.execute("SELECT COUNT(*) FROM private_rooms").fetchone()[0]


# --- private_room.py(インメモリ状態) ---


def test_request_new_room_is_consumed_once():
    assert private_room.request_new_room() is True
    assert private_room.request_new_room() is False  # 2回押しても要求は1つのまま
    assert private_room.is_new_room_requested() is True

    assert private_room.consume_new_room_request() is True
    assert private_room.consume_new_room_request() is False
    assert private_room.is_new_room_requested() is False


def test_notify_ranked_match_switches_private_setting_to_random():
    now = datetime(2026, 12, 1, 23, 0, tzinfo=JST)

    assert private_room.notify_ranked_match(now) is True

    assert get_room_type() == "random"
    assert private_room.get_auto_switched_at() == now
    assert private_room.is_new_room_requested() is True


def test_notify_ranked_match_keeps_random_setting_but_still_requests_new_room(monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")

    assert private_room.notify_ranked_match(datetime(2026, 12, 1, 23, 0, tzinfo=JST)) is False

    assert get_room_type() == "random"
    assert private_room.get_auto_switched_at() is None
    # 野良へ正しく切り替えてあった場合も、次に専用部屋で遊ぶときは別の部屋にする
    assert private_room.is_new_room_requested() is True


def test_clear_auto_switch_notice():
    private_room.notify_ranked_match(datetime(2026, 12, 1, 23, 0, tzinfo=JST))

    private_room.clear_auto_switch_notice()

    assert private_room.get_auto_switched_at() is None


# --- 試合の保存時の割り当て ---


def test_private_matches_in_same_session_share_one_room():
    conn = connect(":memory:")
    session_id = create_session(conn)

    first = save_match_result(conn, _match(0), session_id=session_id)
    second = save_match_result(conn, _match(5), session_id=session_id)

    assert _room_id(conn, first) is not None
    assert _room_id(conn, first) == _room_id(conn, second)
    room = conn.execute("SELECT * FROM private_rooms").fetchone()
    assert room["session_id"] == session_id
    assert room["title"] is None and room["host_name"] is None and room["started_at"] is None


def test_new_session_starts_new_room():
    conn = connect(":memory:")
    first = save_match_result(conn, _match(0), session_id=create_session(conn))
    second = save_match_result(conn, _match(5), session_id=create_session(conn))

    assert _room_id(conn, first) != _room_id(conn, second)


def test_new_room_request_starts_new_room_and_is_consumed():
    conn = connect(":memory:")
    session_id = create_session(conn)
    first = save_match_result(conn, _match(0), session_id=session_id)

    private_room.request_new_room()
    second = save_match_result(conn, _match(5), session_id=session_id)
    third = save_match_result(conn, _match(10), session_id=session_id)

    assert _room_id(conn, second) != _room_id(conn, first)
    assert _room_id(conn, third) == _room_id(conn, second)
    assert private_room.is_new_room_requested() is False


def test_new_room_request_is_kept_while_random_matches_are_saved(monkeypatch):
    """要求は次の「専用部屋の」試合で消費する。間の野良の試合では消費しない。"""
    conn = connect(":memory:")
    session_id = create_session(conn)
    first = save_match_result(conn, _match(0), session_id=session_id)

    private_room.notify_ranked_match(datetime(2026, 12, 1, 22, 10, tzinfo=JST))  # 野良へ自動切り替え
    ranked = save_match_result(conn, _match(10, rank_before=40.5), session_id=session_id)
    assert private_room.is_new_room_requested() is True

    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    after = save_match_result(conn, _match(20), session_id=session_id)

    assert _room_id(conn, ranked) is None
    assert _room_id(conn, after) not in (None, _room_id(conn, first))


def test_random_match_has_no_room(monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    conn = connect(":memory:")

    match_id = save_match_result(conn, _match(0), session_id=create_session(conn))

    assert _room_id(conn, match_id) is None
    assert _room_count(conn) == 0


def test_ranked_match_has_no_room_even_when_setting_is_private():
    """ランクを賭けた試合はroom_typeが野良に強制される(Issue #358)ため、部屋にも入らない。"""
    conn = connect(":memory:")

    match_id = save_match_result(conn, _match(0, rank_before=40.5), session_id=create_session(conn))

    assert _room_id(conn, match_id) is None
    assert _room_count(conn) == 0


# --- /health-checkでroom_typeを直したとき ---


def test_changing_to_random_removes_match_from_room():
    conn = connect(":memory:")
    match_id = save_match_result(conn, _match(0), session_id=create_session(conn))

    update_match_fields(conn, match_id, room_type="random")

    assert _room_id(conn, match_id) is None


def test_changing_to_private_joins_previous_room(monkeypatch):
    conn = connect(":memory:")
    session_id = create_session(conn)
    private_id = save_match_result(conn, _match(0), session_id=session_id)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    random_id = save_match_result(conn, _match(5), session_id=session_id)

    update_match_fields(conn, random_id, room_type="private")

    assert _room_id(conn, random_id) == _room_id(conn, private_id)
    assert _room_count(conn) == 1


def test_changing_to_private_joins_next_room_when_no_previous(monkeypatch):
    """起動直後に切り替え忘れた試合(野良→専用部屋)は、直後の部屋に入る。"""
    conn = connect(":memory:")
    session_id = create_session(conn)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    random_id = save_match_result(conn, _match(0), session_id=session_id)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    private_id = save_match_result(conn, _match(5), session_id=session_id)

    update_match_fields(conn, random_id, room_type="private")

    assert _room_id(conn, random_id) == _room_id(conn, private_id)


def test_changing_to_private_creates_new_room_when_neighbors_are_far(monkeypatch):
    conn = connect(":memory:")
    session_id = create_session(conn)
    private_id = save_match_result(conn, _match(0), session_id=session_id)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    random_id = save_match_result(conn, _match(60), session_id=session_id)

    update_match_fields(conn, random_id, room_type="private")

    assert _room_id(conn, random_id) not in (None, _room_id(conn, private_id))
    assert _room_count(conn) == 2


def test_changing_to_private_tries_next_room_when_previous_is_far(monkeypatch):
    conn = connect(":memory:")
    session_id = create_session(conn)
    first_id = save_match_result(conn, _match(0), session_id=session_id)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    random_id = save_match_result(conn, _match(90), session_id=session_id)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    private_room.request_new_room()
    next_id = save_match_result(conn, _match(95), session_id=session_id)

    update_match_fields(conn, random_id, room_type="private")

    assert _room_id(conn, random_id) == _room_id(conn, next_id)
    assert _room_id(conn, random_id) != _room_id(conn, first_id)


def test_changing_to_private_does_not_join_room_of_other_session(monkeypatch):
    conn = connect(":memory:")
    private_id = save_match_result(conn, _match(0), session_id=create_session(conn))
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    random_id = save_match_result(conn, _match(5), session_id=create_session(conn))

    update_match_fields(conn, random_id, room_type="private")

    assert _room_id(conn, random_id) not in (None, _room_id(conn, private_id))


def test_changing_private_match_to_private_again_keeps_room():
    conn = connect(":memory:")
    match_id = save_match_result(conn, _match(0), session_id=create_session(conn))
    room_id = _room_id(conn, match_id)

    update_match_fields(conn, match_id, room_type="private")

    assert _room_id(conn, match_id) == room_id
    assert _room_count(conn) == 1


# --- 既存DBの移行 ---


def test_connect_migrates_legacy_private_matches_into_one_room_per_session(tmp_path):
    db_path = tmp_path / "legacy_private_room.db"
    legacy_conn = sqlite3.connect(db_path)
    legacy_conn.executescript(
        """
        CREATE TABLE matches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER,
            detected_at TEXT NOT NULL,
            result TEXT NOT NULL,
            rank_before REAL,
            rank_after REAL,
            room_type TEXT NOT NULL DEFAULT 'random',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO matches (session_id, detected_at, result, room_type, created_at, updated_at) VALUES
            (1, '2026-09-08T23:00:00+09:00', 'win', 'private', 'x', 'x'),
            (1, '2026-09-08T23:05:00+09:00', 'lose', 'private', 'x', 'x'),
            (2, '2026-09-11T23:00:00+09:00', 'lose', 'random', 'x', 'x'),
            (2, '2026-09-11T23:08:00+09:00', 'win', 'private', 'x', 'x'),
            (3, '2026-09-12T23:00:00+09:00', 'win', 'random', 'x', 'x');
        """
    )
    legacy_conn.commit()
    legacy_conn.close()

    conn = connect(db_path)

    rows = conn.execute("SELECT id, private_room_id FROM matches ORDER BY id").fetchall()
    rooms = [row["private_room_id"] for row in rows]
    assert rooms[0] == rooms[1]
    assert rooms[2] is None
    assert rooms[3] not in (None, rooms[0])
    assert rooms[4] is None
    sessions = [row["session_id"] for row in conn.execute("SELECT session_id FROM private_rooms ORDER BY id")]
    assert sessions == [1, 2]

    # 2回目の接続では何もしない
    conn.close()
    conn = connect(db_path)
    assert _room_count(conn) == 2
