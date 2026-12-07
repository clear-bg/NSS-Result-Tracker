"""Issue #509/#511: 専用部屋一覧ページ・個別ページのテスト。"""

import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nss_tracker import match_activity, private_room
from nss_tracker.database.db import (
    connect,
    create_session,
    fetch_adjacent_private_rooms,
    fetch_private_room,
    fetch_private_room_matches,
    fetch_private_rooms,
    merge_private_rooms,
    save_match_result,
    set_match_excluded,
    split_private_room,
    update_private_room,
)
from nss_tracker.state.match_state import MatchResult
from nss_tracker.timeutil import JST
from nss_tracker.web.server import (
    _build_room_player_records,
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


def test_player_records_count_goals_and_assists_and_skip_missing_names():
    def _row(scorer, assist):
        # Issue #530: プレイヤーに結び付いていないゴール(読んだ名前ごとに数える)
        return {
            "scorer_name": scorer,
            "assist_name": assist,
            "scorer_player_id": None,
            "scorer_player_name": None,
            "assist_player_id": None,
            "assist_player_name": None,
        }

    rows = [_row("A", "B"), _row("A", None), _row("B", "C"), _row(None, None)]

    records = _build_room_player_records(rows)

    assert [(p["name"], p["goals"], p["assists"], p["ga"]) for p in records] == [
        ("A", 2, 0, 2),
        ("B", 1, 1, 2),
        ("C", 0, 1, 1),
    ]
    # 出場者の記録が無ければ出場・勝率は数えない
    assert all(p["played"] is None and p["rate"] is None and p["team"] is None for p in records)


def test_player_records_count_appearances_and_win_rate_from_each_side():
    def _participant(side, player_id, name):
        return {"side": side, "player_id": player_id, "player_name": name}

    matches = [{"id": 1, "result": "win"}, {"id": 2, "result": "lose"}, {"id": 3, "result": "draw"}]
    participants = {
        # Aは3試合とも自チーム。Bは1試合目は相手、2試合目は自チーム
        1: [_participant("mine", 1, "A"), _participant("opponent", 2, "B"), _participant("opponent", None, None)],
        2: [_participant("mine", 1, "A"), _participant("mine", 2, "B")],
        3: [_participant("mine", 1, "A"), _participant("opponent", 3, "C")],
    }
    goals = [
        {"scorer_name": "a", "assist_name": None, "scorer_player_id": 3, "scorer_player_name": "C",
         "assist_player_id": None, "assist_player_name": None},
    ]

    records = {p["name"]: p for p in _build_room_player_records(goals, matches, participants, {"mine": "red", "opponent": "blue"})}

    # ゴールのある人が先、出場しただけの人も並ぶ
    assert [p["name"] for p in _build_room_player_records(goals, matches, participants)] == ["C", "A", "B"]
    assert (records["A"]["played"], records["A"]["rate"], records["A"]["team"]) == (3, 33, "red")
    # 相手側で出た試合は、相手が負けていればその人の勝ち。引き分けは勝ちに数えない
    assert (records["B"]["played"], records["B"]["rate"]) == (2, 0)
    assert (records["C"]["played"], records["C"]["rate"], records["C"]["team"]) == (1, 0, "blue")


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
    assert "選手ごとの記録" in text and 'data-sort-key="assists"' in text
    assert 'data-name="選手X" data-played="" data-goals="2" data-assists="0" data-ga="2" data-rate=""' in text
    assert "<polyline" in text


def test_private_room_page_hides_score_and_interrupted_when_absent(client_and_conn):
    client, conn = client_and_conn
    first = _save(conn, create_session(conn), 0, "win")

    text = client.get(f"/private-rooms/{_room_of(conn, first)}").text

    assert "得点-失点" not in text
    assert "中断 <b>" not in text
    assert "記録されたゴール・出場者はありません" in text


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


# --- Issue #513: 部屋を分ける・つなげる ---


def _two_rooms(conn):
    """同じ起動の中に、試合2つずつの部屋を2つ作る。"""
    session_id = create_session(conn)
    a1 = _save(conn, session_id, 0)
    a2 = _save(conn, session_id, 5, "lose")
    private_room.request_new_room()
    b1 = _save(conn, session_id, 30)
    b2 = _save(conn, session_id, 35)
    return (a1, a2, b1, b2)


def test_split_private_room_moves_later_matches_to_new_room():
    conn = connect(":memory:")
    session_id = create_session(conn)
    m1 = _save(conn, session_id, 0)
    m2 = _save(conn, session_id, 5)
    m3 = _save(conn, session_id, 10)
    room_id = _room_of(conn, m1)
    update_private_room(conn, room_id, title="元の部屋", host_name="ホスト", started_at=None)

    new_room_id = split_private_room(conn, room_id, m2)

    assert _room_of(conn, m1) == room_id
    assert _room_of(conn, m2) == _room_of(conn, m3) == new_room_id
    new_room = conn.execute("SELECT * FROM private_rooms WHERE id = ?", (new_room_id,)).fetchone()
    assert (new_room["title"], new_room["host_name"], new_room["session_id"]) == (None, None, session_id)
    assert fetch_private_room(conn, room_id)["title"] == "元の部屋"


def test_split_private_room_moves_excluded_matches_by_order():
    conn = connect(":memory:")
    session_id = create_session(conn)
    m1 = _save(conn, session_id, 0)
    m2 = _save(conn, session_id, 5)
    excluded = _save(conn, session_id, 10)
    set_match_excluded(conn, excluded, True)

    new_room_id = split_private_room(conn, _room_of(conn, m1), m2)

    assert _room_of(conn, excluded) == new_room_id


def test_split_private_room_rejects_first_match_and_other_rooms_match():
    conn = connect(":memory:")
    a1, _, b1, _ = _two_rooms(conn)

    with pytest.raises(ValueError):
        split_private_room(conn, _room_of(conn, a1), a1)
    with pytest.raises(ValueError):
        split_private_room(conn, _room_of(conn, a1), b1)


def test_fetch_adjacent_private_rooms():
    conn = connect(":memory:")
    a1, _, b1, _ = _two_rooms(conn)
    room_a, room_b = _room_of(conn, a1), _room_of(conn, b1)

    previous_a, next_a = fetch_adjacent_private_rooms(conn, room_a)
    previous_b, next_b = fetch_adjacent_private_rooms(conn, room_b)

    assert previous_a is None and next_a["id"] == room_b
    assert previous_b["id"] == room_a and next_b is None


def test_merge_private_rooms_keeps_earlier_values_and_fills_blanks():
    conn = connect(":memory:")
    a1, a2, b1, b2 = _two_rooms(conn)
    room_a, room_b = _room_of(conn, a1), _room_of(conn, b1)
    update_private_room(conn, room_a, title="先の部屋", host_name=None, started_at=None)
    later_start = _BASE_TIME + timedelta(minutes=29)
    update_private_room(conn, room_b, title="後の部屋", host_name="後のホスト", started_at=later_start)

    merge_private_rooms(conn, room_a, room_b)

    assert {_room_of(conn, match_id) for match_id in (a1, a2, b1, b2)} == {room_a}
    merged = conn.execute("SELECT * FROM private_rooms WHERE id = ?", (room_a,)).fetchone()
    assert (merged["title"], merged["host_name"], merged["started_at"]) == ("先の部屋", "後のホスト", None)
    # 試合が無くなった部屋は削除しない
    assert conn.execute("SELECT COUNT(*) FROM private_rooms WHERE id = ?", (room_b,)).fetchone()[0] == 1
    assert [row["id"] for row in fetch_private_rooms(conn)] == [room_a]


def test_merge_private_rooms_rejects_non_adjacent_rooms():
    conn = connect(":memory:")
    a1, _, b1, _ = _two_rooms(conn)
    private_room.request_new_room()
    c1 = _save(conn, conn.execute("SELECT session_id FROM matches WHERE id = ?", (a1,)).fetchone()[0], 60)

    with pytest.raises(ValueError):
        merge_private_rooms(conn, _room_of(conn, a1), _room_of(conn, c1))
    with pytest.raises(ValueError):
        merge_private_rooms(conn, _room_of(conn, b1), _room_of(conn, a1))


def test_merge_private_rooms_across_sessions():
    conn = connect(":memory:")
    first = _save(conn, create_session(conn), 0)
    second = _save(conn, create_session(conn), 20)
    assert _room_of(conn, first) != _room_of(conn, second)

    merge_private_rooms(conn, _room_of(conn, first), _room_of(conn, second))

    assert _room_of(conn, second) == _room_of(conn, first)


def test_new_match_after_merge_joins_merged_room():
    conn = connect(":memory:")
    session_id = create_session(conn)
    first = _save(conn, session_id, 0)
    private_room.request_new_room()
    second = _save(conn, session_id, 20)
    merge_private_rooms(conn, _room_of(conn, first), _room_of(conn, second))

    third = _save(conn, session_id, 25)

    assert _room_of(conn, third) == _room_of(conn, first)


def test_private_room_page_shows_split_and_merge_controls(client_and_conn):
    client, conn = client_and_conn
    a1, a2, b1, _ = _two_rooms(conn)

    text = client.get(f"/private-rooms/{_room_of(conn, b1)}").text

    assert "部屋を分ける・つなげる" in text
    assert 'id="pr-manage" hidden' in text
    assert f'name="match_id" value="{a1}"' not in text
    assert f'name="target_room_id" value="{_room_of(conn, a1)}"' in text
    assert "間隔 25分後" in text
    assert "つなげられる部屋がありません" in text  # 次の部屋は無い
    # 部屋の1試合目には「ここから分ける」を出さない
    text_a = client.get(f"/private-rooms/{_room_of(conn, a1)}").text
    assert f'value="{a2}"' in text_a and f'name="match_id" value="{a1}"' not in text_a


def test_private_room_split_route(client_and_conn):
    client, conn = client_and_conn
    session_id = create_session(conn)
    m1 = _save(conn, session_id, 0)
    m2 = _save(conn, session_id, 5)
    room_id = _room_of(conn, m1)

    response = client.post(f"/private-rooms/{room_id}/split", data={"match_id": m2}, follow_redirects=False)

    new_room_id = _room_of(conn, m2)
    assert new_room_id != room_id
    assert response.headers["location"] == f"/private-rooms/{room_id}?status=split&new_room={new_room_id}"
    assert f'href="/private-rooms/{new_room_id}"' in client.get(response.headers["location"]).text


def test_private_room_split_route_rejects_first_match(client_and_conn):
    client, conn = client_and_conn
    m1 = _save(conn, create_session(conn), 0)
    room_id = _room_of(conn, m1)

    response = client.post(f"/private-rooms/{room_id}/split", data={"match_id": m1}, follow_redirects=False)

    assert "error=" in response.headers["location"]
    assert _room_of(conn, m1) == room_id


def test_private_room_merge_route_redirects_to_earlier_room(client_and_conn):
    client, conn = client_and_conn
    a1, _, b1, _ = _two_rooms(conn)
    room_a, room_b = _room_of(conn, a1), _room_of(conn, b1)

    response = client.post(f"/private-rooms/{room_b}/merge", data={"target_room_id": room_a}, follow_redirects=False)

    assert response.headers["location"] == f"/private-rooms/{room_a}?status=merged"
    assert _room_of(conn, b1) == room_a
    assert client.get(f"/private-rooms/{room_b}").status_code == 404


def test_private_room_merge_route_rejects_non_adjacent(client_and_conn):
    client, conn = client_and_conn
    a1, _, b1, _ = _two_rooms(conn)

    response = client.post(
        f"/private-rooms/{_room_of(conn, a1)}/merge", data={"target_room_id": 999}, follow_redirects=False
    )

    assert "error=" in response.headers["location"]
    assert _room_of(conn, b1) != _room_of(conn, a1)


def test_private_room_split_and_merge_blocked_while_in_progress(client_and_conn, monkeypatch):
    client, conn = client_and_conn
    a1, a2, b1, _ = _two_rooms(conn)
    room_a, room_b = _room_of(conn, a1), _room_of(conn, b1)
    monkeypatch.setattr(match_activity, "is_in_progress", lambda: True)

    split = client.post(f"/private-rooms/{room_a}/split", data={"match_id": a2}, follow_redirects=False)
    merge = client.post(f"/private-rooms/{room_a}/merge", data={"target_room_id": room_b}, follow_redirects=False)

    assert "error=" in split.headers["location"] and "error=" in merge.headers["location"]
    assert _room_of(conn, a2) == room_a and _room_of(conn, b1) == room_b
    page = client.get(f"/private-rooms/{room_a}").text
    assert "試合の処理中は部屋を分ける・つなげる操作ができません" in page
    assert "disabled>ここから分ける" in page


_STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "nss_tracker" / "web" / "static"
_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "src" / "nss_tracker" / "web" / "templates"


def test_hidden_elements_in_room_page_are_not_overridden_by_display_rules():
    """Issue #540: hidden属性で隠す要素のクラスにdisplay指定があれば、[hidden]の打ち消しも要る。

    .rm-form { display: flex; } がhidden属性より優先され、編集欄が最初から開いていた。
    """
    css = (_STATIC_DIR / "private_rooms.css").read_text(encoding="utf-8")
    missing = []
    for template in ("private_room.html", "_room_lineup_form.html"):
        text = (_TEMPLATES_DIR / template).read_text(encoding="utf-8")
        for tag in re.findall(r"<[a-z]+\b[^>]*\bhidden\b[^>]*>", text):
            class_match = re.search(r'class="([^"{]+)"', tag)
            if class_match is None:
                continue
            for name in class_match.group(1).split():
                rule = re.search(r"(?:^|\n)\." + re.escape(name) + r"\s*\{([^}]*)\}", css)
                if rule is None or "display" not in rule.group(1):
                    continue
                if not re.search(r"\." + re.escape(name) + r"\[hidden\]", css):
                    missing.append(f"{template}: .{name}")

    assert missing == []
