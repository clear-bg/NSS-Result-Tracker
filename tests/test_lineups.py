"""Issue #536: 大会の部屋の出場メンバーと交代のテスト。

プレイヤー名・大会名・エントリー名はすべて架空のもの。
"""

import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nss_tracker import lineups, match_activity, private_room, startup_gate
from nss_tracker.database import lineups as lineup_db
from nss_tracker.database import participants as participant_db
from nss_tracker.database import players as player_db
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.database.db import (
    connect,
    create_private_room_from_setup,
    create_session,
    merge_private_rooms,
    save_match_result,
    split_private_room,
)
from nss_tracker.lineups import LineupEvent, LineupInputError
from nss_tracker.players import PlayerInput, PlayerInputError
from nss_tracker.private_room import TournamentSelection
from nss_tracker.state.match_state import MatchResult
from nss_tracker.timeutil import JST
from nss_tracker.tournaments import core
from nss_tracker.web.server import create_app

_BASE_TIME = datetime(2026, 12, 5, 21, 0, tzinfo=JST)

MINE = ["たろう", "はなこ", "じろう", "さくら", "けんた"]  # 5人チーム(けんたは控え)
OPPONENT = ["ミケ", "ポチ", "ゆうき", "ももこ", "タマ"]


@pytest.fixture(autouse=True)
def _private_room_type(monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    monkeypatch.setattr(match_activity, "_in_progress", False)
    monkeypatch.setattr(startup_gate, "_obs_scene_switching_confirmed", False)
    monkeypatch.setattr(startup_gate, "_confirmed_event", threading.Event())
    yield
    private_room.set_tournament_selection(None)


def _at(minutes):
    return _BASE_TIME + timedelta(minutes=minutes)


def _setup(conn, *, initial=True):
    """自チーム(5人)・相手(5人)の大会の練習の部屋。initialなら最初の出場メンバー(各4人)も入れる。"""
    session_id = create_session(conn)
    tournament_id = tournament_db.create_tournament(
        conn, "cup", core.parse_tournament_input(name="架空カップ", entry_format="team4", host_name="", memo="", days=())
    )
    ids = {}
    for entry_name, is_mine, names in [("ひよこ組", True, MINE), ("こいぬ組", False, OPPONENT)]:
        entry_id = tournament_db.create_entry(conn, tournament_id, entry_name, is_mine)
        for name in names:
            ids[name] = player_db.create_player(conn, PlayerInput(name, None, None, None))
            tournament_db.add_entry_member(conn, tournament_id, entry_id, name)
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "practice"))
    room_id = create_private_room_from_setup(
        conn, session_id, title=None, host_name=None, members=[], tournament=private_room.get_tournament_selection()
    )
    if initial:
        lineup_db.set_initial_lineup(
            conn, room_id, {"mine": [ids[n] for n in MINE[:4]], "opponent": [ids[n] for n in OPPONENT[:4]]}
        )
    return session_id, room_id, ids


def _match(conn, session_id, minutes, mine_names, opponent_names=()):
    result = MatchResult(
        result="win",
        rank_before=None,
        rank_after=None,
        league_changed=None,
        detected_at=_at(minutes + 6),
        vs_detected_at=_at(minutes),
    )
    match_id = save_match_result(conn, result, session_id=session_id)
    participant_db.save_match_participants(conn, match_id, list(mine_names), list(opponent_names))
    return match_id


def _assigned(conn, match_id, side="mine"):
    return [
        row[0]
        for row in conn.execute(
            "SELECT pl.name FROM match_participants p LEFT JOIN players pl ON pl.id = p.player_id "
            "WHERE p.match_id = ? AND p.side = ? ORDER BY p.slot",
            (match_id, side),
        )
    ]


# --- 当てはめ(純粋な処理) ---------------------------------------------------


def test_replay_applies_substitutions_from_their_time():
    t = datetime(2026, 12, 5, 21, 30)
    events = [
        LineupEvent(1, "mine", None, None, 1),
        LineupEvent(2, "mine", None, None, 2),
        LineupEvent(3, "opponent", None, None, 3),
        LineupEvent(4, "mine", t, 1, 5),
    ]
    assert lineups.lineup_at(events, t - timedelta(seconds=1)) == {"mine": [1, 2], "opponent": [3]}
    # 交代の時刻ちょうどの試合から効く。入る人は抜ける人の位置に入る
    assert lineups.lineup_at(events, t) == {"mine": [5, 2], "opponent": [3]}


