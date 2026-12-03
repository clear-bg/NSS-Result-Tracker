"""Issue #518: 大会(入力の検証・出場スタイル・チームの合計、DB、大会一覧/大会ページ、部屋との紐付け)のテスト。

名前はすべて架空のもの(実在のプレイヤー・大会名をテストに書かない)。
"""

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nss_tracker import private_room
from nss_tracker.database import players as player_db
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.database.db import (
    connect,
    create_session,
    fetch_adjacent_private_rooms,
    fetch_private_rooms,
    save_match_result,
    set_private_room_tournament,
    split_private_room,
)
from nss_tracker.players import PeakRank, PlayerInput, PlayerInputError
from nss_tracker.state.match_state import MatchResult
from nss_tracker.timeutil import JST
from nss_tracker.tournaments import core
from nss_tracker.tournaments.core import TournamentInputError
from nss_tracker.web.server import create_app

_BASE_TIME = datetime(2026, 10, 2, 22, 0, tzinfo=JST)


@pytest.fixture(autouse=True)
def _private_room_type(monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")


def _tournament_input(name="冬の架空カップ", entry_format="team4", days=()):
    return core.parse_tournament_input(name=name, entry_format=entry_format, host_name="", memo="", days=days)


def _player(conn, name, both=None, leg=None):
    return player_db.create_player(conn, PlayerInput(name, both, leg, None))


def _save(conn, session_id, minutes, result="win"):
    return save_match_result(
        conn,
        MatchResult(
            result=result,
            rank_before=None,
            rank_after=None,
            league_changed=None,
            detected_at=_BASE_TIME + timedelta(minutes=minutes),
        ),
        session_id=session_id,
    )


def _room_of(conn, match_id):
    return conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (match_id,)).fetchone()[0]


# --- 入力の検証 -------------------------------------------------------------


@pytest.mark.parametrize("code", ["winter_cup_2026", "ab", "a1"])
def test_validate_code_accepts_package_names(code):
    assert core.validate_code(f" {code} ") == code


@pytest.mark.parametrize("code", ["", "a", "Winter", "winter-cup", "1cup", "_cup", "core", "a" * 41])
def test_validate_code_rejects_invalid_codes(code):
    with pytest.raises(TournamentInputError):
        core.validate_code(code)


def test_parse_tournament_input_sorts_days_and_ignores_blanks():
    parsed = core.parse_tournament_input(
        name=" 架空杯 ",
        entry_format="tag2",
        host_name=" ",
        memo="",
        days=["2026-12-27T21:00", "", "2026-12-20T21:00", "2026-12-20T21:00"],
    )
    assert parsed.name == "架空杯"
    assert parsed.host_name is None
    assert [day.strftime("%m/%d") for day in parsed.days] == ["12/20", "12/27"]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"name": " "}, "大会名"),
        ({"entry_format": "team3"}, "形式"),
        ({"days": ["2026/12/20 21:00"]}, "形式が正しくありません"),
    ],
)
def test_parse_tournament_input_rejects_invalid_values(kwargs, message):
    values = {"name": "架空杯", "entry_format": "team4", "host_name": "", "memo": "", "days": []}
    values.update(kwargs)
    with pytest.raises(TournamentInputError, match=message):
        core.parse_tournament_input(**values)


# --- 出場スタイル・チームの合計 -------------------------------------------------


@pytest.mark.parametrize(
    ("both", "leg", "expected"),
    [
        (PeakRank("∞", 30), None, "both"),
        (None, PeakRank("S", 5), "leg"),
        (PeakRank("S", 9), PeakRank("∞", 1), "leg"),
        (PeakRank("∞", 10), PeakRank("∞", 10), "both"),
        (PeakRank("∞", 10), PeakRank("∞", 3), "both"),
    ],
)
def test_auto_play_style(both, leg, expected):
    assert core.auto_play_style(both, leg) == expected


