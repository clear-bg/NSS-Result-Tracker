"""Issue #530: 得点・アシストのプレイヤーへの結び付けと、部屋のページで手で直すテスト。

プレイヤー名・読んだ名前はすべて架空のもの。
"""

import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main as main_module
from nss_tracker import match_activity, startup_gate
from nss_tracker.database import participants as participant_db
from nss_tracker.database import players as player_db
from nss_tracker.database.db import (
    connect,
    create_private_room_from_setup,
    create_session,
    save_goal,
    save_match_result,
)
from nss_tracker.database.room_members import MemberInput, replace_room_members
from nss_tracker.participants import Candidate, link_goal
from nss_tracker.players import PlayerInput
from nss_tracker.state.match_state import GoalEvent, MatchResult
from nss_tracker.timeutil import JST
from nss_tracker.web.server import _build_room_player_records, create_app

_BASE_TIME = datetime(2026, 12, 5, 21, 0, tzinfo=JST)


@pytest.fixture(autouse=True)
def _private_room_type(monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    monkeypatch.setattr(match_activity, "_in_progress", False)
    monkeypatch.setattr(startup_gate, "_obs_scene_switching_confirmed", False)
    monkeypatch.setattr(startup_gate, "_confirmed_event", threading.Event())
    # 許可リストに誰もいない状態(専用部屋では許可リストに関係なく保存されることを確かめる)
    monkeypatch.setenv("GOAL_RECORD_MODE", "allowlist")
    monkeypatch.setenv("ALLOWED_PLAYERS", "")


def _player(conn, name, *aliases):
    player_id = player_db.create_player(conn, PlayerInput(name, None, None, None))
    for alias in aliases:
        player_db.add_alias(conn, player_id, alias)
    return player_id


def _member(name, game_name=None):
    return MemberInput(name, game_name, False, False)


def _room(conn, session_id, members):
    return create_private_room_from_setup(conn, session_id, title=None, host_name=None, members=members, tournament=None)


def _goal(minutes, scorer, assist=None, own_goal=False):
    return GoalEvent(scorer, assist, _BASE_TIME + timedelta(minutes=minutes), is_own_goal=own_goal)


def _result(minutes=0, mine_names=(), opponent_names=(), goals=()):
    return MatchResult(
        result="win",
        rank_before=None,
        rank_after=None,
        league_changed=None,
        detected_at=_BASE_TIME + timedelta(minutes=minutes),
        goals=list(goals),
        vs_mine_names=list(mine_names),
        vs_opponent_names=list(opponent_names),
    )


def _goal_links(conn, match_id):
    return [
        (row[0], row[1], row[2], row[3])
        for row in conn.execute(
            "SELECT g.scorer_name, sp.name, g.assist_name, ap.name FROM goals g "
            "LEFT JOIN players sp ON sp.id = g.scorer_player_id LEFT JOIN players ap ON ap.id = g.assist_player_id "
            "WHERE g.match_id = ? ORDER BY g.id",
            (match_id,),
        )
    ]


def _setup_room(conn):
    """自チーム: たろう・はなこ・あ・さくら / 相手: ミケ・ポチ・ゆうき・ももこ の部屋と出場者。"""
    session_id = create_session(conn)
    ids = {name: _player(conn, name) for name in ["たろう", "はなこ", "あ", "さくら", "ミケ", "ポチ", "ゆうき", "ももこ"]}
    room_id = _room(conn, session_id, [_member(name) for name in ids])
    return session_id, room_id, ids


# --- 結び付け(純粋な処理) ---------------------------------------------------


def test_link_goal_picks_the_closest_and_leaves_ties_and_far_names_undecided():
    mine = [Candidate(1, ("たなかはなこ",)), Candidate(2, ("すずき",))]
    opponent = [Candidate(3, ("たなかはなお",)), Candidate(4, ("ミケ",))]
    candidates = {"mine": mine, "opponent": opponent}

    assert link_goal("だなかはなこ", None, candidates) == (1, None)
    # 「たなかはなほ」は1と3のどちらとも1文字違いで並ぶ → 決めない
    assert link_goal("たなかはなほ", None, candidates) == (None, None)
    # 1文字の名前の誤読のような、どの候補とも遠い名前は決めない
    assert link_goal("南", None, candidates) == (None, None)


def test_link_goal_takes_the_assist_from_the_scorers_side():
    mine = [Candidate(1, ("たろう",)), Candidate(2, ("はなこ",))]
    opponent = [Candidate(3, ("はなお",)), Candidate(4, ("ミケ",))]
    candidates = {"mine": mine, "opponent": opponent}

    # 「はなこ」と「はなお」はアシストの名前「はなほ」から同じ距離だが、得点者(たろう)の味方は「はなこ」だけ
    assert link_goal("たろう", "はなほ", candidates) == (1, 2)
    # 得点者が決まらなければ陣営で絞らない(並んだままなので決めない)
    assert link_goal("南", "はなほ", candidates) == (None, None)
    # 得点者自身はアシスト者にしない
    assert link_goal("たろう", "たろう", candidates) == (1, None)


# --- 保存と自動の結び付け ---------------------------------------------------


def test_save_goal_record_all_ignores_the_allowlist():
    conn = connect(":memory:")
    session_id = create_session(conn)
    match_id = save_match_result(conn, _result(), session_id=session_id)

    assert save_goal(conn, match_id, "ミケ", None, _BASE_TIME) is None
    assert save_goal(conn, match_id, "ミケ", None, _BASE_TIME, record_all=True) is not None
    assert save_goal(conn, match_id, None, None, _BASE_TIME, is_own_goal=True, record_all=True) is not None


def test_record_match_result_saves_and_links_goals_in_private_rooms(monkeypatch):
    conn = connect(":memory:")
    session_id, _, _ = _setup_room(conn)
    goals = [_goal(1, "たろ一", "はなこ"), _goal(2, "南"), _goal(3, None, None, own_goal=True), _goal(4, "ミケ", "ボチ")]

    match_id = main_module._record_match_result(
        conn,
        session_id,
        _result(5, ["たろう", "はなこ", "南", "さくら"], ["ミケ", "ポチ", "ゆうき", "ももこ"], goals),
    )

    assert _goal_links(conn, match_id) == [
        ("たろ一", "たろう", "はなこ", "はなこ"),
        ("南", None, None, None),
        ("オウンゴール", None, None, None),
        ("ミケ", "ミケ", "ボチ", "ポチ"),
    ]
    # 野良の試合は従来どおり許可リストに従う(保存されない)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    random_id = main_module._record_match_result(conn, session_id, _result(20, goals=[_goal(21, "ミケ")]))
    assert _goal_links(conn, random_id) == []


def test_goals_fall_back_to_room_members_when_names_were_not_read():
    conn = connect(":memory:")
    session_id, _, _ = _setup_room(conn)

    match_id = main_module._record_match_result(conn, session_id, _result(goals=[_goal(1, "さくろ", "ゆーき")]))

    # 出場者が分からないので陣営で絞れず、部屋のメンバーから探す
    assert _goal_links(conn, match_id) == [("さくろ", "さくら", "ゆーき", "ゆうき")]


def test_saving_members_relinks_only_undecided_goals():
    conn = connect(":memory:")
    session_id, room_id, ids = _setup_room(conn)
    match_id = main_module._record_match_result(conn, session_id, _result(goals=[_goal(1, "南"), _goal(2, "たろう")]))
    # 2点目は手で「未確定」にした(自動で結び付け直さない)
    participant_db.update_match_links(conn, match_id, {}, {_goal_ids(conn, match_id)[1]: (None, None)})

    replace_room_members(conn, room_id, [_member("あ", "南"), *[_member(n) for n in ids if n != "あ"]])
    participant_db.reassign_room(conn, room_id)

    assert [row[1] for row in _goal_links(conn, match_id)] == ["あ", None]


def _goal_ids(conn, match_id):
    return [row[0] for row in conn.execute("SELECT id FROM goals WHERE match_id = ? ORDER BY id", (match_id,))]


# --- 手で直す -------------------------------------------------------------


def test_update_match_links_marks_manual_and_rejects_duplicates():
    conn = connect(":memory:")
    session_id, room_id, ids = _setup_room(conn)
    match_id = main_module._record_match_result(
        conn, session_id, _result(mine_names=["たろう", "はなこ", "南"], goals=[_goal(1, "南")])
    )

    with pytest.raises(participant_db.LinkInputError):
        participant_db.update_match_links(conn, match_id, {("mine", 2): ids["たろう"]}, {})
    with pytest.raises(participant_db.LinkInputError):
        participant_db.update_match_links(
            conn, match_id, {}, {_goal_ids(conn, match_id)[0]: (ids["あ"], ids["あ"])}
        )

    participant_db.update_match_links(
        conn, match_id, {("mine", 2): ids["あ"], ("mine", 0): None}, {_goal_ids(conn, match_id)[0]: (ids["あ"], None)}
    )
    participant_db.reassign_room(conn, room_id)

    rows = {
        (row[0], row[1]): (row[2], row[3])
        for row in conn.execute("SELECT side, slot, player_id, source FROM match_participants WHERE match_id = ?", (match_id,))
    }
    assert rows[("mine", 2)] == (ids["あ"], "manual")
    # 手で「未確定」にした出場者は割り当て直しで戻らない
    assert rows[("mine", 0)] == (None, "manual")
    # 変えていない自動の割り当てはocrのまま
    assert rows[("mine", 1)] == (ids["はなこ"], "ocr")
    assert _goal_links(conn, match_id) == [("南", "あ", None, None)]


def test_resolve_room_name_links_every_place_with_the_same_read_name():
    conn = connect(":memory:")
    session_id, room_id, ids = _setup_room(conn)
    first = main_module._record_match_result(
        conn, session_id, _result(mine_names=["たろう", "南"], goals=[_goal(1, "南", "たろう")])
    )
    second = main_module._record_match_result(
        conn, session_id, _result(10, mine_names=["南", "はなこ"], opponent_names=["ミケ"], goals=[_goal(11, "ミケ", "南")])
    )

    unresolved = participant_db.fetch_room_unresolved_names(conn, room_id)
    assert unresolved == [
        {"key": "南", "name": "南", "mine_matches": 2, "opponent_matches": 0, "goals": 1, "assists": 1}
    ]

    changed = participant_db.resolve_room_name(conn, room_id, "南", ids["あ"])

    assert changed == 4
    assert participant_db.fetch_room_unresolved_names(conn, room_id) == []
    assert _goal_links(conn, first) == [("南", "あ", "たろう", "たろう")]
    # アシストの名前「南」は相手の得点だが、読んだ名前ごとにまとめて結び付ける(手で選んだ扱い)
    assert _goal_links(conn, second)[0][3] == "あ"


def test_goal_ranking_groups_by_player_and_marks_unresolved_names():
    conn = connect(":memory:")
    session_id, room_id, _ = _setup_room(conn)
    main_module._record_match_result(
        conn,
        session_id,
        _result(goals=[_goal(1, "たろう"), _goal(2, "たろ一", "はなこ"), _goal(3, "南"), _goal(4, None, own_goal=True)]),
    )

    ranking = _build_room_player_records(participant_db.fetch_room_goals(conn, room_id))

    assert [(r["name"], r["unresolved"], r["goals"], r["assists"]) for r in ranking] == [
        ("たろう", False, 2, 0),
        ("南", True, 1, 0),
        ("はなこ", False, 0, 1),
    ]


def test_deleting_a_player_unlinks_goals():
    conn = connect(":memory:")
    session_id = create_session(conn)
    player_id = _player(conn, "ぽんた")
    _room(conn, session_id, [])
    match_id = main_module._record_match_result(conn, session_id, _result(goals=[_goal(1, "ぽんた", "ぽんた")]))
    assert _goal_links(conn, match_id) == [("ぽんた", "ぽんた", "ぽんた", None)]

    player_db.delete_player(conn, player_id)

    assert _goal_links(conn, match_id) == [("ぽんた", None, "ぽんた", None)]


# --- 部屋のページ ---------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    env_path = tmp_path / ".env"
    env_path.write_text(
        "ALLOWED_PLAYERS=\nGOAL_RECORD_MODE=allowlist\nRANK_GRAPH_MATCH_LIMIT=all\n"
        "RANK_DELTA_DISTRIBUTION_SCOPE=all\nOBS_SCENE_SWITCHING_ENABLED=false\nNSS_TRACKER_LOG_LEVEL=INFO\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("nss_tracker.config.find_dotenv", lambda: str(env_path))
    for key, value in [
        ("RANK_GRAPH_MATCH_LIMIT", "all"),
        ("RANK_DELTA_DISTRIBUTION_SCOPE", "all"),
        ("OBS_SCENE_SWITCHING_ENABLED", "false"),
        ("NSS_TRACKER_LOG_LEVEL", "INFO"),
    ]:
        monkeypatch.setenv(key, value)
    db_path = tmp_path / "tracker.db"
    conn = connect(str(db_path))
    session_id, room_id, ids = _setup_room(conn)
    match_id = main_module._record_match_result(
        conn,
        session_id,
        _result(mine_names=["たろう", "南"], opponent_names=["ミケ"], goals=[_goal(1, "南", "たろう")]),
    )
    conn.close()
    return TestClient(create_app(db_path)), db_path, room_id, match_id, ids


def test_room_page_resolves_unresolved_names_and_registers_ocr_alias(client):
    test_client, db_path, room_id, match_id, ids = client

    page = test_client.get(f"/private-rooms/{room_id}")
    assert "読み取りで決まらなかった名前(1)" in page.text
    assert "出場者 1試合(自チーム) ・ 得点 1" in page.text

    response = test_client.post(
        f"/private-rooms/{room_id}/unresolved",
        data={"key_0": "南", "player_0": str(ids["あ"]), "alias_0": "1"},
    )

    assert response.url.params["status"] == "unresolved_saved"
    assert "読み取りで決まらなかった名前(" not in response.text
    conn = connect(str(db_path))
    assert _goal_links(conn, match_id) == [("南", "あ", "たろう", "たろう")]
    alias = conn.execute("SELECT alias, source FROM player_aliases WHERE player_id = ?", (ids["あ"],)).fetchone()
    assert tuple(alias) == ("南", "ocr")
    assert participant_db.fetch_room_unresolved_names(conn, room_id) == []
    conn.close()


def test_room_page_fixes_one_match_and_reports_duplicates(client):
    test_client, db_path, room_id, match_id, ids = client
    conn = connect(str(db_path))
    goal_id = _goal_ids(conn, match_id)[0]
    conn.close()

    response = test_client.post(
        f"/private-rooms/{room_id}/matches/{match_id}/links",
        data={"p_mine_0": str(ids["たろう"]), "p_mine_1": str(ids["たろう"]), f"g_{goal_id}_scorer": ""},
    )
    assert response.url.params["fix_error"]
    assert f'id="pl-fix-{match_id}" method="post"' in response.text

    response = test_client.post(
        f"/private-rooms/{room_id}/matches/{match_id}/links",
        data={
            "p_mine_0": str(ids["たろう"]),
            "p_mine_1": str(ids["あ"]),
            "alias_p_mine_1": "1",
            f"g_{goal_id}_scorer": str(ids["あ"]),
            f"g_{goal_id}_assist": str(ids["たろう"]),
        },
    )

    assert response.url.params["status"] == "links_saved"
    conn = connect(str(db_path))
    assert _goal_links(conn, match_id) == [("南", "あ", "たろう", "たろう")]
    assert conn.execute("SELECT alias FROM player_aliases WHERE source = 'ocr'").fetchone()[0] == "南"
    conn.close()