def test_replay_rejects_inconsistent_substitutions():
    t = datetime(2026, 12, 5, 21, 30)
    base = [LineupEvent(1, "mine", None, None, 1), LineupEvent(2, "opponent", None, None, 3)]
    with pytest.raises(LineupInputError, match="出ていない"):
        lineups.validate([*base, LineupEvent(3, "mine", t, 9, 5)])
    with pytest.raises(LineupInputError, match="既に出ています"):
        lineups.validate([*base, LineupEvent(3, "mine", t, 1, 3)])
    with pytest.raises(LineupInputError, match="最初の出場メンバー"):
        lineups.validate([LineupEvent(3, "mine", t, 1, 5)])
    assert lineups.diff_as_swaps([1, 2, 3], [1, 4, 5]) == [(2, 4), (3, 5)]


# --- 候補の絞り込み・最初の出場メンバー --------------------------------------


def test_substitution_narrows_vs_name_candidates_from_the_next_match():
    conn = connect(":memory:")
    session_id, room_id, ids = _setup(conn)
    first = _match(conn, session_id, 0, ["たろう", "はなこ", "じろう", "けんた"])
    # 交代の前の試合では、控えの「けんた」は出場メンバーにいないため決まらない
    assert _assigned(conn, first) == ["たろう", "はなこ", "じろう", None]

    lineup_db.replace_substitution(conn, room_id, None, _at(10).isoformat(), [("mine", ids["さくら"], ids["けんた"])])
    second = _match(conn, session_id, 12, ["たろう", "はなこ", "じろう", "けんた"])
    assert _assigned(conn, second) == ["たろう", "はなこ", "じろう", "けんた"]


def test_first_match_sets_the_initial_lineup_when_none_was_chosen():
    conn = connect(":memory:")
    session_id, room_id, ids = _setup(conn, initial=False)
    _match(conn, session_id, 0, MINE[:4], ["ミケ", "ポチ", "ゆうき"])

    # 4人とも決まった自チームだけが最初の出場メンバーになる
    events = lineup_db.fetch_events(conn, room_id)
    assert {(e.side, e.in_player_id) for e in events} == {("mine", ids[n]) for n in MINE[:4]}


def test_editing_a_substitution_rechecks_the_whole_record():
    conn = connect(":memory:")
    session_id, room_id, ids = _setup(conn)
    _match(conn, session_id, 0, MINE[:4])
    first_key = _at(10).isoformat()
    lineup_db.replace_substitution(conn, room_id, None, first_key, [("mine", ids["さくら"], ids["けんた"])])
    lineup_db.replace_substitution(conn, room_id, None, _at(20).isoformat(), [("mine", ids["けんた"], ids["さくら"])])

    # 後の交代(けんた→さくら)が前の交代に頼っているため、前の交代だけは取り消せない
    with pytest.raises(LineupInputError, match="出ていない"):
        lineup_db.delete_substitution(conn, room_id, first_key)
    assert len(lineup_db.fetch_events(conn, room_id)) == 10

    # 前の交代の時刻を直すのはよい
    lineup_db.replace_substitution(conn, room_id, first_key, _at(5).isoformat(), [("mine", ids["さくら"], ids["けんた"])])
    assert lineups.lineup_at(lineup_db.fetch_events(conn, room_id), _at(6))["mine"][3] == ids["けんた"]


