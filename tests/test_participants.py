"""Issue #529: VS画面の名前の読み取り・試合ごとの出場者の記録のテスト。

プレイヤー名・ゲーム内の名前・大会名はすべて架空のもの。
"""

import threading
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

import main as main_module
from nss_tracker import match_activity, participants, private_room, startup_gate
from nss_tracker.database import participants as participant_db
from nss_tracker.database import players as player_db
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.database.db import (
    connect,
    create_private_room_from_setup,
    create_session,
    delete_match,
    fetch_private_room,
    save_match_result,
    split_private_room,
)
from nss_tracker.database.room_members import MemberInput, replace_room_members
from nss_tracker.detection.vs_rank import SlotRank
from nss_tracker.participants import Candidate, Tag, assign, name_distance
from nss_tracker.players import PlayerInput
from nss_tracker.private_room import TournamentSelection
from nss_tracker.state import match_state as match_state_module
from nss_tracker.state.match_state import MatchResult
from nss_tracker.timeutil import JST
from nss_tracker.tournaments import core
from nss_tracker.web.server import create_app

_BASE_TIME = datetime(2026, 12, 5, 21, 0, tzinfo=JST)


@pytest.fixture(autouse=True)
def _private_room_type(monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    monkeypatch.setattr(match_activity, "_in_progress", False)
    monkeypatch.setattr(startup_gate, "_obs_scene_switching_confirmed", False)
    monkeypatch.setattr(startup_gate, "_confirmed_event", threading.Event())


def _player(conn, name, *aliases):
    player_id = player_db.create_player(conn, PlayerInput(name, None, None, None))
    for alias in aliases:
        player_db.add_alias(conn, player_id, alias)
    return player_id


def _result(minutes=0, mine_names=(), opponent_names=(), vs_minutes=None, **fields):
    return MatchResult(
        result="win",
        rank_before=None,
        rank_after=None,
        league_changed=None,
        detected_at=_BASE_TIME + timedelta(minutes=minutes),
        vs_mine_names=list(mine_names),
        vs_opponent_names=list(opponent_names),
        vs_detected_at=_BASE_TIME + timedelta(minutes=vs_minutes) if vs_minutes is not None else None,
        **fields,
    )


def _participants(conn, match_id):
    rows = conn.execute(
        "SELECT p.side, p.slot, p.read_name, pl.name, p.source FROM match_participants p "
        "LEFT JOIN players pl ON pl.id = p.player_id WHERE p.match_id = ? ORDER BY p.side, p.slot",
        (match_id,),
    ).fetchall()
    return {(row[0], row[1]): (row[2], row[3], row[4]) for row in rows}


def _room(conn, session_id, members, tournament=None):
    return create_private_room_from_setup(
        conn, session_id, title=None, host_name=None, members=members, tournament=tournament
    )


def _member(name, game_name=None):
    return MemberInput(name, game_name, False, False)


# --- 割り当て(純粋な処理) ---------------------------------------------------


def test_name_distance_ignores_width_case_and_spaces():
    assert name_distance("ＡＢＣ", "abc") == 0
    assert name_distance("たろう じろう", "たろうじろう") == 0
    assert name_distance("たなかはなこ", "だなかはなこ") == pytest.approx(1 / 6)
    assert name_distance("あ", "い") == 1


def test_assign_uses_each_candidate_once_and_prefers_the_closest_overall():
    pool = [Candidate(1, ("たなかはなこ",)), Candidate(2, ("たなか",)), Candidate(3, ("すずき",))]
    tags = [Tag("mine", 0, "だなかはなこ"), Tag("mine", 1, "たなが"), Tag("opponent", 0, "すずぎ")]

    result = assign(tags, {"mine": pool, "opponent": pool})

    assert [(r.side, r.slot, r.player_id) for r in result] == [("mine", 0, 1), ("mine", 1, 2), ("opponent", 0, 3)]


def test_assign_leaves_unreadable_and_too_far_names_unassigned():
    pool = [Candidate(1, ("たなか",)), Candidate(2, ("すずき",)), Candidate(3, ("あ",))]
    # 「南」は「あ」と距離1.0(1文字の名前の誤読)。読めなかったタグには余った候補を入れない
    tags = [Tag("mine", 0, "たなか"), Tag("mine", 1, None), Tag("mine", 2, "南"), Tag("mine", 3, "")]

    result = assign(tags, {"mine": pool, "opponent": pool})

    assert [r.player_id for r in result] == [1, None, None, None]
    assert result[0].distance == 0


def test_assign_respects_side_candidates():
    mine = [Candidate(1, ("たなか",))]
    opponent = [Candidate(2, ("たなかさん",))]
    # 相手チーム側の「たなか」は、自チーム側の候補(1)には割り当てない
    result = assign([Tag("opponent", 0, "たなか")], {"mine": mine, "opponent": opponent})

    assert result[0].player_id == 2


def test_assign_matches_any_of_the_candidate_names():
    pool = [Candidate(1, ("たなか", "タナカ改")), Candidate(2, ("すずき",))]

    result = assign([Tag("mine", 0, "タナカ改")], {"mine": pool, "opponent": pool})

    assert result[0].player_id == 1


# --- VS画面の読み取り(状態機械) ----------------------------------------------


def _patch_vs_detection(monkeypatch, mine_ranks, calls):
    monkeypatch.setattr(match_state_module, "read_vs_screen_ranks", lambda frame: (mine_ranks, [SlotRank(None, None)] * 4))
    monkeypatch.setattr(match_state_module, "read_team_colors", lambda frame: (None, None))

    def fake_names(frame):
        calls.append(frame)
        return ["あいう", None, None, None], ["かきく", None, None, None]

    monkeypatch.setattr(match_state_module, "read_vs_screen_names", fake_names)


def test_vs_screen_ocr_reads_names_only_when_asked(monkeypatch):
    calls = []
    _patch_vs_detection(monkeypatch, [SlotRank(None, None)] * 4, calls)
    frame = np.zeros((4, 4, 3), dtype=np.uint8)

    without = match_state_module._run_vs_screen_ocr(frame)
    with_names = match_state_module._run_vs_screen_ocr(frame, True)

    assert without.mine_names == [] and without.opponent_names == []
    assert with_names.mine_names[0] == "あいう" and with_names.opponent_names[0] == "かきく"
    assert len(calls) == 1


def test_vs_screen_ocr_skips_names_when_my_rank_badge_is_read(monkeypatch):
    # 専用部屋の設定のまま野良へ移った(ランクを賭けた)試合では名前を読まない
    calls = []
    _patch_vs_detection(monkeypatch, [SlotRank("∞", 30)] + [SlotRank(None, None)] * 3, calls)

    result = match_state_module._run_vs_screen_ocr(np.zeros((4, 4, 3), dtype=np.uint8), True)

    assert result.mine_names == [] and calls == []


# --- 保存・割り当て(DB) ------------------------------------------------------


def test_participants_are_assigned_to_room_members():
    conn = connect(":memory:")
    session_id = create_session(conn)
    _player(conn, "たろう")
    _player(conn, "はなこ")
    _player(conn, "じろう")
    _room(conn, session_id, [_member("たろう", "タロー"), _member("はなこ", "ハナコ"), _member("じろう")])
    match_id = save_match_result(conn, _result(), session_id=session_id)

    participant_db.save_match_participants(
        conn, match_id, ["タロ一", "ハナコ", None, None], ["じろう", "知らない名前", None, None]
    )

    rows = _participants(conn, match_id)
    assert rows[("mine", 0)] == ("タロ一", "たろう", "ocr")
    assert rows[("mine", 1)] == ("ハナコ", "はなこ", "ocr")
    # ゲーム内の名前が未入力のメンバーはプレイヤーの名前で照らし合わせる
    assert rows[("opponent", 0)] == ("じろう", "じろう", "ocr")
    assert rows[("opponent", 1)] == ("知らない名前", None, None)
    assert rows[("mine", 2)] == (None, None, None)
    assert len(rows) == 8


def test_participants_fall_back_to_all_players_without_members():
    conn = connect(":memory:")
    session_id = create_session(conn)
    _player(conn, "たろう", "タロー")
    _room(conn, session_id, [])
    match_id = save_match_result(conn, _result(), session_id=session_id)

    participant_db.save_match_participants(conn, match_id, ["タロー"], [])

    assert _participants(conn, match_id)[("mine", 0)] == ("タロー", "たろう", "ocr")


def test_adding_game_names_later_reassigns_only_undecided_participants():
    conn = connect(":memory:")
    session_id = create_session(conn)
    taro = _player(conn, "たろう")
    _player(conn, "はなこ")
    room_id = _room(conn, session_id, [_member("たろう"), _member("はなこ")])
    match_id = save_match_result(conn, _result(), session_id=session_id)
    participant_db.save_match_participants(conn, match_id, ["たろう", "ももも"], [])
    assert _participants(conn, match_id)[("mine", 1)] == ("ももも", None, None)
    # 手で決めた出場者は割り当て直しで変えない(#530の手入力を想定)
    conn.execute("UPDATE match_participants SET player_id = ?, source = 'manual' WHERE slot = 0", (taro,))
    conn.commit()

    replace_room_members(conn, room_id, [_member("たろう", "ももも"), _member("はなこ", "もももも")])
    participant_db.reassign_room(conn, room_id)

    rows = _participants(conn, match_id)
    assert rows[("mine", 0)] == ("たろう", "たろう", "manual")
    # 「ももも」はたろうのゲーム内の名前になったが、たろうは既に決まっているので、はなこへ
    assert rows[("mine", 1)] == ("ももも", "はなこ", "ocr")


def test_vs_detected_at_is_saved_and_used_as_room_start():
    conn = connect(":memory:")
    session_id = create_session(conn)
    room_id = _room(conn, session_id, [])
    save_match_result(conn, _result(minutes=8, vs_minutes=1), session_id=session_id)
    save_match_result(conn, _result(minutes=16), session_id=session_id)

    row = fetch_private_room(conn, room_id)

    assert row["first_detected_at"] == (_BASE_TIME + timedelta(minutes=1)).isoformat()


def test_record_match_result_saves_participants_only_for_private_matches(monkeypatch):
    conn = connect(":memory:")
    session_id = create_session(conn)
    _player(conn, "たろう")
    _room(conn, session_id, [_member("たろう")])
    private_id = main_module._record_match_result(conn, session_id, _result(mine_names=["たろう"]))
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    random_id = main_module._record_match_result(conn, session_id, _result(minutes=10, mine_names=["たろう"]))

    assert _participants(conn, private_id)[("mine", 0)] == ("たろう", "たろう", "ocr")
    assert _participants(conn, random_id) == {}


def test_delete_match_and_player_clean_up_participants():
    conn = connect(":memory:")
    session_id = create_session(conn)
    player_id = _player(conn, "たろう")
    _room(conn, session_id, [])
    first = save_match_result(conn, _result(), session_id=session_id)
    second = save_match_result(conn, _result(minutes=10), session_id=session_id)
    participant_db.save_match_participants(conn, first, ["たろう"], [])
    participant_db.save_match_participants(conn, second, ["たろう"], [])

    delete_match(conn, first)
    player_db.delete_player(conn, player_id)

    assert _participants(conn, first) == {}
    assert _participants(conn, second)[("mine", 0)] == ("たろう", None, None)


# --- 大会の部屋 -------------------------------------------------------------


def _tournament(conn):
    tournament_id = tournament_db.create_tournament(
        conn, "cup", core.parse_tournament_input(name="架空カップ", entry_format="team4", host_name="", memo="", days=())
    )
    entries = {}
    for name, is_mine, players in [
        ("ひよこ組", True, ["たろう", "はなこ"]),
        ("こねこ組", False, ["たろう2", "さぶろう"]),
        ("こいぬ組", False, ["ミケ", "ポチ"]),
    ]:
        entry_id = tournament_db.create_entry(conn, tournament_id, name, is_mine)
        for player in players:
            _player(conn, player)
            tournament_db.add_entry_member(conn, tournament_id, entry_id, player)
        entries[name] = entry_id
    return tournament_id, entries


def test_tournament_room_uses_my_entry_for_my_side_by_default():
    conn = connect(":memory:")
    session_id = create_session(conn)
    tournament_id, entries = _tournament(conn)
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "practice"))
    _room(conn, session_id, [], tournament=private_room.get_tournament_selection())
    match_id = save_match_result(conn, _result(), session_id=session_id)

    # 自チーム側の「たろう2」は相手のエントリーの人に近いが、自チーム側の候補は自分のチームだけ
    participant_db.save_match_participants(conn, match_id, ["たろう2", "はなこ"], ["さぶろう", "ミケ"])

    rows = _participants(conn, match_id)
    assert rows[("mine", 0)][1] == "たろう"
    assert rows[("mine", 1)][1] == "はなこ"
    assert rows[("opponent", 0)][1] == "さぶろう"
    assert rows[("opponent", 1)][1] == "ミケ"
    sides = conn.execute(
        "SELECT side, entry_id FROM match_side_entries WHERE match_id = ? ORDER BY side, entry_id", (match_id,)
    ).fetchall()
    assert [tuple(row) for row in sides] == [
        ("mine", entries["ひよこ組"]),
        ("opponent", entries["こねこ組"]),
        ("opponent", entries["こいぬ組"]),
    ]