def test_resolve_play_style_prefers_override():
    both, leg = PeakRank("∞", 10), PeakRank("∞", 20)
    assert core.displayed_rank(both, leg, "auto") == leg
    assert core.displayed_rank(both, leg, "both") == both
    assert core.displayed_rank(both, None, "leg") is None


def test_team_rank_total_sums_unified_scale():
    ranks = [PeakRank("∞", 30), PeakRank("S", 9), PeakRank("A", 29), PeakRank("∞", 0)]
    assert core.team_rank_total(ranks, 4) == core.TeamRankTotal(total=30 - 1 - 11 + 0, counted=4, unknown=0)


def test_team_rank_total_uses_top_four_of_five():
    ranks = [PeakRank("∞", 30), PeakRank("∞", 20), PeakRank("∞", 10), PeakRank("S", 0), PeakRank("∞", 5)]
    assert core.team_rank_total(ranks, 4).total == 30 + 20 + 10 + 5


def test_team_rank_total_counts_unknown_ranks():
    ranks = [PeakRank("∞", 30), PeakRank("B", 3), None]
    assert core.team_rank_total(ranks, 4) == core.TeamRankTotal(total=30, counted=1, unknown=2)
    assert core.team_rank_total([], 4) == core.TeamRankTotal(total=None, counted=0, unknown=0)


def test_is_finished_and_countdown():
    days = [datetime(2026, 12, 20, 21, 0, tzinfo=JST), datetime(2026, 12, 27, 21, 0, tzinfo=JST)]
    assert core.countdown_text(days, date(2026, 12, 3)) == "あと17日"
    assert core.countdown_text(days, date(2026, 12, 20)) == "今日"
    assert core.countdown_text(days, date(2026, 12, 23)) == "開催中"
    assert not core.is_finished(days, date(2026, 12, 27))
    assert core.is_finished(days, date(2026, 12, 28))
    assert not core.is_finished([], date(2030, 1, 1))
    assert core.countdown_text([], date(2026, 12, 3)) is None


# --- DB ---------------------------------------------------------------------


def test_create_tournament_rejects_duplicate_code():
    conn = connect(":memory:")
    tournament_db.create_tournament(conn, "cup", _tournament_input())
    with pytest.raises(TournamentInputError, match="既に使われて"):
        tournament_db.create_tournament(conn, "cup", _tournament_input("別の大会"))


def test_update_tournament_keeps_format_while_entries_exist():
    conn = connect(":memory:")
    tournament_id = tournament_db.create_tournament(conn, "cup", _tournament_input())
    tournament_db.update_tournament(conn, tournament_id, _tournament_input(entry_format="tag2"))
    tournament_db.create_entry(conn, tournament_id, None, False)
    with pytest.raises(TournamentInputError, match="形式"):
        tournament_db.update_tournament(conn, tournament_id, _tournament_input(entry_format="team4"))


def test_only_one_entry_is_mine():
    conn = connect(":memory:")
    tournament_id = tournament_db.create_tournament(conn, "cup", _tournament_input())
    first = tournament_db.create_entry(conn, tournament_id, "チームA", True)
    second = tournament_db.create_entry(conn, tournament_id, "チームB", True)
    mine = [entry.id for entry in tournament_db.fetch_entries(conn, tournament_id) if entry.is_mine]
    assert mine == [second]
    tournament_db.update_entry(
        conn, tournament_id, first, name="チームA", is_mine=True, play_styles={}, removed_member_ids=set()
    )
    mine = [entry.id for entry in tournament_db.fetch_entries(conn, tournament_id) if entry.is_mine]
    assert mine == [first]