def test_split_and_merge_keep_the_lineup():
    conn = connect(":memory:")
    session_id, room_id, ids = _setup(conn)
    _match(conn, session_id, 0, MINE[:4])
    lineup_db.replace_substitution(conn, room_id, None, _at(10).isoformat(), [("mine", ids["さくら"], ids["けんた"])])
    second = _match(conn, session_id, 12, ["たろう", "はなこ", "じろう", "けんた"])
    lineup_db.replace_substitution(conn, room_id, None, _at(20).isoformat(), [("mine", ids["じろう"], ids["さくら"])])
    _match(conn, session_id, 22, ["たろう", "はなこ", "さくら", "けんた"])

    new_room = split_private_room(conn, room_id, second)
    new_events = lineup_db.fetch_events(conn, new_room)
    # 新しい部屋は分けた試合の時点(けんたが入った後)の出場メンバーで始まり、その後の交代を持つ
    initial = [e.in_player_id for e in new_events if e.is_initial and e.side == "mine"]
    assert initial == [ids["たろう"], ids["はなこ"], ids["じろう"], ids["けんた"]]
    assert [(e.out_player_id, e.in_player_id) for e in new_events if not e.is_initial] == [(ids["じろう"], ids["さくら"])]
    # 元の部屋からは、元の部屋の最後の試合より後の交代が無くなる
    assert all(e.is_initial for e in lineup_db.fetch_events(conn, room_id))

    merge_private_rooms(conn, room_id, new_room)
    merged = lineup_db.fetch_events(conn, room_id)
    final = lineups.lineup_at(merged, _at(30))
    assert final["mine"] == [ids["たろう"], ids["はなこ"], ids["さくら"], ids["けんた"]]
    assert lineups.lineup_at(merged, _at(0))["mine"] == [ids[n] for n in MINE[:4]]


def test_players_in_a_lineup_cannot_be_deleted():
    conn = connect(":memory:")
    _, room_id, ids = _setup(conn)
    tournament_id = conn.execute("SELECT tournament_id FROM private_rooms WHERE id = ?", (room_id,)).fetchone()[0]
    entry_id = conn.execute("SELECT entry_id FROM tournament_entry_members WHERE player_id = ?", (ids["たろう"],)).fetchone()[0]
    conn.execute("DELETE FROM tournament_entry_members WHERE tournament_id = ? AND entry_id = ? AND player_id = ?", (tournament_id, entry_id, ids["たろう"]))
    with pytest.raises(PlayerInputError, match="出場メンバー"):
        player_db.delete_player(conn, ids["たろう"])


# --- ページ -----------------------------------------------------------------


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
    session_id, room_id, ids = _setup(conn)
    first = _match(conn, session_id, 0, MINE[:4], OPPONENT[:4])
    second = _match(conn, session_id, 10, ["たろう", "はなこ", "じろう", "けんた"], OPPONENT[:4])
    conn.close()
    return TestClient(create_app(db_path)), db_path, room_id, (first, second), ids


def test_room_page_records_a_live_substitution_and_marks_mismatched_matches(client):
    test_client, db_path, room_id, (first, second), ids = client
    page = test_client.get(f"/private-rooms/{room_id}").text
    assert "出場メンバー" in page and "3試合目(次の試合)から" in page
    # 2試合目は控えの「けんた」を読んだが、出場メンバーにいないため印が付く
    assert page.count("出場メンバーと違う") == 1

    response = test_client.post(
        f"/private-rooms/{room_id}/substitutions",
        data={"sub_side_0": "mine", "sub_out_0": str(ids["さくら"]), "sub_in_0": str(ids["けんた"])},
        follow_redirects=False,
    )
    assert response.headers["location"].startswith(f"/private-rooms/{room_id}?status=substitution_saved")
    page = test_client.get(f"/private-rooms/{room_id}").text
    assert "交代(次の試合から)" in page and "自チーム: さくら → けんた" in page

    # 後から「2試合目から」に直すと、2試合目の「けんた」が決まり、印も消える
    conn = connect(str(db_path))
    key = conn.execute("SELECT effective_at FROM private_room_lineup_events WHERE effective_at IS NOT NULL").fetchone()[0]
    conn.close()
    test_client.post(
        f"/private-rooms/{room_id}/substitutions/edit",
        data={"key": key, "from": str(second), "sub_side_0": "mine", "sub_out_0": str(ids["さくら"]), "sub_in_0": str(ids["けんた"])},
    )
    page = test_client.get(f"/private-rooms/{room_id}").text
    assert "交代(2試合目から)" in page
    assert "出場メンバーと違う" not in page
    conn = connect(str(db_path))
    assert _assigned(conn, second) == ["たろう", "はなこ", "じろう", "けんた"]
    conn.close()