def test_tournament_room_opponent_entry_narrows_candidates_and_is_copied_on_split():
    conn = connect(":memory:")
    session_id = create_session(conn)
    tournament_id, entries = _tournament(conn)
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "practice"))
    room_id = _room(conn, session_id, [], tournament=private_room.get_tournament_selection())
    participant_db.replace_room_side_entries(conn, room_id, [entries["ひよこ組"]], [entries["こいぬ組"]])
    first = save_match_result(conn, _result(), session_id=session_id)
    second = save_match_result(conn, _result(minutes=10), session_id=session_id)

    # 相手を「こいぬ組」に絞ったので、「さぶろう」(こねこ組)は相手チーム側の候補に入らない
    participant_db.save_match_participants(conn, first, [], ["さぶろう", "ミケ"])

    rows = _participants(conn, first)
    assert rows[("opponent", 0)][1] is None
    assert rows[("opponent", 1)][1] == "ミケ"
    new_room_id = split_private_room(conn, room_id, second)
    assert participant_db.fetch_room_side_entries(conn, new_room_id) == {
        "mine": [entries["ひよこ組"]],
        "opponent": [entries["こいぬ組"]],
    }


def test_same_entry_cannot_be_on_both_sides():
    conn = connect(":memory:")
    session_id = create_session(conn)
    tournament_id, entries = _tournament(conn)
    room_id = _room(conn, session_id, [], tournament=TournamentSelection(tournament_id, "practice"))

    with pytest.raises(ValueError):
        participant_db.replace_room_side_entries(conn, room_id, [entries["こねこ組"]], [entries["こねこ組"]])


