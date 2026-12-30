"""Issue #522: 残響のHPの、試合中の反映・保存・手での修正・アイテム入力・OBSウィジェットのテスト。

プレイヤー名・エントリー名はすべて架空のもの。
"""

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import main
from nss_tracker import live_match, match_activity, private_room
from nss_tracker.database import goal_sides
from nss_tracker.database import lineups as lineup_db
from nss_tracker.database import participants as participant_db
from nss_tracker.database import players as player_db
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.database.db import connect, create_private_room_from_setup, create_session, delete_match
from nss_tracker.database.goal_sides import GoalChoice
from nss_tracker.players import PeakRank, PlayerInput
from nss_tracker.private_room import TournamentSelection
from nss_tracker.state.match_state import GoalEvent, LiveMatchView, MatchResult
from nss_tracker.timeutil import JST
from nss_tracker.room_scenes import RoomSceneSync
from nss_tracker.tournaments import core
from nss_tracker.tournaments.zankyo_01 import OBS_SCENES, pages, practice, rules, store
from nss_tracker.web.server import create_app

_BASE_TIME = datetime(2027, 1, 10, 21, 0, tzinfo=JST)
MINE = ["たろう", "はなこ", "じろう", "さくら"]
OPPONENT = ["ミケ", "ポチ", "ゆうき", "ももこ"]


def _at(minutes, seconds=0):
    return _BASE_TIME + timedelta(minutes=minutes, seconds=seconds)


class _Machine:
    """main._publish_live_match()に渡す、進行中の試合の内容だけを持つ代わり。"""

    def __init__(self, view):
        self._view = view

    def live_view(self):
        return self._view


class _Room:
    def __init__(self, tmp_path):
        self.db_path = tmp_path / "test.db"
        self.conn = connect(self.db_path)
        self.session_id = create_session(self.conn)
        self.tournament_id = tournament_db.create_tournament(
            self.conn,
            "zankyo_01",
            core.parse_tournament_input(name="残響", entry_format="team4", host_name="", memo="", days=()),
        )
        self.ids = {}
        entries = []
        # 自チームは∞45、相手はミケだけレッグバンド∞25・他は両手∞5
        for name, is_mine, names in [("ひよこ組", True, MINE), ("こいぬ組", False, OPPONENT)]:
            entries.append(tournament_db.create_entry(self.conn, self.tournament_id, name, is_mine))
            for player in names:
                both = PeakRank("∞", 45 if is_mine else 5)
                leg = PeakRank("∞", 25) if player == "ミケ" else None
                self.ids[player] = player_db.create_player(self.conn, PlayerInput(player, both, leg, None))
                tournament_db.add_entry_member(self.conn, self.tournament_id, entries[-1], player)
        self.room_id = create_private_room_from_setup(
            self.conn,
            self.session_id,
            title=None,
            host_name=None,
            members=[],
            tournament=TournamentSelection(self.tournament_id, "practice"),
        )
        participant_db.replace_room_side_entries(
            self.conn, self.room_id, [entries[0]], [entries[1]]
        )
        private_room.set_tournament_selection(TournamentSelection(self.tournament_id, "practice", self.room_id))
        self.client = TestClient(create_app(self.db_path))
        self.base = f"/tournaments/zankyo_01/hp/{self.room_id}"

    def publish(self, match_no, minutes, goals, score=None):
        view = LiveMatchView(match_no, _at(minutes), list(MINE), list(OPPONENT), goals, score)
        main._publish_live_match(self.conn, _Machine(view))

    def save(self, match_no, minutes, goals, score=None):
        result = MatchResult(
            result="win",
            rank_before=None,
            rank_after=None,
            league_changed=None,
            detected_at=_at(minutes + 6),
            goals=goals,
            session_match_no=match_no,
            vs_mine_names=list(MINE),
            vs_opponent_names=list(OPPONENT),
            vs_detected_at=_at(minutes),
            score=score,
        )
        match_id = main._record_match_result(self.conn, self.session_id, result)
        live_match.clear()
        return match_id

    def state(self):
        return self.client.get("/api/tournaments/zankyo_01/hp").json()["state"]

    def frame(self):
        return self.client.get("/api/tournaments/zankyo_01/frame").json()["state"]

    def load(self):
        return store.load_room(self.conn, self.room_id)

    def set_kind(self, kind):
        self.conn.execute("UPDATE private_rooms SET tournament_kind = ? WHERE id = ?", (kind, self.room_id))
        self.conn.commit()
        private_room.set_tournament_selection(TournamentSelection(self.tournament_id, kind, self.room_id))

    def hp(self):
        state = self.state()
        return state["sides"]["mine"]["hp"], state["sides"]["opponent"]["hp"]

    def post(self, action, status=200, **data):
        response = self.client.post(f"{self.base}/{action}", data=data)
        assert response.status_code == status, response.text
        return response.json()


