"""プレイヤーDB(Issue #517)の入力の検証・名前の照合・最高ランクの並び順。

DBにもWebにも依存しない純粋な処理だけを置く(manual_match.py・rank_warnings.pyと
同じ分け方)。SQLはdatabase/players.py、ページはweb/player_pages.pyが担う。

プレイヤーDBは専用部屋・大会でのみ使う名簿で、手動で入力する。野良の記録
(goals.scorer_name等)とは結び付けない(ユーザーとの相談で決定)。

名前の照合(`name_key`):
    重複のチェックと、読み取った表示名をプレイヤーに結び付けるとき(#521)に使う。
    NFKC正規化(全角/半角の違いをなくす)をしてから、英字の大文字/小文字を区別しない
    (`casefold`)。保存する名前自体は入力どおりの文字のまま残す。
    プレイヤーの名前とエイリアスは同じ「表示名の候補」として扱うため、照合のキーは
    名前・エイリアスをまたいで全体で重複させない。

最高ランク:
    両手・レッグバンドそれぞれに「帯+整数」(例: ∞45、S9)を持たせる。どちらか一方は
    入力必須。並び順は帯の順(∞ > S > A > B > C > D > E)、同じ帯の中では数値の
    大きい方が上(∞1はS9より上)。
"""

import unicodedata
from dataclasses import dataclass
from typing import Optional

# 上ほど高いランク。並べ替えはこの順番で行う
PEAK_RANK_TIERS = ("∞", "S", "A", "B", "C", "D", "E")

# 帯ごとの数値の範囲。∞/S/Aはmanual_match.VS_TIER_VALUE_RANGESと同じユーザー確認済みの
# 仕様による。B〜Eは範囲が分からないため、0以上99以下だけを確かめる
_PEAK_RANK_VALUE_RANGES = {"∞": (0, 49), "S": (0, 9), "A": (0, 29)}
_UNKNOWN_TIER_VALUE_RANGE = (0, 99)

NAME_MAX_LENGTH = 50
MEMO_MAX_LENGTH = 1000

ALIAS_SOURCE_MANUAL = "manual"
ALIAS_SOURCE_OCR = "ocr"
ALIAS_SOURCES = (ALIAS_SOURCE_MANUAL, ALIAS_SOURCE_OCR)


class PlayerInputError(ValueError):
    """入力値の誤り。メッセージはそのまま画面に出す。"""


def name_key(text: str) -> str:
    """名前・エイリアスの照合用のキー(モジュールdocstring参照)。"""
    return unicodedata.normalize("NFKC", text).strip().casefold()


def clean_name(text: str, label: str = "名前") -> str:
    """名前・エイリアスの入力を検証し、前後の空白を除いた値を返す。"""
    cleaned = text.strip()
    if not cleaned or not name_key(cleaned):
        raise PlayerInputError(f"{label}を入力してください。")
    if len(cleaned) > NAME_MAX_LENGTH:
        raise PlayerInputError(f"{label}は{NAME_MAX_LENGTH}文字以内にしてください。")
    return cleaned


@dataclass(frozen=True)
class PeakRank:
    """最高ランク(帯+整数)。"""

    tier: str
    value: int

    def __str__(self) -> str:
        return f"{self.tier}{self.value}"


def parse_peak_rank(tier_text: str, value_text: str, label: str) -> Optional[PeakRank]:
    """帯と数値の入力から最高ランクを作る。両方とも空欄ならNone(未入力)。"""
    tier = tier_text.strip()
    value_text = value_text.strip()
    if not tier and not value_text:
        return None
    if not tier:
        raise PlayerInputError(f"{label}の帯を選んでください。")
    if tier not in PEAK_RANK_TIERS:
        raise PlayerInputError(f"{label}の帯が正しくありません。")
    if not value_text:
        raise PlayerInputError(f"{label}の数値を入力してください。")
    normalized = unicodedata.normalize("NFKC", value_text)
    if not normalized.isdecimal():
        raise PlayerInputError(f"{label}の数値は0以上の整数で入力してください。")
    value = int(normalized)
    minimum, maximum = _PEAK_RANK_VALUE_RANGES.get(tier, _UNKNOWN_TIER_VALUE_RANGE)
    if not minimum <= value <= maximum:
        raise PlayerInputError(f"{label}の{tier}帯の数値は{minimum}〜{maximum}で入力してください。")
    return PeakRank(tier, value)


def peak_rank_from_columns(tier: Optional[str], value: Optional[int]) -> Optional[PeakRank]:
    """DBの列(帯・数値)から最高ランクを作る。"""
    if tier is None or value is None:
        return None
    return PeakRank(tier, value)


@dataclass(frozen=True)
class PlayerInput:
    """プレイヤーの追加・編集の入力(検証済み)。"""

    name: str
    both_hands: Optional[PeakRank]
    leg_band: Optional[PeakRank]
    memo: Optional[str]


def parse_player_input(
    *,
    name: str,
    both_tier: str,
    both_value: str,
    leg_tier: str,
    leg_value: str,
    memo: str,
) -> PlayerInput:
    """プレイヤーの追加・編集フォームの入力を検証する。"""
    cleaned_name = clean_name(name)
    both_hands = parse_peak_rank(both_tier, both_value, "両手の最高ランク")
    leg_band = parse_peak_rank(leg_tier, leg_value, "レッグバンドの最高ランク")
    if both_hands is None and leg_band is None:
        raise PlayerInputError("両手・レッグバンドのどちらかの最高ランクを入力してください。")
    cleaned_memo = memo.strip()
    if len(cleaned_memo) > MEMO_MAX_LENGTH:
        raise PlayerInputError(f"メモは{MEMO_MAX_LENGTH}文字以内にしてください。")
    return PlayerInput(cleaned_name, both_hands, leg_band, cleaned_memo or None)


def peak_rank_sort_key(rank: PeakRank) -> tuple[int, int]:
    """高いランクほど小さくなる並べ替えキー(未入力の扱いはsort_playersが受け持つ)。"""
    return (PEAK_RANK_TIERS.index(rank.tier), -rank.value)


SORT_COLUMNS = ("name", "both", "leg")


def sort_players(players: list, column: str, descending: bool) -> list:
    """プレイヤーを並べ替える。

    playersの各要素は`name`・`both_hands`・`leg_band`(PeakRankかNone)の属性を持つもの。
    最高ランクの列はランクの順で並べ、「降順」を高いランクが上とする。未入力の
    プレイヤーは昇順・降順どちらでも常に最後に置く。名前は照合キーの順。
    """
    if column == "name":
        return sorted(players, key=lambda p: (name_key(p.name), p.name), reverse=descending)
    attribute = "both_hands" if column == "both" else "leg_band"
    present = [p for p in players if getattr(p, attribute) is not None]
    missing = [p for p in players if getattr(p, attribute) is None]
    # 降順(高いランクが上) = 並べ替えキーの昇順
    present.sort(key=lambda p: (peak_rank_sort_key(getattr(p, attribute)), name_key(p.name)), reverse=not descending)
    missing.sort(key=lambda p: name_key(p.name))
    return present + missing