# --- 画面 -------------------------------------------------------------------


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
    db_path = tmp_path / "tracker.db"
    conn = connect(str(db_path))
    create_session(conn)
    conn.close()
    return TestClient(create_app(db_path)), db_path


def _setup_form(**fields):
    data = {"title": "", "host_name": "", "player_name": [""], "game_name": [""], "same_as_name": ["0"], "register_alias": ["0"]}
    data.update(fields)
    return data


def test_setup_page_saves_tournament_sides(client):
    test_client, db_path = client
    conn = connect(str(db_path))
    tournament_id, entries = _tournament(conn)
    conn.close()
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "main"))

    page = test_client.get("/private-rooms/new")
    assert "対戦の組み合わせ" in page.text and "こいぬ組" in page.text
    response = test_client.post(
        "/private-rooms/new",
        data=_setup_form(mine_entry=[str(entries["ひよこ組"])], opponent_entry=[str(entries["こいぬ組"])]),
    )

    room_id = int(response.url.path.rsplit("/", 1)[1])
    conn = connect(str(db_path))
    assert participant_db.fetch_room_side_entries(conn, room_id) == {
        "mine": [entries["ひよこ組"]],
        "opponent": [entries["こいぬ組"]],
    }
    conn.close()


def test_setup_page_rejects_same_entry_on_both_sides(client):
    test_client, db_path = client
    conn = connect(str(db_path))
    tournament_id, entries = _tournament(conn)
    conn.close()
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "main"))

    response = test_client.post(
        "/private-rooms/new",
        data=_setup_form(mine_entry=[str(entries["こねこ組"])], opponent_entry=[str(entries["こねこ組"])]),
    )

    assert response.status_code == 200
    assert "両方には選べません" in response.text
    conn = connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM private_rooms").fetchone()[0] == 0
    conn.close()