@pytest.fixture
def room(tmp_path, monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    monkeypatch.setattr(match_activity, "_in_progress", False)
    monkeypatch.setattr(practice, "_ended", None)
    monkeypatch.setenv("ALLOWED_PLAYERS", "")
    monkeypatch.setenv("GOAL_RECORD_MODE", "involved")
    yield (value := _Room(tmp_path))
    value.conn.close()


def _goal(seq, scorer, side, minutes=1, own=False, points=1):
    return GoalEvent(scorer, None, _at(minutes, seq), is_own_goal=own, scoring_side=side, points=points, seq=seq)


def test_hp_moves_during_the_match_and_stays_the_same_after_saving(room):
    assert room.hp() == (100, 100)
    # 相手だけレッグバンドが1人いるので、相手の被ダメージは20%減
    goals = [_goal(1, "たろう", "mine"), _goal(2, "ミケ", "opponent"), _goal(3, None, "opponent", own=True)]
    room.publish(1, 0, goals[:1])
    state = room.state()
    assert (state["live"], state["match"], room.hp()) == (True, 1, (100, 92))
    assert state["sides"]["opponent"]["reduced"] and not state["sides"]["mine"]["reduced"]
    assert (state["sides"]["mine"]["name"], state["sides"]["opponent"]["name"]) == ("ひよこ組", "こいぬ組")
    room.publish(1, 0, goals)
    assert room.hp() == (100 - 20 - 10, 92)  # ミケはレッグバンドの∞25で20、自チームのオウンゴール10
    room.save(1, 0, goals, score=(1, 2))
    state = room.state()
    assert (state["live"], state["match"], room.hp()) == (False, 2, (70, 92))


def test_own_goal_side_comes_from_the_score(room):
    room.save(1, 0, [_goal(1, None, "mine", own=True)])
    assert room.hp() == (100, 92)  # 点が自チームに入った=相手のオウンゴール(10×0.8)
    row = room.conn.execute("SELECT scoring_side, scoring_side_source, points FROM goals").fetchone()
    assert tuple(row) == ("mine", "score", 1)


def test_corrections_during_the_match_survive_later_reads_and_saving(room):
    goals = [_goal(1, "たろう", "mine"), _goal(2, "たろう", None), _goal(3, "はなこ", "mine")]
    room.publish(1, 0, goals)
    room.post("goal", ref="l1", choice="own:mine")
    room.post("goal", ref="l2", delete="1")
    room.post("goal/add", key="live", choice=f"player:opponent:{room.ids['ポチ']}")
    expected = (100 - 10 - 30, 92)
    assert room.hp() == expected
    room.publish(1, 0, goals, score=(2, 0))  # 後から届いた読み取り結果で上書きされない
    assert room.hp() == expected
    room.save(1, 0, goals)
    assert room.hp() == expected
    assert room.conn.execute("SELECT COUNT(*) FROM goals").fetchone()[0] == 3


def test_items_entered_before_the_match_follow_it_and_next_is_taken_over(room):
    room.post("settings", slot="current", live_no="", item_mine="attack")
    assert room.state()["sides"]["mine"]["item"] == "attack"
    goals = [_goal(1, "たろう", "mine")]
    room.publish(1, 0, goals)
    assert room.hp() == (100, 84)  # (10+10)×0.8
    room.post("settings", slot="next", live_no="1", item_opponent="heal")
    match_id = room.save(1, 0, goals)
    assert room.hp() == (100, 84)
    state = room.state()
    assert (state["sides"]["mine"]["item"], state["sides"]["opponent"]["item"]) == (None, "heal")
    room.save(2, 10, [_goal(2, "ミケ", "opponent", minutes=11)])
    assert room.hp() == (80, 100)  # 1ゴールで+10→94、無失点で+10→100で頭打ち
    # 後から直す
    room.post("settings", match_id=str(match_id))
    assert room.hp() == (80, 100)
    page = room.client.get(room.base).text
    assert "1試合目" in page and "体力回復" in page


@pytest.mark.parametrize(
    ("live_now", "slot", "live_no", "expected"),
    [
        (None, "current", "", "current"),
        (5, "current", "", "current"),  # 入力している間に試合が始まった
        (5, "current", "5", "current"),
        (5, "next", "5", "next"),
        (None, "next", "5", "current"),  # 入力している間に試合が終わった
        (6, "next", "5", "current"),
        (7, "next", "5", None),
        (None, "current", "5", None),
    ],
)
def test_settings_go_to_the_intended_match(room, live_now, slot, live_no, expected):
    if live_now is not None:
        room.publish(live_now, 0, [])
    room.post("settings", status=200 if expected else 400, slot=slot, live_no=live_no, item_mine="heal")
    saved = room.conn.execute(f"SELECT slot FROM {store.TABLE}").fetchall()
    assert [row[0] for row in saved] == ([expected] if expected else [])


def test_correcting_saved_goals(room):
    match_id = room.save(1, 0, [_goal(1, "よめない名前", "opponent"), _goal(2, "たろう", "mine")])
    goal_id = room.conn.execute("SELECT MIN(id) FROM goals").fetchone()[0]
    assert room.hp() == (100, 92)
    room.post("goal", ref=f"g{goal_id}", choice=f"player:opponent:{room.ids['ポチ']}")
    assert room.hp() == (70, 92)
    room.post("goal", ref=f"g{goal_id}", choice="own:opponent")
    assert room.hp() == (100, 100 - 8 - 8)
    room.post("goal/add", key=f"m{match_id}", choice="own:mine")
    assert room.hp() == (90, 84)
    room.post("goal", ref=f"g{goal_id}", delete="1")
    assert room.hp() == (90, 92)
    assert room.post("goal", status=400, ref="g999", delete="1")["error"]
    assert room.post("goal", status=400, ref=f"g{goal_id + 1}", choice="player:mine:9999")["error"]


def test_unreadable_scorer_is_kept_in_private_rooms(room):
    room.save(1, 0, [_goal(1, None, "mine")])
    assert room.hp() == (100, 100)
    assert "得点者の最高ランクが分かりません" in room.client.get(room.base).text


def test_side_conflict_between_score_and_scorer_is_reported(room):
    room.save(1, 0, [_goal(1, "たろう", "opponent")])
    assert "スコアの動きと得点者のチームが合いません" in room.client.get(room.base).text


def test_new_bout_checkbox_resets_the_displayed_hp(room):
    room.save(1, 0, [_goal(1, "ポチ", "opponent")])
    assert room.hp() == (70, 100)
    room.post("settings", slot="current", live_no="", starts_new_bout="on")
    state = room.state()
    assert (state["bout"], state["match"], room.hp()) == (2, 1, (100, 100))


def test_lineup_decides_ranks_and_leg_count_when_names_are_unread(room):
    lineup_db.set_initial_lineup(
        room.conn,
        room.room_id,
        {"mine": [room.ids[n] for n in MINE], "opponent": [room.ids[n] for n in OPPONENT]},
    )
    view = LiveMatchView(1, _at(0), [], [], [_goal(1, "たろう", None)], None)
    main._publish_live_match(room.conn, _Machine(view))
    assert room.hp() == (100, 92)


def test_deleting_a_match_removes_its_settings(room):
    match_id = room.save(1, 0, [])
    room.post("settings", match_id=str(match_id), item_mine="attack")
    delete_match(room.conn, match_id)
    assert room.conn.execute(f"SELECT COUNT(*) FROM {store.TABLE}").fetchone()[0] == 0


def test_widget_is_empty_unless_the_room_is_selected(room):
    private_room.set_tournament_selection(None)
    assert room.state() is None
    assert room.client.get("/api/tournaments/zankyo_01/hp?latest=1").json()["state"]["room_id"] == room.room_id
    assert "latest=1" not in room.client.get("/overlay/zankyo_01/hp").text
    assert "latest=1" in room.client.get("/overlay/zankyo_01/hp?debug_bg=1").text


def test_nothing_is_published_outside_the_tournament_room(room, monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    room.publish(1, 0, [_goal(1, "たろう", "mine")])
    assert live_match.get() is None


def test_pages_link_to_the_hp_page(room):
    room.save(1, 0, [])
    assert room.base in room.client.get(f"/private-rooms/{room.room_id}").text
    assert "/tournaments/zankyo_01/hp" in room.client.get("/admin").text
    response = room.client.get("/tournaments/zankyo_01/hp", follow_redirects=False)
    assert response.headers["location"] == room.base


def test_open_questions_are_shown_even_without_a_room(tmp_path):
    connect(tmp_path / "empty.db").close()
    text = TestClient(create_app(tmp_path / "empty.db")).get("/tournaments/zankyo_01/hp").text
    assert "残響の部屋がまだありません" in text
    assert '<details class="zk-details" open>' in text
    for question, assumption in rules.OPEN_QUESTIONS:
        assert question in text and assumption in text


def test_open_questions_are_folded_on_the_room_page(room):
    text = room.client.get(room.base).text
    assert '<details class="zk-details">' in text
    assert rules.OPEN_QUESTIONS[0][0] in text


def test_player_names_are_not_sent_to_the_widget(room):
    room.publish(1, 0, [_goal(1, "たろう", "mine")])
    text = room.client.get("/api/tournaments/zankyo_01/hp").text
    assert not any(name in text for name in MINE + OPPONENT)


def test_rounds_list_the_current_bout(room):
    """Issue #566: 配信の枠に出す試合ごとの記録。計算に入れない試合・決着した前の対戦は出さない。"""
    room.set_kind("main")
    assert room.frame()["rounds"] == []
    first = room.save(1, 0, [_goal(1, "たろう", "mine")], (1, 0))
    room.publish(2, 10, [_goal(1, "ミケ", "opponent")])
    rounds = room.frame()["rounds"]
    # 2試合目はまだスコアを読めていないため、ゴールから数える
    assert [(r["number"], r["live"], r["score"]) for r in rounds] == [(1, False, [1, 0]), (2, True, [0, 1])]
    assert rounds[-1]["hp"] == {side: room.state()["sides"][side]["hp"] for side in ("mine", "opponent")}
    live_match.clear()
    room.post("settings", match_id=first, not_counted="on")
    assert room.frame()["rounds"] == []


def test_main_room_frame_has_no_player_names(room):
    room.set_kind("main")
    room.save(1, 0, [_goal(1, "たろう", "mine")])
    text = room.client.get("/api/tournaments/zankyo_01/frame").text
    assert not any(name in text for name in MINE + OPPONENT)
    assert "practice" not in room.frame()


def test_item_is_used_only_after_its_match(room):
    room.set_kind("main")
    item = {"item_mine": "attack", "item_opponent": "heal", "incident": "drop_host_mine"}
    assert room.frame()["used"] == {"mine": None, "opponent": None}
    room.post("settings", slot="current", live_no="", **item)
    room.publish(1, 0, [])
    state = room.frame()
    assert (state["sides"]["mine"]["item"], state["used"]["mine"]) == ("attack", None)
    room.save(1, 0, [])
    state = room.frame()
    # 部屋が落ちた試合では、部屋主でない側のアイテムは復活する
    assert (state["sides"]["mine"]["item"], state["used"]) == (None, {"mine": "attack", "opponent": None})
    assert state["rounds"][0]["items"] == {"mine": "attack", "opponent": "heal"}


def test_practice_totals_ignore_bouts(room):
    """Issue #582: HPが0になった後・5試合を超えた後のゴールも、ダメージの累計に入る。"""
    for number in range(1, 8):
        goals = [_goal(1, "ポチ", "opponent"), _goal(2, "ポチ", "opponent"), _goal(3, "たろう", "mine")]
        room.save(number, number * 10, goals)
    room.publish(8, 80, [_goal(1, None, "mine", own=True)])
    data = room.frame()["practice"]
    assert (data["current"], len(data["matches"])) == (8, 8)
    assert data["record"] == {"win": 7, "lose": 0, "draw": 0}  # 進行中の試合は数えない
    assert data["matches"][0] == {"number": 1, "live": False, "result": "win", "score": [1, 2], "damage": [8, 60]}
    mine, opponent = data["damage"]["mine"], data["damage"]["opponent"]
    assert (mine["total"], mine["own_goal"], opponent["total"]) == (7 * 8 + 8, 8, 7 * 60)
    assert mine["players"][0] == {"name": "たろう", "damage": 56}
    assert [row["name"] for row in opponent["players"]] == OPPONENT  # 得点していない人も出す


def test_practice_skips_uncounted_matches_and_numbers_the_next_one(room):
    first = room.save(1, 0, [_goal(1, "たろう", "mine")])
    room.save(2, 10, [])
    room.post("settings", match_id=first, not_counted="on")
    data = room.frame()["practice"]
    assert (data["current"], [m["score"] for m in data["matches"]]) == (2, [[0, 0]])
    assert data["damage"]["mine"]["total"] == 0


def test_practice_rows_are_limited(room):
    data = room.load()
    extra = {player_id: 10 * index for index, player_id in enumerate(room.ids.values(), start=1)}
    rows = practice._player_rows(data, [], "mine", extra)
    assert len(rows) == practice.MAX_PLAYER_ROWS
    assert rows[-1] == {"name": "ほか", "damage": 10 + 20 + 30 + 40}
    assert sum(row["damage"] for row in rows) == sum(extra.values())


def test_ending_practice_shows_all_matches_until_the_next_one(room):
    assert room.post("practice", status=400, ended="1")["error"]  # まだ試合が無い
    room.publish(1, 0, [])
    assert "試合中" in room.post("practice", status=400, ended="1")["error"]
    room.save(1, 0, [])
    room.post("practice", ended="1")
    assert room.frame()["practice"]["ended"]
    assert "練習に戻る" in room.client.get(room.base).text
    room.post("practice", ended="")
    assert not room.frame()["practice"]["ended"]
    room.post("practice", ended="1")
    room.save(2, 10, [])  # 途中の状態を一度も読まれないまま次の試合が終わっても戻る
    assert not room.frame()["practice"]["ended"]
    assert "練習を終わる" in room.client.get(room.base).text


def test_main_room_has_no_end_button(room):
    room.set_kind("main")
    room.save(1, 0, [])
    assert "練習を終わる" not in room.client.get(room.base).text
    assert room.post("practice", status=400, ended="1")["error"]


def test_frame_page_works_with_and_without_local_images(room, monkeypatch):
    page = "/overlay/zankyo_01/frame"
    text = room.client.get(page + "?debug_bg=1").text
    assert "ゲーム画面(" in text and "latest=1" in text
    monkeypatch.setattr(pages, "_local_image_url", lambda name: None)
    text = room.client.get(page).text
    assert "ゲーム画面(" not in text and "latest=1" not in text
    assert "zf-logo" not in text and '"image": null' in text


def test_obs_scenes_follow_the_selected_room(room, monkeypatch):
    """Issue #566: 残響の部屋を選んでいる間だけ専用のシーンにし、変わったときだけ切り替える。"""
    calls = []

    class _Controller:
        def use_room_scenes(self, scenes, in_match):
            calls.append((scenes, in_match))

    sync, controller = RoomSceneSync(), _Controller()
    # 「新しい部屋」を選んだだけで、まだ部屋が無い
    private_room.set_tournament_selection(TournamentSelection(room.tournament_id, "practice"))
    sync.sync(room.conn, controller, False)
    assert calls == []
    private_room.bind_tournament_room(room.room_id)
    sync.sync(room.conn, controller, False)
    sync.sync(room.conn, controller, True)
    assert calls == [(OBS_SCENES, False)]
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    sync.sync(room.conn, controller, True)
    assert calls == [(OBS_SCENES, False), (None, True)]


def test_obs_scenes_are_unchanged_for_a_tournament_without_its_own(room):
    other = tournament_db.create_tournament(
        room.conn,
        "other_cup",
        core.parse_tournament_input(name="別の大会", entry_format="team4", host_name="", memo="", days=()),
    )
    private_room.set_tournament_selection(TournamentSelection(other, "main", room.room_id))
    RoomSceneSync().sync(room.conn, None, False)  # controllerを呼べば失敗する


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("player:mine:3", GoalChoice("player", "mine", 3)),
        ("own:mine", GoalChoice("own", "mine")),
        ("unknown:opponent", GoalChoice("unknown", "opponent")),
        ("player:mine", None),
        ("own:both", None),
        ("", None),
    ],
)
def test_parse_goal_choice(text, expected):
    assert goal_sides.parse_choice(text) == expected