def test_add_entry_member_by_alias_and_rejects_duplicates_and_overflow():
    conn = connect(":memory:")
    tournament_id = tournament_db.create_tournament(conn, "tag", _tournament_input(entry_format="tag2"))
    first = tournament_db.create_entry(conn, tournament_id, "タッグA", False)
    second = tournament_db.create_entry(conn, tournament_id, "タッグB", False)
    taro = _player(conn, "Taro", PeakRank("∞", 20))
    player_db.add_alias(conn, taro, "たろー")
    _player(conn, "Jiro", PeakRank("∞", 10))
    _player(conn, "Saburo", PeakRank("∞", 5))

    tournament_db.add_entry_member(conn, tournament_id, first, "たろー")
    with pytest.raises(TournamentInputError, match="既にこの大会"):
        tournament_db.add_entry_member(conn, tournament_id, second, "taro")
    tournament_db.add_entry_member(conn, tournament_id, first, "Jiro")
    with pytest.raises(TournamentInputError, match="2人まで"):
        tournament_db.add_entry_member(conn, tournament_id, first, "Saburo")
    with pytest.raises(TournamentInputError, match="プレイヤーDBにいません"):
        tournament_db.add_entry_member(conn, tournament_id, second, "Shiro")

    assert tournament_db.available_player_names(conn, tournament_id) == ["Saburo"]


def test_update_entry_changes_play_style_and_removes_members():
    conn = connect(":memory:")
    tournament_id = tournament_db.create_tournament(conn, "cup", _tournament_input())
    entry_id = tournament_db.create_entry(conn, tournament_id, None, False)
    _player(conn, "Taro", PeakRank("∞", 20), PeakRank("∞", 30))
    _player(conn, "Jiro", PeakRank("∞", 10))
    tournament_db.add_entry_member(conn, tournament_id, entry_id, "Taro")
    tournament_db.add_entry_member(conn, tournament_id, entry_id, "Jiro")
    taro, jiro = tournament_db.fetch_entries(conn, tournament_id)[0].members

    tournament_db.update_entry(
        conn,
        tournament_id,
        entry_id,
        name="チームA",
        is_mine=False,
        play_styles={taro.id: "both"},
        removed_member_ids={jiro.id},
    )

    (entry,) = tournament_db.fetch_entries(conn, tournament_id)
    assert entry.name == "チームA"
    assert [(member.name, member.play_style) for member in entry.members] == [("Taro", "both")]
    with pytest.raises(TournamentInputError):
        tournament_db.update_entry(
            conn, tournament_id, entry_id, name=None, is_mine=False, play_styles={taro.id: "foot"}, removed_member_ids=set()
        )


def test_player_in_entry_cannot_be_deleted():
    conn = connect(":memory:")
    tournament_id = tournament_db.create_tournament(conn, "cup", _tournament_input())
    entry_id = tournament_db.create_entry(conn, tournament_id, None, False)
    player_id = _player(conn, "Taro", PeakRank("∞", 20))
    tournament_db.add_entry_member(conn, tournament_id, entry_id, "Taro")

    with pytest.raises(PlayerInputError, match="冬の架空カップ"):
        player_db.delete_player(conn, player_id)

    tournament_db.delete_entry(conn, tournament_id, entry_id)
    player_db.delete_player(conn, player_id)


