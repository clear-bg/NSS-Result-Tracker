"""Issue #571/#578: アリーナの配信画面の枠(自分の勝敗・何試合目か・8人の順位)と、専用のOBSシーンのテスト。

プレイヤー名はすべて架空のもの。
"""

import sqlite3

import pytest
from test_arena_rooms import (  # noqa: F401 (client・_private_room_typeはfixture)
    _NAMES,
    _create_room,
    _private_room_type,
    _publish_live,
    _record_round,
    client,
)

from nss_tracker import live_match, private_room
from nss_tracker.arena import core
from nss_tracker.arena.core import ArenaInputError
from nss_tracker.arena.own_record import own_record
from nss_tracker.database import arena_rooms as arena_room_db
from nss_tracker.database.db import connect, create_session
from nss_tracker.private_room import ArenaSelection
from nss_tracker.room_scenes import ARENA_OBS_SCENES, RoomSceneSync
from nss_tracker.web import arena_overlay_pages

_EMPTY = [0] * core.TOTAL_ROUNDS


@pytest.fixture(autouse=True)
def _reset_state():
    live_match.clear()
    private_room.set_room_selection(None)
    yield
    live_match.clear()
    private_room.set_room_selection(None)


def _winners(*values):
    return list(values) + [0] * (core.TOTAL_ROUNDS - len(values))


def _own_result(slot, round_no, winner):
    return "win" if core.team_of(round_no, slot) == winner else "lose"


@pytest.mark.parametrize("slot", range(core.SLOT_COUNT))
def test_results_are_from_the_own_side(slot):
    winners = _winners(core.BLUE, core.ORANGE, core.BLUE)
    record = own_record(winners, _EMPTY, 3, None, slot)
    expected = [_own_result(slot, index + 1, winners[index]) for index in range(3)]
    assert list(record.cells) == expected + ["current"] + ["next"] * 10
    assert (record.current, record.wins, record.losses) == (4, expected.count("win"), expected.count("lose"))


def test_current_round_follows_the_live_match_and_manual_input():
    winners = _winners(core.BLUE, core.BLUE)
    assert own_record(_EMPTY, _EMPTY, 0, None, 0).current == 1
    assert own_record(winners, _EMPTY, 2, 3, 0).current == 3
    # 同じラウンドをやり直している間は、前の結果を数えない
    redo = own_record(winners, _EMPTY, 2, 2, 0)
    assert (redo.current, redo.wins + redo.losses) == (2, 1)
    # 途中で切り上げた試合を手で確定したら、次のVS画面を待たずに次のラウンドへ進む
    assert own_record(winners, _winners(0, core.BLUE), 1, 2, 0).current == 3
    # 試合の記録が無くても、手で入れたラウンドの次になる
    assert own_record(winners, winners, 0, None, 0).current == 3


def test_standings_are_ranked_without_names():
    winners = _winners(core.BLUE, core.ORANGE, core.BLUE)
    wins = core.count_wins(winners)
    for slot in range(core.SLOT_COUNT):
        record = own_record(winners, _EMPTY, 3, None, slot)
        assert [row.wins for row in record.standings] == sorted(wins, reverse=True)
        assert (record.rank, record.wins) == (core.rank_by_wins(wins)[slot], wins[slot])
        # 自分は1人だけで、同じ順位の中では一番上に出す
        own_index = [row.is_own for row in record.standings].index(True)
        assert [row.is_own for row in record.standings].count(True) == 1
        assert own_index == [row.rank for row in record.standings].index(record.rank)


def test_standings_agree_with_own_wins_while_a_round_is_redone():
    winners = _winners(core.BLUE, core.BLUE)
    redo = own_record(winners, _EMPTY, 2, 2, 0)  # スロット0は常に青なので、2勝のうち1つを数えない
    assert (redo.wins, redo.standings[0].wins, redo.standings[0].is_own) == (1, 1, True)


def test_standings_are_empty_before_the_first_result_and_unmarked_without_own_player():
    before = own_record(_EMPTY, _EMPTY, 0, 1, 0)
    assert (before.standings, before.rank) == ((), None)
    nobody = own_record(_winners(core.BLUE), _EMPTY, 1, None, None)
    assert nobody.rank is None and not any(row.is_own for row in nobody.standings)
    assert [row.wins for row in nobody.standings] == [1] * 4 + [0] * 4


def test_unknown_results_are_not_counted_and_the_arena_ends():
    winners = [core.BLUE] * core.TOTAL_ROUNDS
    winners[4] = 0
    record = own_record(winners, _EMPTY, 14, None, 0)
    assert record.current is None and record.cells[4] == "unknown"
    assert record.wins + record.losses == 13
    nobody = own_record(winners, _EMPTY, 14, None, None)
    assert set(nobody.cells) == {"unknown"}


def _overlay_state(test_client, query=""):
    return test_client.get("/api/arena/overlay" + query).json()["state"]


