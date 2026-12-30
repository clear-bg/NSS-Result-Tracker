"""Issue #570: 部屋の試合からラウンドと勝利チームを決める処理のテスト(DB/Webに依存しない)。"""

import itertools

import pytest

from nss_tracker.arena import core
from nss_tracker.arena.auto_fill import RoomMatch, fill_live, fill_rounds

BLUE, ORANGE = core.BLUE, core.ORANGE


def _match(round_no, winner=BLUE, *, unknown=(), mine_blue=True, interrupted=False, score=None, swap=None):
    """そのラウンドのチーム分けどおりの試合。winner=0は同点、swapは取り違えた2人。"""
    blue = set(core.BLUE_SLOTS[round_no])
    orange = set(range(8)) - blue
    if swap:
        a, b = swap
        assert a in blue and b in orange
        blue, orange = (blue - {a}) | {b}, (orange - {b}) | {a}
    blue, orange = frozenset(blue - set(unknown)), frozenset(orange - set(unknown))
    side = None if winner == 0 else "mine" if (winner == BLUE) == mine_blue else "opponent"
    return RoomMatch(
        label=f"R{round_no}の試合",
        mine=blue if mine_blue else orange,
        opponent=orange if mine_blue else blue,
        winner_side=side,
        interrupted=interrupted,
        score=score,
    )


def _winners(*matches):
    return list(fill_rounds(matches).winners)


@pytest.mark.parametrize("mine_blue", [True, False])
def test_full_session_in_order(mine_blue):
    expected = [BLUE if r % 3 else ORANGE for r in range(1, 15)]
    result = fill_rounds([_match(r, w, mine_blue=mine_blue) for r, w in enumerate(expected, 1)])
    assert list(result.winners) == expected
    assert {fill.state for fill in result.rounds} == {"result"}
    assert (result.notices, result.last_round) == ((), 14)


@pytest.mark.parametrize("unknown_count", [1, 4, 7])
def test_unread_names_are_covered_by_the_order(unknown_count):
    """1人でも読めれば、順番からラウンドが、その人の側からどちらが青かが決まる。"""
    for unknown in itertools.combinations(range(8), unknown_count):
        assert _winners(*[_match(r, ORANGE, unknown=unknown) for r in range(1, 15)]) == [ORANGE] * 14


def test_no_names_leaves_blank_with_note():
    result = fill_rounds([_match(1), _match(2, unknown=range(8)), _match(3)])
    assert result.winners[:3] == (BLUE, 0, BLUE)
    assert result.rounds[1].state == "check" and "名前を読めず" in result.rounds[1].note


def test_redo_uses_later_match():
    result = fill_rounds([_match(1), _match(2, BLUE), _match(2, ORANGE), _match(3)])
    assert result.winners[:4] == (BLUE, ORANGE, BLUE, 0)


def test_missing_match_skips_round():
    result = fill_rounds([_match(1), _match(3), _match(4)])
    assert result.winners[:4] == (BLUE, 0, BLUE, BLUE)
    assert result.rounds[1].note == "試合の記録がありません"
    assert result.rounds[4].state is None


def test_ambiguous_match_is_reported_not_guessed():
    # 2・3ラウンド目のどちらかの試合が記録されておらず、残った1試合の名前も読めていない
    result = fill_rounds([_match(1), _match(2, unknown=range(8)), _match(4)])
    assert result.winners[:4] == (BLUE, 0, 0, BLUE)
    assert result.notices == ("R2の試合: 何ラウンド目か決められませんでした",)


def test_misread_match_does_not_shift_the_rest():
    result = fill_rounds([_match(1), _match(2, swap=(0, 1)), _match(3), _match(4)])
    assert result.winners[:4] == (BLUE, 0, BLUE, BLUE)
    assert "チーム分けの表と合いません" in result.rounds[1].note


@pytest.mark.parametrize("mine_blue, score", [(True, (1, 3)), (False, (3, 1))])
def test_interrupted_match_uses_score(mine_blue, score):
    fill = fill_rounds([_match(1, ORANGE, mine_blue=mine_blue, interrupted=True, score=score)]).rounds[0]
    assert (fill.winner, fill.state) == (ORANGE, "score")
    assert "青1-3オレンジ" in fill.note


def test_tie_is_left_blank():
    fill = fill_rounds([_match(1, 0, interrupted=True, score=(2, 2))]).rounds[0]
    assert (fill.winner, fill.state) == (0, "check")
    assert "同点(2-2)" in fill.note


def test_live_match_gives_round_and_leader():
    done = [_match(r) for r in range(1, 14)]
    live = fill_live(done, _match(14, ORANGE, mine_blue=False, score=(2, 1), unknown=(3, 5)))
    assert (live.round_no, live.winner, live.blue_score, live.orange_score) == (14, ORANGE, 1, 2)
    unread = fill_live(done, _match(14, BLUE, score=(1, 0), unknown=range(8)))
    assert (unread.round_no, unread.winner) == (14, 0)
    assert fill_rounds([]).winners == (0,) * 14