def test_room_page_shows_participants_and_saves_sides(client):
    test_client, db_path = client
    conn = connect(str(db_path))
    tournament_id, entries = _tournament(conn)
    session_id = conn.execute("SELECT MAX(id) FROM sessions").fetchone()[0]
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "practice"))
    room_id = _room(conn, session_id, [], tournament=private_room.get_tournament_selection())
    match_id = save_match_result(conn, _result(), session_id=session_id)
    participant_db.save_match_participants(conn, match_id, ["たろう", "ぴよぴよ"], ["ミケ"])
    conn.close()

    page = test_client.get(f"/private-rooms/{room_id}")
    assert "ぴよぴよ?" in page.text and "ミケ" in page.text and "こいぬ組" in page.text

    response = test_client.post(
        f"/private-rooms/{room_id}/sides",
        data={"mine_entry": [str(entries["ひよこ組"])], "opponent_entry": [str(entries["こいぬ組"])]},
    )
    assert response.url.params["status"] == "sides_saved"
    response = test_client.post(
        f"/private-rooms/{room_id}/sides",
        data={"mine_entry": [str(entries["ひよこ組"])], "opponent_entry": [str(entries["ひよこ組"])]},
    )
    assert "sides_error" in response.url.params


def test_side_entry_rows_carry_members_aliases_and_summary():
    # Issue #542: プレイヤー名(エイリアスも)で探すため、エントリーごとにメンバーとエイリアスを持たせる
    from nss_tracker.web.room_setup_pages import side_entry_rows

    conn = connect(":memory:")
    tournament_id, entries = _tournament(conn)
    taro_id = conn.execute("SELECT id FROM players WHERE name = 'たろう'").fetchone()[0]
    player_db.add_alias(conn, taro_id, "タロ")
    unnamed = tournament_db.create_entry(conn, tournament_id, None, False)
    _player(conn, "ジロ")
    tournament_db.add_entry_member(conn, tournament_id, unnamed, "ジロ")

    rows = {row["id"]: row for row in side_entry_rows(conn, tournament_id)}

    mine = rows[entries["ひよこ組"]]
    assert mine["members"] == [{"name": "たろう", "aliases": ["タロ"]}, {"name": "はなこ", "aliases": []}]
    assert mine["member_text"] == "たろう・はなこ"
    assert mine["summary"] == "ひよこ組（たろう・はなこ）"
    assert (mine["mine"], mine["opponent"], mine["is_mine"]) == (True, False, True)
    # 名前が無いエントリーはメンバーの名前が表示名になるため、重ねて出さない
    assert rows[unnamed]["label"] == "ジロ"
    assert rows[unnamed]["member_text"] == ""
    assert rows[unnamed]["summary"] == "ジロ"


