"""大会・エントリーの入力の検証と、表示に使う計算(Issue #518)。

DBにもWebにも依存しない純粋な処理だけを置く(SQLはdatabase/tournaments.py、
ページはweb/tournament_pages.py)。

出場スタイル:
    エントリーのメンバーごとに、両手・レッグバンドのどちらで出るかを持つ。既定は
    「自動」で、プレイヤーDBの最高ランクから判断する(両手が未登録、またはレッグ
    バンドの方が高ければレッグバンド。同じランクなら両手)。特定の大会だけ違う
    スタイルで出る人のために、エントリーごとに「両手」「レッグバンド」で上書きできる
    (プレイヤーDBは変えない)。

チームの最高ランクの合計:
    メンバーの出場スタイル側の最高ランクを、∞/S/A帯を跨いで比較できる統一スケール
    (rank_estimate.convert_rank_tier_to_unified_scale、対戦相手ランク比較(Issue #100)と
    同じ換算。∞45→45、S9→-1、A29→-11)に直して足す。試合に出る人数(4人チームは4人、
    2人タッグは2人)より多くメンバーがいる場合(5人チーム)は、高い方から試合に出る
    人数分だけを足す。B〜E帯・最高ランクが無い人は数えられないため「不明」として
    別に数える。
"""

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Iterable, Optional

from nss_tracker.players import PeakRank, peak_rank_sort_key
from nss_tracker.rank_estimate import convert_rank_tier_to_unified_scale
from nss_tracker.timeutil import JST


class TournamentInputError(ValueError):
    """入力値の誤り。メッセージはそのまま画面に出す。"""


# 大会IDはPythonのパッケージ名・テーブル名の先頭にそのまま使う(Issue #522)ため、
# 英小文字で始まる英小文字・数字・アンダースコアに限る
_CODE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
# このパッケージに置くモジュールの名前と重ならないようにする
_RESERVED_CODES = frozenset({"core", "registry"})

NAME_MAX_LENGTH = 100
MEMO_MAX_LENGTH = 5000
STAGE_NAME_MAX_LENGTH = 50


@dataclass(frozen=True)
class EntryFormat:
    label: str
    min_members: int
    max_members: int

    @property
    def players_per_match(self) -> int:
        """1試合に出る人数(チームの合計に数える人数)。"""
        return self.min_members


FORMATS = {
    "team4": EntryFormat("4人チーム", 4, 5),
    "tag2": EntryFormat("2人タッグ", 2, 2),
}

PLAY_STYLE_AUTO = "auto"
PLAY_STYLE_BOTH = "both"
PLAY_STYLE_LEG = "leg"
PLAY_STYLES = (PLAY_STYLE_AUTO, PLAY_STYLE_BOTH, PLAY_STYLE_LEG)

ROOM_KIND_PRACTICE = "practice"
ROOM_KIND_MAIN = "main"
ROOM_KINDS = {ROOM_KIND_PRACTICE: "練習", ROOM_KIND_MAIN: "本番"}


def validate_code(text: str) -> str:
    code = text.strip()
    if not code:
        raise TournamentInputError("大会IDを入力してください。")
    if not _CODE_PATTERN.match(code):
        raise TournamentInputError(
            "大会IDは英小文字で始め、英小文字・数字・アンダースコア(_)だけで2〜40文字にしてください(例: winter_cup_2026)。"
        )
    if code in _RESERVED_CODES:
        raise TournamentInputError(f"大会ID「{code}」は使えません。")
    return code


@dataclass(frozen=True)
class TournamentInput:
    name: str
    entry_format: str
    host_name: Optional[str]
    memo: Optional[str]
    days: tuple[datetime, ...]