def test_room_page_reports_invalid_substitutions(client):
    test_client, _, room_id, _, ids = client
    response = test_client.post(
        f"/private-rooms/{room_id}/substitutions",
        data={"sub_side_0": "mine", "sub_out_0": str(ids["けんた"]), "sub_in_0": str(ids["さくら"])},
    )
    assert "はその時点で出ていないため" in response.text
    # 相手チームの人を自チームの交代には選べない
    response = test_client.post(
        f"/private-rooms/{room_id}/substitutions",
        data={"sub_side_0": "mine", "sub_out_0": str(ids["さくら"]), "sub_in_0": str(ids["タマ"])},
    )
    assert "自チームで選べる人ではありません" in response.text


def test_setup_page_saves_the_initial_lineup(client, monkeypatch):
    test_client, db_path, _, _, ids = client
    conn = connect(str(db_path))
    tournament_id = conn.execute("SELECT id FROM tournaments").fetchone()[0]
    entries = {row[1]: row[0] for row in conn.execute("SELECT id, name FROM tournament_entries")}
    conn.close()
    private_room.set_tournament_selection(TournamentSelection(tournament_id, "practice"))
    monkeypatch.setattr(startup_gate, "is_confirmed", lambda: True)

    page = test_client.get("/private-rooms/new").text
    assert "最初の出場メンバー" in page

    data = {
        "mine_entry": str(entries["ひよこ組"]),
        "opponent_entry": str(entries["こいぬ組"]),
        "lineup_mine": [str(ids[n]) for n in MINE[1:5]],
        "lineup_opponent": [str(ids["タマ"])],
    }
    # 相手チームのエントリーにいない人は相手の出場メンバーにできない(部屋も作らない)
    bad = test_client.post("/private-rooms/new", data={**data, "lineup_opponent": [str(ids["タマ"]), str(ids["たろう"])]})
    assert "相手の対戦の組み合わせのエントリーに入っていません" in bad.text

    response = test_client.post("/private-rooms/new", data=data, follow_redirects=False)
    new_room = int(response.headers["location"].split("/")[2].split("?")[0])
    conn = connect(str(db_path))
    events = lineup_db.fetch_events(conn, new_room)
    conn.close()
    assert [e.in_player_id for e in events if e.side == "mine"] == [ids[n] for n in MINE[1:5]]
    assert [e.in_player_id for e in events if e.side == "opponent"] == [ids["タマ"]]


def _results_section(page):
    """成績のまとめと勝敗の並びの部分(Issue #544/#547)。"""
    start = page.index('<section class="pr-section pr-results">')
    return page[start : page.index("</section>", start)]


def test_room_page_puts_the_summary_right_above_the_badges_with_match_numbers(client):
    test_client, _, room_id, _, _ = client
    page = test_client.get(f"/private-rooms/{room_id}").text
    section = _results_section(page)
    # 見出しは付けず、まとめの直下に勝敗の丸と試合番号を並べる
    assert "勝敗の並び" not in page
    assert section.index("勝-分-負") < section.index('class="pr-badges"')
    assert section.count('class="pr-badge-no">') == 2
    assert 'class="pr-badge-no">2</span>' in section
    # 交代が無ければ印も一覧も出さない
    assert "pr-sub-marker" not in section and "pr-sub-list" not in section


def test_room_page_marks_where_substitutions_happen_in_the_badges(client):
    test_client, db_path, room_id, (_, second), ids = client
    test_client.post(
        f"/private-rooms/{room_id}/substitutions",
        data={"sub_side_0": "mine", "sub_out_0": str(ids["さくら"]), "sub_in_0": str(ids["けんた"])},
    )
    section = _results_section(test_client.get(f"/private-rooms/{room_id}").text)
    # 次の試合からの交代は、最後の試合の後ろに自チームの色(VS画面のチームカラーが無いので青)の印を付ける
    assert section.index('class="pr-badge-no">2</span>') < section.index("pr-sub-marker pr-team-blue")
    assert "次の試合から" in section and "さくら → けんた" in section

    # 2試合目からに直すと、1試合目と2試合目の間に印が移る
    conn = connect(str(db_path))
    key = conn.execute("SELECT effective_at FROM private_room_lineup_events WHERE effective_at IS NOT NULL").fetchone()[0]
    conn.close()
    test_client.post(
        f"/private-rooms/{room_id}/substitutions/edit",
        data={
            "key": key,
            "from": str(second),
            "sub_side_0": "mine",
            "sub_out_0": str(ids["さくら"]),
            "sub_in_0": str(ids["けんた"]),
            "sub_side_1": "opponent",
            "sub_out_1": str(ids[OPPONENT[0]]),
            "sub_in_1": str(ids[OPPONENT[4]]),
        },
    )
    section = _results_section(test_client.get(f"/private-rooms/{room_id}").text)
    marker = section.index("pr-sub-marker")
    assert section.index('class="pr-badge-no">1</span>') < marker < section.index('class="pr-badge-no">2</span>')
    # 両チームが同時に交代した印はどちらの色にもせず、一覧ではチームごとに色を分ける
    assert "pr-sub-marker pr-team-both" in section
    assert 'pr-sub-side pr-team-blue">自チーム</span> さくら → けんた' in section
    assert f'pr-sub-side pr-team-red">相手</span> {OPPONENT[0]} → {OPPONENT[4]}' in section


