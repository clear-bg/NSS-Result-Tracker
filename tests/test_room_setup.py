"""Issue #528: 専用部屋の設定画面(部屋のメンバー)のテスト。

プレイヤー名・ゲーム内の名前・大会名はすべて架空のもの。
"""

import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nss_tracker import match_activity, private_room, startup_gate
from nss_tracker.database import players as player_db
from nss_tracker.database import room_members as room_member_db
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.database.db import (
    connect,
    create_private_room_from_setup,
    create_session,
    fetch_adjacent_private_rooms,
    merge_private_rooms,
    save_match_result,
    split_private_room,
)
from nss_tracker.database.room_members import MemberInput, parse_member_rows
from nss_tracker.players import PlayerInput, PlayerInputError
from nss_tracker.private_room import TournamentSelection
from nss_tracker.state.match_state import MatchResult
from nss_tracker.timeutil import JST
from nss_tracker.tournaments import core
from nss_tracker.web.server import create_app

_BASE_TIME = datetime(2026, 12, 4, 22, 0, tzinfo=JST)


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


def _member_names(conn, room_id):
    return [(m.player_name, m.game_name, m.same_as_name) for m in room_member_db.fetch_room_members(conn, room_id)]


def _player(conn, name, *aliases):
    player_id = player_db.create_player(conn, PlayerInput(name, None, None, None))
    for alias in aliases:
        player_db.add_alias(conn, player_id, alias)
    return player_id


# --- 入力の解釈 ---------------------------------------------------------------


def test_parse_member_rows_skips_blank_rows_and_keeps_same_flag():
    rows = parse_member_rows(
        ["たろう", "", "はなこ", "じろう"],
        ["", "", "hana_99", ""],
        ["1", "0", "0", "0"],
        ["0", "0", "1", "0"],
    )

    assert rows == [
        MemberInput("たろう", "たろう", True, False),
        MemberInput("はなこ", "hana_99", False, True),
        MemberInput("じろう", None, False, False),
    ]


def test_parse_member_rows_rejects_game_name_without_player():
    with pytest.raises(PlayerInputError, match="2行目"):
        parse_member_rows(["たろう", ""], ["", "ケン"], ["0", "0"], ["0", "0"])


# --- 部屋の作成 ---------------------------------------------------------------


def test_create_room_adds_unknown_players_and_registers_only_chosen_aliases():
    conn = connect(":memory:")
    _player(conn, "じろう")
    session_id = create_session(conn)

    room_id = create_private_room_from_setup(
        conn,
        session_id,
        title="金曜の部屋",
        host_name=None,
        members=[
            MemberInput("じろう", "ジロー", False, False),
            MemberInput("こうへい", "kohei", False, True),
            MemberInput("みどり", "みどり", True, False),
            MemberInput("さくら", None, False, False),
        ],
    )

    players = {p.name: p for p in player_db.fetch_players(conn)}
    # プレイヤーDBに無い名前は最高ランク無しで追加する
    assert set(players) == {"じろう", "こうへい", "みどり", "さくら"}
    assert players["みどり"].both_hands is None and players["みどり"].leg_band is None
    # エイリアスは選んだものだけ登録する
    assert [a.alias for a in players["こうへい"].aliases] == ["kohei"]
    assert players["じろう"].aliases == ()
    assert _member_names(conn, room_id) == [
        ("じろう", "ジロー", False),
        ("こうへい", "kohei", False),
        ("みどり", "みどり", True),
        ("さくら", None, False),
    ]
    row = conn.execute("SELECT title, setup_at FROM private_rooms WHERE id = ?", (room_id,)).fetchone()
    assert row["title"] == "金曜の部屋" and row["setup_at"] is not None


def test_next_private_matches_go_into_the_created_room():
    conn = connect(":memory:")
    session_id = create_session(conn)
    earlier = _room_of(conn, _save(conn, session_id, 0))

    room_id = create_private_room_from_setup(conn, session_id, title=None, host_name=None, members=[])

    assert room_id != earlier
    assert _room_of(conn, _save(conn, session_id, 10)) == room_id
    assert _room_of(conn, _save(conn, session_id, 20)) == room_id


def test_new_room_request_releases_the_created_room():
    conn = connect(":memory:")
    session_id = create_session(conn)
    room_id = create_private_room_from_setup(conn, session_id, title=None, host_name=None, members=[])

    private_room.notify_ranked_match(_BASE_TIME)
    private_room.set_tournament_selection(None)

    assert private_room.get_active_room() is None
    assert _room_of(conn, _save(conn, session_id, 10)) != room_id


def test_alias_match_counts_as_the_same_player():
    conn = connect(":memory:")
    _player(conn, "ゆうき", "ゆう")
    session_id = create_session(conn)

    with pytest.raises(PlayerInputError, match="同じプレイヤー"):
        create_private_room_from_setup(
            conn,
            session_id,
            title=None,
            host_name=None,
            members=[MemberInput("ゆうき", None, False, False), MemberInput("ゆう", None, False, False)],
        )
    # 誤りがあれば部屋もプレイヤーも作らない
    assert conn.execute("SELECT COUNT(*) FROM private_rooms").fetchone()[0] == 0
    assert len(player_db.fetch_players(conn)) == 1