def parse_tournament_input(
    *, name: str, entry_format: str, host_name: str, memo: str, days: Iterable[str]
) -> TournamentInput:
    """大会の登録・編集フォームの入力を検証する。日程は空欄を無視し、時刻順に並べる。"""
    cleaned_name = name.strip()
    if not cleaned_name:
        raise TournamentInputError("大会名を入力してください。")
    if len(cleaned_name) > NAME_MAX_LENGTH:
        raise TournamentInputError(f"大会名は{NAME_MAX_LENGTH}文字以内にしてください。")
    if entry_format not in FORMATS:
        raise TournamentInputError("形式を選んでください。")
    cleaned_memo = memo.strip()
    if len(cleaned_memo) > MEMO_MAX_LENGTH:
        raise TournamentInputError(f"メモは{MEMO_MAX_LENGTH}文字以内にしてください。")
    parsed_days = set()
    for text in days:
        text = text.strip()
        if not text:
            continue
        try:
            parsed_days.add(datetime.strptime(text, "%Y-%m-%dT%H:%M").replace(tzinfo=JST))
        except ValueError:
            raise TournamentInputError(f"日程「{text}」の形式が正しくありません。")
    return TournamentInput(
        name=cleaned_name,
        entry_format=entry_format,
        host_name=host_name.strip() or None,
        memo=cleaned_memo or None,
        days=tuple(sorted(parsed_days)),
    )


def clean_entry_name(text: str) -> Optional[str]:
    cleaned = text.strip()
    if len(cleaned) > NAME_MAX_LENGTH:
        raise TournamentInputError(f"チーム名は{NAME_MAX_LENGTH}文字以内にしてください。")
    return cleaned or None


def clean_stage_name(text: str) -> Optional[str]:
    cleaned = text.strip()
    if len(cleaned) > STAGE_NAME_MAX_LENGTH:
        raise TournamentInputError(f"段階名は{STAGE_NAME_MAX_LENGTH}文字以内にしてください。")
    return cleaned or None


def auto_play_style(both_hands: Optional[PeakRank], leg_band: Optional[PeakRank]) -> str:
    """プレイヤーDBの最高ランクから出場スタイルを判断する(モジュールdocstring参照)。"""
    if leg_band is None:
        return PLAY_STYLE_BOTH
    if both_hands is None or peak_rank_sort_key(leg_band) < peak_rank_sort_key(both_hands):
        return PLAY_STYLE_LEG
    return PLAY_STYLE_BOTH


def resolve_play_style(both_hands: Optional[PeakRank], leg_band: Optional[PeakRank], style: str) -> str:
    """エントリーに設定された出場スタイル(自動なら判断した結果)を両手/レッグバンドで返す。"""
    if style in (PLAY_STYLE_BOTH, PLAY_STYLE_LEG):
        return style
    return auto_play_style(both_hands, leg_band)


def displayed_rank(both_hands: Optional[PeakRank], leg_band: Optional[PeakRank], style: str) -> Optional[PeakRank]:
    """出場スタイル側の最高ランク。そのスタイルの最高ランクが未登録ならNone。"""
    return leg_band if resolve_play_style(both_hands, leg_band, style) == PLAY_STYLE_LEG else both_hands


@dataclass(frozen=True)
class TeamRankTotal:
    total: Optional[int]  # 数えられる人が1人もいなければNone
    counted: int  # 合計に足した人数
    unknown: int  # 試合に出る人数のうち、ランクが数えられず足せなかった人数


def team_rank_total(ranks: Iterable[Optional[PeakRank]], players_per_match: int) -> TeamRankTotal:
    """チームの最高ランクの合計(モジュールdocstring参照)。"""
    ranks = list(ranks)
    values = sorted(
        (
            value
            for value in (convert_rank_tier_to_unified_scale(r.tier, r.value) if r else None for r in ranks)
            if value is not None
        ),
        reverse=True,
    )[:players_per_match]
    unknown = max(0, min(len(ranks), players_per_match) - len(values))
    return TeamRankTotal(total=sum(values) if values else None, counted=len(values), unknown=unknown)


def is_finished(days: Iterable[datetime], today: date) -> bool:
    """本番の最後の日を過ぎていれば終わった大会。日程が未定なら終わっていない。"""
    days = list(days)
    return bool(days) and max(days).astimezone(JST).date() < today


def countdown_text(days: Iterable[datetime], today: date) -> Optional[str]:
    """これからの大会の「あと17日」「今日」「開催中」。日程が未定ならNone。"""
    days = sorted(day.astimezone(JST).date() for day in days)
    if not days:
        return None
    if today < days[0]:
        return f"あと{(days[0] - today).days}日"
    if today in days:
        return "今日"
    return "開催中"