def test_overlay_shows_the_selected_room_without_names(client):  # noqa: F811
    test_client, db_path = client
    conn = connect(db_path)
    session_id = create_session(conn)
    assert _overlay_state(test_client) is None
    room_id = _create_room(conn, session_id)
    state = _overlay_state(test_client)
    assert (state["current"], state["wins"]) == (1, None)  # まだ自分が誰か分からない

    # 1ラウンド目の自チームのスロット0が自分
    own_slot = core.BLUE_SLOTS[1][0]
    _record_round(conn, session_id, 1)
    _publish_live(conn, 2, (0, 0), mine_blue=core.team_of(2, own_slot) == core.BLUE)
    state = _overlay_state(test_client)
    assert state["cells"][:3] == ["win", "current", "next"]
    assert (state["current"], state["wins"], state["losses"]) == (2, 1, 0)
    assert state["rank"] == 1
    assert state["standings"][0] == {"rank": 1, "wins": 1, "own": True}  # 名前は入れない
    assert [row["rank"] for row in state["standings"]] == [1] * 4 + [5] * 4

    # 手で直すと配信画面にも反映される
    test_client.post(f"/arena/rooms/{room_id}/draft", data={"manual_1": str(core.ORANGE)})
    state = _overlay_state(test_client)
    assert (state["cells"][0], state["wins"], state["losses"]) == ("lose", 0, 1)

    text = test_client.get("/api/arena/overlay").text + test_client.get("/overlay/arena").text
    assert not any(name in text for name in _NAMES)

    # 選択を外すと出さない。確認用の表示では最新の部屋を出す
    private_room.set_room_selection(None)
    assert _overlay_state(test_client) is None
    assert _overlay_state(test_client, "?latest=1")["losses"] == 1
    conn.close()


def test_logo_is_shown_only_when_the_local_file_exists(client, monkeypatch, tmp_path):  # noqa: F811
    test_client, _ = client
    logo = tmp_path / "arena_logo.png"
    monkeypatch.setattr(arena_overlay_pages, "_LOGO_PATH", logo)
    assert "af-logo" not in test_client.get("/overlay/arena").text
    logo.write_bytes(b"")
    assert "af-logo" in test_client.get("/overlay/arena").text


def test_own_player_can_be_chosen_and_carries_over(client):  # noqa: F811
    test_client, db_path = client
    conn = connect(db_path)
    session_id = create_session(conn)
    room_id = _create_room(conn, session_id)
    assert "自動(まだ分かりません)" in test_client.get(f"/arena?room={room_id}").text
    ids = [row[0] for row in conn.execute("SELECT id FROM players ORDER BY id")]
    assert test_client.post(f"/arena/rooms/{room_id}/own", data={"player_id": str(ids[5])}).status_code == 200
    own = arena_room_db.fetch_own_player(conn, room_id)
    assert (own.slot, own.is_chosen) == (5, True)
    assert test_client.post(f"/arena/rooms/{room_id}/own", data={"player_id": "9999"}).status_code == 409
    # 次の部屋では、並び順が変わっても同じ人になる。試合から分かる人より選んだ人を優先する
    second = _create_room(conn, session_id, names=list(reversed(_NAMES)))
    _record_round(conn, session_id, 1)
    own = arena_room_db.fetch_own_player(conn, second)
    assert (own.slot, own.player_id, own.is_chosen) == (2, ids[5], False)
    assert f"自動({_NAMES[5]})" in test_client.get(f"/arena?room={second}").text
    # 選択を外すと自動に戻る
    test_client.post(f"/arena/rooms/{room_id}/own", data={"player_id": ""})
    assert arena_room_db.fetch_own_player(conn, second).player_id == ids[core.BLUE_SLOTS[1][0]]
    with pytest.raises(ArenaInputError):
        arena_room_db.set_own_player(conn, room_id, -1)
    conn.close()


def test_existing_db_gets_the_own_player_column():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE arena_rooms (private_room_id INTEGER PRIMARY KEY, held_at TEXT)")
    conn.execute("INSERT INTO arena_rooms VALUES (1, '2026-12-30')")
    arena_room_db.ensure_schema(conn)
    arena_room_db.ensure_schema(conn)
    assert conn.execute("SELECT private_room_id, own_player_id FROM arena_rooms").fetchall() == [(1, None)]


def test_arena_scene_is_used_only_while_a_room_is_selected(monkeypatch):
    calls = []

    class _Controller:
        def use_room_scenes(self, scenes, in_match):
            calls.append(scenes)

    conn = connect(":memory:")
    sync, controller = RoomSceneSync(), _Controller()
    private_room.set_room_selection(ArenaSelection())  # まだ部屋を作っていない
    sync.sync(conn, controller, False)
    assert calls == []
    private_room.bind_arena_room(1)
    sync.sync(conn, controller, False)
    private_room.set_room_selection(ArenaSelection(2))  # 続けて別の部屋にしてもシーンはそのまま
    sync.sync(conn, controller, True)
    assert calls == [ARENA_OBS_SCENES]
    assert ARENA_OBS_SCENES.is_single
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    sync.sync(conn, controller, True)
    assert calls == [ARENA_OBS_SCENES, None]
