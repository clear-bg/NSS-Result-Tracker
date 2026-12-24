"""アリーナのチーム分け・勝数と順位・レート計算・入力の検証(Issue #553)。

DBにもWebにも依存しない純粋な処理。NSS-Order-Estimatorの`ArenaLogicService`・
`ScoreBasedRatingCalculator`・`SeasonRepository`の検証部分を移したもの。

アリーナの形:
- 1セッションは8人(スロット0〜7、スロット0が部屋主)・14ラウンド
- ラウンドごとに青チーム4人が固定の表(`BLUE_SLOTS`)で決まり、残り4人がオレンジ。
  14ラウンドで、どの2人も味方として6回・相手として8回当たる。スロット0は常に青
- 入力はラウンドごとの勝利チームだけ。各人の勝数(0〜14)で順位を付ける(同じ勝数は同じ順位)

レート:
- 初期値1500。セッションごとに、自分以外の参加者のレートの平均から期待勝数
  (14 × 1/(1+10^((相手平均−自分)/400)))を出し、`K × (実際の勝数 − 期待勝数)`を足す(K=16)
- 元の実装は保存のたびにDBの値へ加算していたため、セッションを削除・修正してもレートが
  戻らなかった。ここでは保存せず、**セッションを古い順に当てはめ直して毎回求める**
  (`replay`、ユーザーとの相談で決定)。式そのものは変えていない
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Hashable, Iterable, Mapping, Optional, Sequence

SLOT_COUNT = 8
TOTAL_ROUNDS = 14
BLUE = 1
ORANGE = 2

# ラウンド番号(1〜14) → 青チームのスロット(0始まり)。元のExcelの集計表から引き継いだ表
BLUE_SLOTS: Mapping[int, tuple[int, int, int, int]] = {
    1: (0, 1, 2, 3),
    2: (0, 2, 4, 6),
    3: (0, 3, 4, 7),
    4: (0, 1, 6, 7),
    5: (0, 2, 5, 7),
    6: (0, 1, 4, 5),
    7: (0, 3, 5, 6),
    8: (0, 1, 2, 4),
    9: (0, 3, 4, 6),
    10: (0, 1, 3, 7),
    11: (0, 2, 3, 5),
    12: (0, 2, 6, 7),
    13: (0, 1, 5, 6),
    14: (0, 4, 5, 7),
}

DEFAULT_RATING = 1500.0
RATING_K = 16.0


class ArenaInputError(ValueError):
    """入力の誤り。メッセージはそのまま画面に出す。"""


def team_of(round_no: int, slot: int) -> int:
    """そのラウンドでスロットの人が入るチーム(BLUE/ORANGE)。"""
    if round_no not in BLUE_SLOTS:
        raise ValueError(f"ラウンド番号は1〜{TOTAL_ROUNDS}です: {round_no}")
    if not 0 <= slot < SLOT_COUNT:
        raise ValueError(f"スロットは0〜{SLOT_COUNT - 1}です: {slot}")
    return BLUE if slot in BLUE_SLOTS[round_no] else ORANGE


def count_wins(winners: Sequence[int]) -> list[int]:
    """ラウンドごとの勝利チーム(1ラウンド目から順。0=未入力)から、スロットごとの勝数を返す。

    入力の途中でも呼べるよう、14ラウンドに足りない分・未入力のラウンドは数えない。
    """
    wins = [0] * SLOT_COUNT
    for index, winner in enumerate(winners[:TOTAL_ROUNDS]):
        if winner not in (BLUE, ORANGE):
            continue
        for slot in range(SLOT_COUNT):
            if team_of(index + 1, slot) == winner:
                wins[slot] += 1
    return wins


def rank_by_wins(wins: Sequence[int]) -> list[int]:
    """勝数から順位を返す。同じ勝数は同じ順位で、次の順位はその人数分だけ飛ぶ(1, 2, 2, 4…)。"""
    return [sum(1 for other in wins if other > mine) + 1 for mine in wins]


def validate_session(player_ids: Sequence[Optional[int]], winners: Sequence[int]) -> None:
    """保存するセッションの形を確かめる(8人が全員別の人、14ラウンドすべてに勝利チーム)。"""
    if len(player_ids) != SLOT_COUNT or any(player_id is None for player_id in player_ids):
        raise ArenaInputError(f"プレイヤーを{SLOT_COUNT}人入力してください")
    if len(set(player_ids)) != SLOT_COUNT:
        raise ArenaInputError("同じプレイヤーが2か所に入っています")
    if len(winners) != TOTAL_ROUNDS or any(winner not in (BLUE, ORANGE) for winner in winners):
        raise ArenaInputError(f"{TOTAL_ROUNDS}ラウンドすべての勝利チームを入力してください")


def rate_session(ratings: Mapping[Hashable, float], wins: Mapping[Hashable, int]) -> dict:
    """1セッション分のレートの変化を当てはめ、参加者ごとの新しいレートを返す。

    `ratings`は参加者の今のレート、`wins`は14ラウンド中の勝数(キーは同じ)。
    全員の新しいレートを、当てはめる前のレートから求める(順に書き換えながら計算しない)。
    """
    if len(ratings) <= 1:
        return dict(ratings)
    total = sum(ratings.values())
    result = {}
    for key, mine in ratings.items():
        others_average = (total - mine) / (len(ratings) - 1)
        expected_wins = TOTAL_ROUNDS / (1.0 + 10.0 ** ((others_average - mine) / 400.0))
        result[key] = max(0.0, mine + RATING_K * (wins[key] - expected_wins))
    return result


@dataclass(frozen=True)
class SessionResult:
    """レートの計算に使う1セッション分の結果。"""

    session_id: int
    held_at: datetime
    wins: Mapping[int, int]  # プレイヤーID → 勝数


@dataclass(frozen=True)
class RatingPoint:
    session_id: int
    held_at: datetime
    rating: float  # そのセッションを当てはめた後のレート


@dataclass
class Standing:
    """ある期間(シーズンまたは全期間)でのプレイヤーの成績。"""

    player_id: int
    rating: float = DEFAULT_RATING
    sessions: int = 0
    round_wins: int = 0
    last_played_at: Optional[datetime] = None
    history: list[RatingPoint] = field(default_factory=list)

    @property
    def rounds(self) -> int:
        return self.sessions * TOTAL_ROUNDS


def replay(sessions: Iterable[SessionResult]) -> dict[int, Standing]:
    """セッションを古い順(開催日時→ID)に当てはめ、プレイヤーごとの成績を返す。

    渡したセッションに初めて出てきた人は初期レートから始まる。シーズンのレートは
    そのシーズンのセッションだけを、全期間のレートは全セッションを渡して求める。
    """
    standings: dict[int, Standing] = {}
    for session in sorted(sessions, key=lambda item: (item.held_at, item.session_id)):
        for player_id in session.wins:
            standings.setdefault(player_id, Standing(player_id))
        new_ratings = rate_session(
            {player_id: standings[player_id].rating for player_id in session.wins}, session.wins
        )
        for player_id, wins in session.wins.items():
            standing = standings[player_id]
            standing.rating = new_ratings[player_id]
            standing.sessions += 1
            standing.round_wins += wins
            standing.last_played_at = session.held_at
            standing.history.append(RatingPoint(session.session_id, session.held_at, standing.rating))
    return standings


# --- プレイヤーごとの戦績・相性(Issue #556) ---

# 相性(味方・相手としての勝率)に出すのは、この数以上のラウンドを一緒に遊んだ相手だけ
AFFINITY_MIN_ROUNDS = 5
AFFINITY_TOP_COUNT = 3


@dataclass(frozen=True)
class SessionLineup:
    """1セッションの並び(スロット順のプレイヤー)とラウンドごとの勝利チーム。"""

    player_ids: Sequence[int]
    winners: Sequence[int]


@dataclass
class PlayerStats:
    """あるプレイヤーの戦績(渡したセッションの範囲)。"""

    sessions: int = 0
    firsts: int = 0  # 1位(同率を含む)の回数
    rank_total: int = 0
    blue_rounds: int = 0
    blue_wins: int = 0
    orange_rounds: int = 0
    orange_wins: int = 0

    @property
    def average_rank(self) -> Optional[float]:
        return self.rank_total / self.sessions if self.sessions else None

    @property
    def first_rate(self) -> Optional[float]:
        return self.firsts / self.sessions if self.sessions else None

    @property
    def rounds(self) -> int:
        return self.blue_rounds + self.orange_rounds

    @property
    def round_wins(self) -> int:
        return self.blue_wins + self.orange_wins


@dataclass
class Affinity:
    """ある相手と同じチーム(または相手チーム)だったラウンドの数と、そのうち自分が勝った数。"""

    player_id: int
    rounds: int = 0
    wins: int = 0

    @property
    def win_rate(self) -> float:
        return self.wins / self.rounds if self.rounds else 0.0


@dataclass
class PlayerDetails:
    stats: PlayerStats
    partners: dict[int, Affinity]  # 味方だったとき
    rivals: dict[int, Affinity]  # 相手だったとき

    def best_partners(self) -> list[Affinity]:
        """味方のときの勝率が高い相手(勝率の高い順→ラウンド数の多い順)。"""
        return _top_affinities(self.partners.values(), best=True)

    def worst_rivals(self) -> list[Affinity]:
        """相手のときの自分の勝率が低い相手(勝率の低い順→ラウンド数の多い順)。"""
        return _top_affinities(self.rivals.values(), best=False)


def _top_affinities(affinities: Iterable[Affinity], best: bool) -> list[Affinity]:
    enough = [item for item in affinities if item.rounds >= AFFINITY_MIN_ROUNDS]
    enough.sort(key=lambda item: (-item.win_rate if best else item.win_rate, -item.rounds, item.player_id))
    return enough[:AFFINITY_TOP_COUNT]


def player_details(player_id: int, sessions: Iterable[SessionLineup]) -> PlayerDetails:
    """プレイヤーの戦績と、他の人との相性を数える。出ていないセッションは数えない。"""
    stats = PlayerStats()
    partners: dict[int, Affinity] = {}
    rivals: dict[int, Affinity] = {}
    for session in sessions:
        if player_id not in session.player_ids:
            continue
        slot = list(session.player_ids).index(player_id)
        rank = rank_by_wins(count_wins(session.winners))[slot]
        stats.sessions += 1
        stats.rank_total += rank
        if rank == 1:
            stats.firsts += 1
        for round_no, winner in enumerate(session.winners, start=1):
            if winner not in (BLUE, ORANGE):
                continue
            team = team_of(round_no, slot)
            won = winner == team
            if team == BLUE:
                stats.blue_rounds += 1
                stats.blue_wins += won
            else:
                stats.orange_rounds += 1
                stats.orange_wins += won
            for other_slot, other_id in enumerate(session.player_ids):
                if other_id == player_id:
                    continue
                table = partners if team_of(round_no, other_slot) == team else rivals
                affinity = table.setdefault(other_id, Affinity(other_id))
                affinity.rounds += 1
                affinity.wins += won
    return PlayerDetails(stats, partners, rivals)


# --- シーズン ---


@dataclass(frozen=True)
class SeasonPeriod:
    """シーズンの期間。終了日がNoneなら終わりが決まっていない(進行中など)。"""

    season_id: Optional[int]
    start_date: date
    end_date: Optional[date]


def validate_season_period(target: SeasonPeriod, others: Iterable[SeasonPeriod]) -> None:
    """終了日が開始日より前でないこと、他のシーズンと期間が重なっていないことを確かめる。

    終了日が決まっていないシーズンは、開始日からずっと続くものとして比べる。
    """
    if target.end_date is not None and target.end_date < target.start_date:
        raise ArenaInputError("終了日は開始日以降の日付にしてください")
    target_end = target.end_date or date.max
    for other in others:
        if other.season_id == target.season_id:
            continue
        if target.start_date <= (other.end_date or date.max) and target_end >= other.start_date:
            raise ArenaInputError("指定した期間は他のシーズンと重なっています")


def next_season_dates(active_start: Optional[date], today: date) -> tuple[Optional[date], date]:
    """新しいシーズンを始めるときの(今のシーズンの終了日, 新しいシーズンの開始日)。

    今のシーズンは昨日で終え、新しいシーズンは今日から始める。今のシーズンが今日以降に
    始まっている場合は、期間が逆転しないよう、その開始日で終えて翌日から始める。
    今のシーズンが無ければ今日から始める(終了日はNone)。
    """
    if active_start is None:
        return None, today
    previous_end = active_start if active_start >= today else today - timedelta(days=1)
    return previous_end, previous_end + timedelta(days=1)