def test_room_page_renders_chosen_sides_as_chips(client):
    # Issue #542: 選んでいるエントリーだけを送信用のhidden inputつきで出し、要約にはメンバーを添える
    test_client, db_path = client
    conn = connect(str(db_path))
    tournament_id, entries = _tournament(conn)
    session_id = conn.execute("SELECT MAX(id) FROM sessions").fetchone()[0]
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "practice"))
    room_id = _room(conn, session_id, [], tournament=private_room.get_tournament_selection())
    participant_db.replace_room_side_entries(conn, room_id, [entries["ひよこ組"]], [entries["こいぬ組"]])
    conn.close()

    page = test_client.get(f"/private-rooms/{room_id}").text

    assert f'name="mine_entry" value="{entries["ひよこ組"]}"' in page
    assert f'name="opponent_entry" value="{entries["こいぬ組"]}"' in page
    assert f'_entry" value="{entries["こねこ組"]}"' not in page
    assert "こいぬ組（ミケ・ポチ）" in page
    assert 'type="checkbox" name="mine_entry"' not in page


def test_setup_page_starts_with_my_entry_on_my_side(client):
    test_client, db_path = client
    conn = connect(str(db_path))
    tournament_id, entries = _tournament(conn)
    conn.close()
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "main"))

    page = test_client.get("/private-rooms/new").text

    assert f'name="mine_entry" value="{entries["ひよこ組"]}"' in page
    assert 'name="opponent_entry"' not in page
    assert "プレイヤー名で探す" in page


def test_shifting_match_ids_moves_participants_too():
    # 記録漏れ試合の手動追加(Issue #489)で後ろの試合IDをずらすとき、出場者も一緒に動く
    from nss_tracker.database import db as db_module

    conn = connect(":memory:")
    session_id = create_session(conn)
    _player(conn, "たろう")
    _room(conn, session_id, [])
    match_id = save_match_result(conn, _result(), session_id=session_id)
    participant_db.save_match_participants(conn, match_id, ["たろう"], [])

    db_module._shift_match_ids(conn, match_id)
    conn.commit()

    assert _participants(conn, match_id) == {}
    assert _participants(conn, match_id + 1)[("mine", 0)] == ("たろう", "たろう", "ocr")