def test_duplicate_game_names_are_rejected():
    conn = connect(":memory:")
    session_id = create_session(conn)

    with pytest.raises(PlayerInputError, match="重なっています"):
        create_private_room_from_setup(
            conn,
            session_id,
            title=None,
            host_name=None,
            members=[MemberInput("たろう", "TARO", False, False), MemberInput("じろう", "taro", False, False)],
        )


def test_game_name_of_another_player_is_kept_but_not_registered():
    conn = connect(":memory:")
    _player(conn, "けんじ", "ケン")
    _player(conn, "けんた")
    session_id = create_session(conn)

    room_id = create_private_room_from_setup(
        conn, session_id, title=None, host_name=None, members=[MemberInput("けんた", "ケン", False, True)]
    )

    assert _member_names(conn, room_id) == [("けんた", "ケン", False)]
    players = {p.name: p for p in player_db.fetch_players(conn)}
    assert players["けんた"].aliases == ()


def test_tournament_new_room_is_bound_to_the_selection():
    conn = connect(":memory:")
    tournament_id = tournament_db.create_tournament(
        conn, "cup", core.parse_tournament_input(name="架空カップ", entry_format="team4", host_name="", memo="", days=())
    )
    session_id = create_session(conn)
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "practice"))

    room_id = create_private_room_from_setup(
        conn,
        session_id,
        title=None,
        host_name=None,
        members=[],
        tournament=private_room.get_tournament_selection(),
    )

    assert private_room.get_tournament_selection() == TournamentSelection(tournament_id, "practice", room_id)
    assert _room_of(conn, _save(conn, session_id, 5)) == room_id


# --- 部屋を分ける・つなげる・プレイヤーの削除 ---------------------------------


def test_split_copies_members_and_merge_adds_missing_members():
    conn = connect(":memory:")
    session_id = create_session(conn)
    room_id = create_private_room_from_setup(
        conn,
        session_id,
        title=None,
        host_name=None,
        members=[MemberInput("たろう", "たろう", True, False), MemberInput("はなこ", "hana", False, False)],
    )
    _save(conn, session_id, 0)
    second = _save(conn, session_id, 10)

    new_room = split_private_room(conn, room_id, second)
    assert _member_names(conn, new_room) == _member_names(conn, room_id)

    room_member_db.replace_room_members(
        conn,
        new_room,
        [MemberInput("はなこ", "hana", False, False), MemberInput("じろう", "hana2", False, False)],
    )
    assert fetch_adjacent_private_rooms(conn, room_id)[1]["id"] == new_room
    merge_private_rooms(conn, room_id, new_room)

    assert _member_names(conn, room_id) == [
        ("たろう", "たろう", True),
        ("はなこ", "hana", False),
        ("じろう", "hana2", False),
    ]


def test_player_in_room_members_cannot_be_deleted():
    conn = connect(":memory:")
    session_id = create_session(conn)
    create_private_room_from_setup(
        conn, session_id, title="架空の部屋", host_name=None, members=[MemberInput("たろう", None, False, False)]
    )
    player_id = player_db.fetch_players(conn)[0].id

    with pytest.raises(PlayerInputError, match="架空の部屋"):
        player_db.delete_player(conn, player_id)


def test_old_players_table_is_rebuilt_without_rank_requirement(tmp_path):
    """Issue #528: 最高ランクを必須にしていた既存DBを作り直しても、idとエイリアスは残る。"""
    db_path = tmp_path / "old.db"
    old = sqlite3.connect(db_path)
    old.executescript(
        """
        CREATE TABLE players (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
            both_rank_tier TEXT, both_rank_value INTEGER, leg_rank_tier TEXT, leg_rank_value INTEGER,
            memo TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            CHECK ((both_rank_tier IS NULL) = (both_rank_value IS NULL)),
            CHECK ((leg_rank_tier IS NULL) = (leg_rank_value IS NULL)),
            CHECK (both_rank_tier IS NOT NULL OR leg_rank_tier IS NOT NULL)
        );
        CREATE TABLE player_aliases (
            id INTEGER PRIMARY KEY AUTOINCREMENT, player_id INTEGER NOT NULL REFERENCES players(id),
            alias TEXT NOT NULL, alias_key TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL CHECK (source IN ('manual', 'ocr')),
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        INSERT INTO players VALUES (7, 'たろう', 'たろう', '∞', 40, NULL, NULL, NULL, '2026-12-01T00:00:00+09:00', '2026-12-01T00:00:00+09:00');
        INSERT INTO player_aliases VALUES (1, 7, 'taro', 'taro', 'manual', '2026-12-01T00:00:00+09:00', '2026-12-01T00:00:00+09:00');
        """
    )
    old.commit()
    old.close()

    conn = connect(str(db_path))
    new_id = player_db.create_player(conn, PlayerInput("はなこ", None, None, None))

    assert player_db.fetch_player(conn, 7).aliases[0].alias == "taro"
    assert player_db.fetch_player(conn, new_id).both_hands is None
    aliases_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'player_aliases'").fetchone()[0]
    assert "REFERENCES players(id)" in aliases_sql