def test_run_saves_the_corrected_match_before_showing_the_next_one(room, monkeypatch, tmp_path):
    """「やりなおす」で中断した試合は、次の試合のVS画面と同じフレームで保存される。その試合に
    試合中の修正が入り、進行中の試合が次の試合に入れ替わること(main.run()の配線)。"""
    from test_main import _BRIGHT_FRAME, _ListReader

    from nss_tracker.rank_entry_clips import RankEntryClipRecorder

    first_goals = [_goal(1, "たろう", "mine")]

    class _LiveMachine:
        current_state, in_match, match_end_seen = "watching", True, False
        current_match_has_rank, session_match_no, live_version = False, 0, 0
        view = None
        frame_no = 0

        def process_frame(self, frame, blackout=None):
            self.frame_no += 1
            if self.frame_no == 1:
                self.session_match_no, self.live_version = 1, 1
                self.view = LiveMatchView(1, _at(0), list(MINE), list(OPPONENT), first_goals, None)
            elif self.frame_no == 2:
                room.post("goal", ref="l1", choice="own:mine")  # 試合中に直す
                self.session_match_no, self.live_version = 2, 2
                self.view = LiveMatchView(2, _at(10), list(MINE), list(OPPONENT), [], None)
                return MatchResult("win", None, None, None, _at(6), goals=first_goals, session_match_no=1,
                                   vs_detected_at=_at(0), interrupted=True)  # fmt: skip
            elif self.frame_no == 3:
                seen["state"], seen["live"] = room.state(), live_match.get()
            return None

        def pop_vs_screen_event(self):
            return None

        def live_view(self):
            return self.view

    seen = {}
    monkeypatch.setattr(main, "_warmup_ocr_engines", lambda: None)
    scenes = []
    obs = type(
        "Obs",
        (),
        {"set_in_match": lambda self, value: None, "use_room_scenes": lambda self, *args: scenes.append(args)},
    )()
    recorders = [RankEntryClipRecorder(output_dir=tmp_path / name) for name in ("a", "b")]
    main.run(_ListReader([_BRIGHT_FRAME] * 3), _LiveMachine(), room.conn, room.session_id, obs, 10.0, *recorders)

    assert seen["live"].match_no == 2 and seen["live"].goals == []
    assert (seen["state"]["match"], seen["state"]["live"]) == (2, True)
    assert seen["state"]["sides"]["mine"]["hp"] == 90
    assert live_match.get() is None  # 終了時に消す
    assert [scene for scene, _ in scenes] == [OBS_SCENES]  # 選んでいる大会のシーンを1回だけ指定する