def _set_mine_team_color(db_path, match_ids, color):
    conn = connect(str(db_path))
    with conn:
        conn.executemany("UPDATE matches SET mine_team_color = ? WHERE id = ?", [(color, i) for i in match_ids])
    conn.close()


def test_team_colors_follow_the_vs_screen_and_can_be_switched_by_hand(client):
    test_client, db_path, room_id, (first, second), ids = client
    page = test_client.get(f"/private-rooms/{room_id}").text
    # VS画面のチームカラーが無ければ自チームを青にする
    assert "lu-side pr-team-blue" in page and "VS画面のチームカラーが分からないため" in page
    assert page.index("lu-side pr-team-blue") < page.index("lu-side pr-team-red")

    # 相手が部屋を立てた(自チームがピンク系)なら、自チームを赤にする
    _set_mine_team_color(db_path, (first, second), "#f059cb")
    page = test_client.get(f"/private-rooms/{room_id}").text
    assert page.index("lu-side pr-team-red") < page.index("lu-side pr-team-blue")
    assert "VS画面のチームカラーから自動で決めました" in page
    assert 'value="red" class="lu-team-color-button pr-team-red" aria-pressed="true"' in page
    assert "自動に戻す" not in page

    # 手で青を選ぶと自動より優先し、「自動に戻す」で戻る
    response = test_client.post(f"/private-rooms/{room_id}/team-color", data={"mine_color": "blue"}, follow_redirects=False)
    assert response.status_code == 303
    page = test_client.get(f"/private-rooms/{room_id}").text
    assert page.index("lu-side pr-team-blue") < page.index("lu-side pr-team-red")
    assert "手で選んだもの" in page and "自動に戻す" in page
    test_client.post(f"/private-rooms/{room_id}/team-color", data={"mine_color": "auto"})
    page = test_client.get(f"/private-rooms/{room_id}").text
    assert page.index("lu-side pr-team-red") < page.index("lu-side pr-team-blue")

    # 試合の一覧の出場者のチーム名にも同じ色を付ける
    assert 'pr-participants-label pr-team-red"><span class="pr-team-dot"></span>自チーム' in page


def test_team_color_majority_and_validation(client):
    test_client, db_path, room_id, (first, second), _ = client
    # 同数なら後の試合の色。分類できない色(芝生の緑)は数えない
    _set_mine_team_color(db_path, (first,), "#20d0f6")
    _set_mine_team_color(db_path, (second,), "#3a8a2e")
    page = test_client.get(f"/private-rooms/{room_id}").text
    assert page.index("lu-side pr-team-blue") < page.index("lu-side pr-team-red")
    response = test_client.post(f"/private-rooms/{room_id}/team-color", data={"mine_color": "green"}, follow_redirects=False)
    assert "error=" in response.headers["location"]
    assert test_client.post("/private-rooms/9999/team-color", data={"mine_color": "blue"}).status_code == 404


def test_split_room_keeps_the_chosen_team_color(client):
    test_client, db_path, room_id, (_, second), _ = client
    test_client.post(f"/private-rooms/{room_id}/team-color", data={"mine_color": "red"})
    conn = connect(str(db_path))
    new_room_id = split_private_room(conn, room_id, second)
    assert conn.execute("SELECT mine_color FROM private_rooms WHERE id = ?", (new_room_id,)).fetchone()[0] == "red"
    conn.close()