# --- 画面 ---------------------------------------------------------------------


def _admin_form(**overrides):
    data = {
        "room_type": "private",
        "room_type_rendered": "",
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


def _member_form(rows, **fields):
    data = {"title": "", "host_name": "", "player_name": [], "game_name": [], "same_as_name": [], "register_alias": []}
    data.update(fields)
    for player, game, same, register in rows:
        data["player_name"].append(player)
        data["game_name"].append(game)
        data["same_as_name"].append("1" if same else "0")
        data["register_alias"].append("1" if register else "0")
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
    db_path = tmp_path / "tracker.db"
    conn = connect(str(db_path))
    create_session(conn)
    conn.close()
    return TestClient(create_app(db_path)), db_path


def test_setup_page_starts_with_eight_rows(client):
    test_client, _ = client

    text = test_client.get("/private-rooms/new").text

    assert text.count('name="player_name"') == 8 + 1  # 8行+「＋ メンバーを追加」用のひな形
    assert "部屋を作成" in text
    assert "作成するとOBSへの接続を始めます" in text


def test_startup_with_private_room_goes_to_setup_and_confirms_on_create(client):
    test_client, db_path = client

    response = test_client.post("/admin", data=_admin_form())

    assert response.url.path == "/private-rooms/new"
    assert startup_gate.is_confirmed() is False

    response = test_client.post(
        "/private-rooms/new", data=_member_form([("たろう", "", True, False)], title="金曜の部屋")
    )

    assert startup_gate.is_confirmed() is True
    assert response.url.params["status"] == "created_and_confirmed"
    assert "まだ試合はありません" in response.text
    assert "たろう" in response.text


def test_switching_to_private_after_startup_goes_to_setup(client, monkeypatch):
    test_client, _ = client
    startup_gate.mark_obs_scene_switching_confirmed()
    startup_gate.confirm_start()

    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    response = test_client.post("/admin", data=_admin_form(room_type_rendered="random"))
    assert response.url.path == "/private-rooms/new"

    # 専用部屋のまま設定を送り直しただけなら移らない
    response = test_client.post("/admin", data=_admin_form(room_type_rendered="private"))
    assert response.url.path == "/admin"


def test_tournament_continue_does_not_go_to_setup(client):
    test_client, db_path = client
    startup_gate.mark_obs_scene_switching_confirmed()
    startup_gate.confirm_start()
    conn = connect(str(db_path))
    tournament_id = tournament_db.create_tournament(
        conn, "cup", core.parse_tournament_input(name="架空カップ", entry_format="team4", host_name="", memo="", days=())
    )
    room_id = create_private_room_from_setup(
        conn, None, title=None, host_name=None, members=[], tournament=TournamentSelection(tournament_id, "main")
    )
    conn.close()

    response = test_client.post(
        "/admin",
        data=_admin_form(
            room_type_rendered="private", room_mode="main", tournament_id=str(tournament_id), tournament_room=str(room_id)
        ),
    )
    assert response.url.path == "/admin"

    response = test_client.post(
        "/admin",
        data=_admin_form(
            room_type_rendered="private",
            room_mode="practice",
            tournament_id=str(tournament_id),
            tournament_room="new",
            tournament_selection_rendered=f"main:{tournament_id}:{room_id}",
        ),
    )
    assert response.url.path == "/private-rooms/new"
    assert "架空カップの練習(新しい部屋)" in response.text


def test_setup_error_keeps_input(client):
    test_client, db_path = client

    response = test_client.post(
        "/private-rooms/new",
        data=_member_form([("たろう", "TARO", False, False), ("じろう", "taro", False, False)], title="金曜の部屋"),
    )

    assert response.status_code == 200
    assert "重なっています" in response.text
    assert 'value="金曜の部屋"' in response.text and 'value="じろう"' in response.text
    conn = connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM private_rooms").fetchone()[0] == 0
    conn.close()


def test_setup_is_rejected_while_match_in_progress(client, monkeypatch):
    test_client, db_path = client
    monkeypatch.setattr(match_activity, "_in_progress", True)

    response = test_client.post("/private-rooms/new", data=_member_form([("たろう", "", True, False)]))

    assert "試合の処理中は部屋を作れません" in response.text
    conn = connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM private_rooms").fetchone()[0] == 0
    conn.close()


def test_room_page_saves_members_added_later(client):
    test_client, db_path = client
    response = test_client.post("/private-rooms/new", data=_member_form([("たろう", "", False, False)]))
    room_id = int(response.url.path.rsplit("/", 1)[1])

    response = test_client.post(
        f"/private-rooms/{room_id}/members",
        data=_member_form([("たろう", "タロー", False, True), ("はなこ", "", True, False)]),
    )

    assert response.url.params["status"] == "members_saved"
    conn = connect(str(db_path))
    assert _member_names(conn, room_id) == [("たろう", "タロー", False), ("はなこ", "はなこ", True)]
    assert [a.alias for a in player_db.fetch_players(conn)[0].aliases] == ["タロー"]
    conn.close()
