"""Issue #509/#511: 専用部屋一覧ページ・個別ページのテスト。"""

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
    update_private_room,
)
from nss_tracker.state.match_state import MatchResult
from nss_tracker.timeutil import JST
from nss_tracker.web.server import (
    _build_room_goal_ranking,
    _build_room_run_chart,
    _format_private_room_started_at,
    create_app,
)

_BASE_TIME = datetime(2026, 10, 2, 22, 11, 8, tzinfo=JST)


@pytest.fixture(autouse=True)
def _private_room_type(monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")


def _save(conn, session_id, minutes, result="win", score=None, interrupted=False):
    return save_match_result(
        conn,
        MatchResult(
            result=result,
            rank_before=None,
            rank_after=None,
            league_changed=None,
            detected_at=_BASE_TIME + timedelta(minutes=minutes),
            score=score,
            interrupted=interrupted,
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


# --- Issue #511: 個別ページの中身と編集 ---


def _add_goal(conn, match_id, scorer, assist=None):
    now = _BASE_TIME.isoformat()
    conn.execute(
        "INSERT INTO goals (match_id, detected_at, scorer_name, assist_name, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (match_id, now, scorer, assist, now, now),
    )
    conn.commit()


def test_run_chart_tracks_wins_minus_losses():
    chart = _build_room_run_chart(["win", "lose", "draw", "win", "win"])

    ys = [point["y"] for point in chart["points"]]
    # 勝ち越し数は 1, 0, 0, 1, 2。値が大きいほど上(yが小さい)
    assert ys[0] < ys[1] and ys[1] == ys[2] and ys[3] == ys[0] and ys[4] < ys[3]
    assert chart["final_label"] == "+2"
    # 縦軸は0と実際の値(0〜+2)を含む範囲に上下1ずつ余白を足す
    assert [line["label"] for line in chart["grid_lines"]] == ["-1", "0", "+1", "+2", "+3"]
    assert [line["is_zero"] for line in chart["grid_lines"]] == [False, True, False, False, False]


def test_run_chart_single_match_and_label_thinning():
    single = _build_room_run_chart(["lose"])
    assert single["final_label"] == "-1"
    assert len(single["points"]) == 1

    many = _build_room_run_chart(["win"] * 25)
    labels = [point["label"] for point in many["points"]]
    assert labels[0] == "1" and labels[4] == "5" and labels[1] == ""


def test_goal_ranking_counts_goals_and_assists_and_skips_missing_names():
    rows = [
        {"scorer_name": "A", "assist_name": "B"},
        {"scorer_name": "A", "assist_name": None},
        {"scorer_name": "B", "assist_name": "C"},
        {"scorer_name": None, "assist_name": None},
    ]

    ranking = _build_room_goal_ranking(rows)

    assert [(p["name"], p["goals"], p["assists"]) for p in ranking] == [("A", 2, 0), ("B", 1, 1), ("C", 0, 1)]
    assert ranking[0]["bar_px"] > ranking[1]["bar_px"] > 0
    assert ranking[2]["bar_px"] == 0


def test_private_room_page_shows_summary_ranking_and_interrupted(client_and_conn):
    client, conn = client_and_conn
    session_id = create_session(conn)
    first = _save(conn, session_id, 0, "win", score=(2, 1))
    second = _save(conn, session_id, 5, "draw", score=(1, 1), interrupted=True)
    _add_goal(conn, first, "選手X", "選手Y")
    _add_goal(conn, first, "選手X")
    _add_goal(conn, second, "選手Y")

    text = client.get(f"/private-rooms/{_room_of(conn, first)}").text

    assert "得点-失点 <b>3-2</b>" in text
    assert "中断 <b>1</b>" in text
    assert "pr-tag-interrupted" in text
    assert text.index("選手X") < text.index("選手Y")
    assert "<polyline" in text


def test_private_room_page_hides_score_and_interrupted_when_absent(client_and_conn):
    client, conn = client_and_conn
    first = _save(conn, create_session(conn), 0, "win")

    text = client.get(f"/private-rooms/{_room_of(conn, first)}").text

    assert "得点-失点" not in text
    assert "中断 <b>" not in text
    assert "記録されたゴールはありません" in text


def test_private_room_ranking_skips_excluded_matches(client_and_conn):
    client, conn = client_and_conn
    session_id = create_session(conn)
    kept = _save(conn, session_id, 0)
    excluded = _save(conn, session_id, 5)
    _add_goal(conn, kept, "選手X")
    _add_goal(conn, excluded, "選手Z")
    set_match_excluded(conn, excluded, True)

    text = client.get(f"/private-rooms/{_room_of(conn, kept)}").text

    assert "選手X" in text
    assert "選手Z" not in text


def test_update_private_room_saves_and_clears_values():
    conn = connect(":memory:")
    room_id = _room_of(conn, _save(conn, create_session(conn), 0))
    started = datetime(2026, 10, 2, 22, 0, tzinfo=JST)

    update_private_room(conn, room_id, title="金曜", host_name="ホスト", started_at=started)
    row = conn.execute("SELECT * FROM private_rooms WHERE id = ?", (room_id,)).fetchone()
    assert (row["title"], row["host_name"]) == ("金曜", "ホスト")
    assert datetime.fromisoformat(row["started_at"]) == started

    update_private_room(conn, room_id, title=None, host_name=None, started_at=None)
    row = conn.execute("SELECT * FROM private_rooms WHERE id = ?", (room_id,)).fetchone()
    assert (row["title"], row["host_name"], row["started_at"]) == (None, None, None)

    with pytest.raises(ValueError):
        update_private_room(conn, 999, title=None, host_name=None, started_at=None)


def test_private_room_edit_form_updates_room(client_and_conn):
    client, conn = client_and_conn
    room_id = _room_of(conn, _save(conn, create_session(conn), 0))

    response = client.post(
        f"/private-rooms/{room_id}",
        data={"title": " 金曜の部屋 ", "host_name": "ホスト", "started_at": "2026-10-02T21:30"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/private-rooms/{room_id}?status=saved"
    text = client.get(f"/private-rooms/{room_id}?status=saved").text
    assert "保存しました" in text
    assert "金曜の部屋" in text and "ホスト" in text
    assert "2026/10/02(金) 21:30 開始" in text
    assert 'value="2026-10-02T21:30"' in text
    # 一覧にも反映される
    assert "2026/10/02(金) 21:30" in client.get("/private-rooms").text


def test_private_room_edit_blank_started_at_returns_to_automatic(client_and_conn):
    client, conn = client_and_conn
    room_id = _room_of(conn, _save(conn, create_session(conn), 0))
    client.post(f"/private-rooms/{room_id}", data={"started_at": "2026-10-02T21:30"})

    client.post(f"/private-rooms/{room_id}", data={"title": "", "host_name": "", "started_at": ""})

    text = client.get(f"/private-rooms/{room_id}").text
    assert "2026/10/02(金) 22:11 開始" in text
    assert "（未設定）" in text


def test_private_room_edit_rejects_bad_started_at(client_and_conn):
    client, conn = client_and_conn
    room_id = _room_of(conn, _save(conn, create_session(conn), 0))

    response = client.post(f"/private-rooms/{room_id}", data={"started_at": "あした"}, follow_redirects=False)

    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    text = client.get(response.headers["location"]).text
    assert "開始時刻の形式が正しくありません" in text
    assert fetch_private_room(conn, room_id)["started_at"] is None


def test_private_room_edit_unknown_room_returns_404(client_and_conn):
    client, _ = client_and_conn

    assert client.post("/private-rooms/999", data={"title": "x"}).status_code == 404