def test_tournament_with_rooms_cannot_be_deleted():
    conn = connect(":memory:")
    tournament_id = tournament_db.create_tournament(conn, "cup", _tournament_input())
    tournament_db.create_entry(conn, tournament_id, None, False)
    session_id = create_session(conn)
    room_id = _room_of(conn, _save(conn, session_id, 0))
    set_private_room_tournament(conn, room_id, tournament_id=tournament_id, tournament_kind="practice", stage_name=None)

    with pytest.raises(TournamentInputError, match="部屋"):
        tournament_db.delete_tournament(conn, tournament_id)

    set_private_room_tournament(conn, room_id, tournament_id=None, tournament_kind=None, stage_name=None)
    tournament_db.delete_tournament(conn, tournament_id)
    assert tournament_db.fetch_tournaments(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM tournament_entries").fetchone()[0] == 0


# --- 部屋との紐付け -----------------------------------------------------------


def test_tournament_rooms_are_hidden_from_private_rooms_and_split_by_kind():
    conn = connect(":memory:")
    tournament_id = tournament_db.create_tournament(conn, "cup", _tournament_input())
    session_id = create_session(conn)
    plain = _room_of(conn, _save(conn, session_id, 0))
    private_room.request_new_room()
    practice = _room_of(conn, _save(conn, session_id, 30))
    private_room.request_new_room()
    main = _room_of(conn, _save(conn, session_id, 60))
    set_private_room_tournament(conn, practice, tournament_id=tournament_id, tournament_kind="practice", stage_name="無視")
    set_private_room_tournament(conn, main, tournament_id=tournament_id, tournament_kind="main", stage_name="予選")

    assert [row["id"] for row in fetch_private_rooms(conn)] == [plain]
    assert [row["id"] for row in fetch_private_rooms(conn, tournament_id, "practice")] == [practice]
    (main_row,) = fetch_private_rooms(conn, tournament_id, "main")
    assert (main_row["id"], main_row["stage_name"]) == (main, "予選")
    # 段階名は本番の部屋にだけ残す
    assert fetch_private_rooms(conn, tournament_id, "practice")[0]["stage_name"] is None
    # 隣り合う部屋は同じまとまりの中だけで探す
    assert fetch_adjacent_private_rooms(conn, plain) == (None, None)


def test_split_tournament_room_keeps_link():
    conn = connect(":memory:")
    tournament_id = tournament_db.create_tournament(conn, "cup", _tournament_input())
    session_id = create_session(conn)
    _save(conn, session_id, 0)
    second = _save(conn, session_id, 5)
    room_id = _room_of(conn, second)
    set_private_room_tournament(conn, room_id, tournament_id=tournament_id, tournament_kind="main", stage_name="決勝")

    new_room_id = split_private_room(conn, room_id, second)

    row = conn.execute("SELECT * FROM private_rooms WHERE id = ?", (new_room_id,)).fetchone()
    assert (row["tournament_id"], row["tournament_kind"], row["stage_name"]) == (tournament_id, "main", "決勝")


# --- ページ -------------------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path):
    db_path = tmp_path / "tracker.db"
    return TestClient(create_app(db_path)), db_path


def test_tournament_pages_create_entry_and_show_team_total(client):
    client, db_path = client
    conn = connect(str(db_path))
    for name, both, leg in [
        ("Taro", PeakRank("∞", 30), None),
        ("Jiro", PeakRank("S", 9), PeakRank("∞", 5)),
        ("Saburo", PeakRank("∞", 10), PeakRank("∞", 40)),
        ("Shiro", PeakRank("∞", 1), None),
        ("Goro", PeakRank("∞", 20), None),
    ]:
        _player(conn, name, both, leg)
    conn.close()

    response = client.post(
        "/tournaments",
        data={"code": "fake_cup", "name": "架空カップ", "entry_format": "team4", "day": ["", "2099-01-02T21:00"]},
        follow_redirects=False,
    )
    assert response.status_code == 303
    tournament_url = response.headers["location"].split("?")[0]
    page = client.get(tournament_url).text
    assert "自分のチームが未設定" in page

    response = client.post(f"{tournament_url}/entries", data={"name": "チームA", "is_mine": "on"}, follow_redirects=False)
    entry_id = int(response.headers["location"].split("entry=")[1].split("&")[0])
    for name in ["Taro", "Jiro", "Saburo"]:
        client.post(f"{tournament_url}/entries/{entry_id}/members", data={"player_name": name})
    page = client.get(tournament_url).text
    assert "メンバー3/4" in page
    assert "自分のチームが未設定" not in page
    # Jiroはレッグバンド(∞5)、Saburoもレッグバンド(∞40)。30 + 5 + 40
    assert "<b>75</b>" in page

    for name in ["Shiro", "Goro"]:
        client.post(f"{tournament_url}/entries/{entry_id}/members", data={"player_name": name})
    page = client.get(tournament_url).text
    # 5人のうち高い4人: 40 + 30 + 20 + 5
    assert "<b>95</b>" in page
    assert "メンバー" in page and "メンバー5/4" not in page

    response = client.post(f"{tournament_url}/entries/{entry_id}/members", data={"player_name": "Taro"})
    assert "5人まで" in response.text
    response = client.post(f"{tournament_url}/entries", data={"name": "チームB"}, follow_redirects=False)
    other_id = int(response.headers["location"].split("entry=")[1].split("&")[0])
    response = client.post(f"{tournament_url}/entries/{other_id}/members", data={"player_name": "Taro"})
    assert "既にこの大会" in response.text

    listing = client.get("/tournaments").text
    assert "架空カップ" in listing and "これから" in listing


def test_tournament_page_shows_override_marker(client):
    client, db_path = client
    conn = connect(str(db_path))
    tournament_id = tournament_db.create_tournament(conn, "cup", _tournament_input())
    entry_id = tournament_db.create_entry(conn, tournament_id, None, True)
    _player(conn, "Taro", PeakRank("∞", 20), PeakRank("∞", 30))
    member_id = tournament_db.add_entry_member(conn, tournament_id, entry_id, "Taro")
    conn.close()

    client.post(f"/tournaments/{tournament_id}/entries/{entry_id}", data={"name": "", "is_mine": "on", f"style_{member_id}": "both"})

    page = client.get(f"/tournaments/{tournament_id}").text
    assert "大会のみ" in page
    assert "∞20" in page


def test_tournament_create_shows_error_and_keeps_input(client):
    client, _ = client
    response = client.post(
        "/tournaments", data={"code": "Bad-Code", "name": "架空カップ", "entry_format": "team4", "memo": "ルールの下書き"}
    )
    assert response.status_code == 400
    assert "英小文字" in response.text
    assert "ルールの下書き" in response.text


def test_private_room_page_links_room_to_tournament(client):
    client, db_path = client
    conn = connect(str(db_path))
    tournament_id = tournament_db.create_tournament(conn, "cup", _tournament_input())
    session_id = create_session(conn)
    room_id = _room_of(conn, _save(conn, session_id, 0))
    conn.close()

    response = client.post(
        f"/private-rooms/{room_id}",
        data={"title": "", "host_name": "", "started_at": "", "tournament_id": str(tournament_id), "tournament_kind": "main", "stage_name": "予選"},
        follow_redirects=False,
    )
    assert response.status_code == 303

    room_page = client.get(f"/private-rooms/{room_id}").text
    assert f'href="/tournaments/{tournament_id}"' in room_page
    assert "大会 冬の架空カップ ・ 本番 ・ 予選" in room_page
    assert f'href="/private-rooms/{room_id}"' not in client.get("/private-rooms").text
    tournament_page = client.get(f"/tournaments/{tournament_id}").text
    assert f'href="/private-rooms/{room_id}"' in tournament_page
    assert "予選" in tournament_page

    response = client.post(f"/tournaments/{tournament_id}/delete", follow_redirects=False)
    assert "error=" in response.headers["location"]


def test_players_page_refuses_to_delete_entry_member(client):
    client, db_path = client
    conn = connect(str(db_path))
    tournament_id = tournament_db.create_tournament(conn, "cup", _tournament_input())
    entry_id = tournament_db.create_entry(conn, tournament_id, None, False)
    player_id = _player(conn, "Taro", PeakRank("∞", 20))
    tournament_db.add_entry_member(conn, tournament_id, entry_id, "Taro")
    conn.close()

    response = client.post(f"/players/{player_id}/delete")
    assert response.status_code == 400
    assert "大会のエントリーに入っている" in response.text


def test_admin_links_to_tournaments(client):
    client, _ = client
    assert 'href="/tournaments"' in client.get("/admin").text
