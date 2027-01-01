"""VS画面のランクバッジ(記号と数字)をテンプレート照合で読む(Issue #588)。

`vs_rank.py`(PaddleOCR)は1回の読み取りに実測4.4〜4.8秒かかり、VS画面を確定した
1フレームしか読めない。バッジは固定のフォント・ほぼ固定の位置のため、中央スコア
(`center_score.py`、Issue #493)と同じくOCRを使わず見本との照合で読めるようにする。

**今は`vs_rank.py`と並走させて結果を比べている段階で、記録にはこの値を使っていない**
(`state/match_state.py`参照)。置き換えるかどうかは実配信の結果を見て決める。

### 読み取り方法

1. スロットごとに、数字の中心(x, y)と数字の高さ(px)を持つ(`MINE_SLOTS`/`OPPONENT_SLOTS`)。
   奥のスロットほどバッジが小さい(数字の高さは手前から約15.4/13.3/10.9/10.2px)
2. その高さが`DIGIT_HEIGHT`(16px)になるよう拡大して、記号のまわり・数字のまわりを
   決まった大きさのグレースケール画像として切り出す
3. **記号(∞/S/A)**: 見本と正規化相関(明るさ・コントラストの差を打ち消した一致度、
   -1〜1)を取る。位置のずれは、見本を上下左右に`SEARCH_MARGIN`(拡大後のpx、元の画像では
   約±2.5〜3.8px)までずらして一番高い所を採る
4. **桁の並び**: 数字は四角に近い形の白い字のため、まず「1桁」「2桁」「1を含む」等の
   並び(`_LAYOUTS`)ごとに、字の入る四角を白・それ以外を暗い地とした型と正規化相関を取り、
   一番合う並びと位置を決める。1桁の数は左右が暗い地であることもここで確かめている
   (幅を揃えた型で比べないと、「4」が「41」の中の「4」にそのまま一致してしまう)
5. **数字**: 並びで決まった桁ごとの四角を、その幅の数字の見本すべてと比べ(±1pxずらす)、
   一番近い数字を採る。帯でありえない数(∞50以上・S10以上・A30以上)になったら読めなかった
   ことにする

グレースケールの正規化相関にしたのは、一番奥のスロットの数字が高さ10pxしかなく、
2値にすると形が崩れるため。明るさ・コントラストを打ち消すので、Virtual Cameraと
ローカル録画の色味の差(Issue #373/#431)にも強いと見込んでいる(実配信では未確認)。

### 見本

`vs_rank_templates/`に置く(数字・記号だけの小さな画像で、名前等は写らないためgitで管理する)。

- `digit_{0〜9}_{連番}.png`: 数字1桁(高さ`DIGIT_HEIGHT`、幅は`DIGIT_WIDTHS`)。実物の切り出しを
  1枚ずつそのまま持つ(平均しない)。奥のスロットでは字の中の細い線がつぶれて見え方が
  変わるため、見え方の違う実物を複数持って一番近いものと比べる
- `tier_{inf|S|A}.png`: 記号(`ICON_SIZE`)。こちらは平均した1枚

**見本の無い数字は読めない。** 作り方・足し方は`scripts/build_vs_rank_templates.py`参照。

### 戻り値

`TemplateSlotReading`に、決めた値と一緒に一致度(`tier_score`・`value_score`)と、
2番目に近い別の数字との差(`value_margin`)を入れて返す。一致度が境目に届かなければ
推測せずNoneにする。
"""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

from nss_tracker.detection.vs_rank import SlotRank
from nss_tracker.detection_config import get_detection_value

_SECTION = "vs_rank_template"

# スロットごとの(数字の中心x, 数字の中心y, 数字の高さ)。スロット0が画面手前。
# 解像度1920x1080のフレームを前提とする。fixtures/screenshotsの82・86番の数字を
# 8倍に拡大して白い字の外接矩形を測った値(根拠はIssue #588のコメント参照)
MINE_SLOTS = get_detection_value(
    _SECTION,
    "MINE_SLOTS",
    ((100.2, 880.8, 15.4), (319.0, 796.8, 13.3), (479.0, 722.0, 10.9), (662.0, 658.3, 10.2)),
)
OPPONENT_SLOTS = get_detection_value(
    _SECTION,
    "OPPONENT_SLOTS",
    ((1464.7, 880.8, 15.4), (1285.5, 796.8, 13.3), (1166.1, 721.9, 10.9), (1003.1, 658.0, 10.2)),
)

# 切り出しを揃える数字の高さ(px)。以下の大きさはすべてこの拡大後の値
DIGIT_HEIGHT = 16
# 数字1桁の幅(実測で数字の高さの約0.8倍、「1」だけ約0.45倍)
DIGIT_WIDTHS = {digit: (7 if digit == 1 else 13) for digit in range(10)}
# 数字と数字の間(実測で数字の高さの約0.12倍)
DIGIT_GAP = 2
# 桁の並びの型の大きさ(幅, 高さ)。2桁(13+2+13px)の左右に4px、上下に1pxの暗い地が入る
# (ピルの内側は数字の上下に2px程度しか無く、これ以上広げるとピルの縁が入る)
NUMBER_SIZE = (36, 18)
# 記号の見本の大きさ(幅, 高さ)と、数字の中心から記号の中心までの上方向の距離(数字の高さの倍数)
ICON_SIZE = (48, 36)
ICON_OFFSET_Y = get_detection_value(_SECTION, "ICON_OFFSET_Y", -2.0)
# 見本をずらして探す範囲(上下左右、拡大後のpx)
SEARCH_MARGIN = 4
# 桁ごとの四角を見本と比べるときにずらす範囲(上下左右、拡大後のpx)
CELL_MARGIN = 1

# 一致度の境目(根拠はIssue #588のコメント参照)。届かなければ読めなかったことにする
TIER_SCORE_MIN = get_detection_value(_SECTION, "TIER_SCORE_MIN", 0.80)
LAYOUT_SCORE_MIN = get_detection_value(_SECTION, "LAYOUT_SCORE_MIN", 0.40)
VALUE_SCORE_MIN = get_detection_value(_SECTION, "VALUE_SCORE_MIN", 0.80)
# 2番目に近い別の数字との一致度の差がこれ未満なら「確信度が低い」とする(値は返す)
VALUE_MARGIN_MIN = get_detection_value(_SECTION, "VALUE_MARGIN_MIN", 0.05)

TEMPLATE_DIR = Path(__file__).parent / "vs_rank_templates"
# 見本のファイル名に使う帯の名前(∞はファイル名に使わない)
TIER_FILE_NAMES = {"∞": "inf", "S": "S", "A": "A"}
# 帯ごとの数値の範囲(`manual_match.VS_TIER_VALUE_RANGES`と同じ。detection/から
# 上の層を読み込まないようここにも持つ。揃っていることはテストで確かめている)
TIER_VALUE_RANGES = {"∞": (0, 49), "S": (0, 9), "A": (0, 29)}


@dataclass(frozen=True)
class TemplateSlotReading:
    """1スロット分の読み取り結果。

    tierがNoneならバッジが無い(または記号がどの見本とも一致しない)。tierはあるが
    valueがNoneなら、数字がどの見本とも`VALUE_SCORE_MIN`以上で一致しなかった
    (見本の無い数字を含む数もここに入る)。
    """

    tier: Optional[str]
    value: Optional[int]
    tier_score: float
    value_score: float
    value_margin: float

    @property
    def slot_rank(self) -> SlotRank:
        """`vs_rank.read_slot_rank()`と同じ形にしたもの。"""
        if self.tier is None:
            return SlotRank(None, None)
        if self.tier == "∞" and self.value is None:
            # vs_rank.pyと同じく、∞は数値も読めて初めて∞とみなす
            return SlotRank(None, None)
        return SlotRank(self.tier, self.value)

    @property
    def is_confident(self) -> bool:
        """値まで読めていて、2番目に近い別の数と十分に離れているか。"""
        return self.tier is not None and self.value is not None and self.value_margin >= VALUE_MARGIN_MIN

    def __repr__(self) -> str:
        # ログ用。例: "∞39(0.97/0.95+0.21)" = 記号の一致度/数字の一致度+2番目との差
        return f"{self.slot_rank!r}({self.tier_score:.2f}/{self.value_score:.2f}+{self.value_margin:.2f})"


def extract_patch(
    gray: np.ndarray,
    center: tuple[float, float],
    digit_height: float,
    size: tuple[int, int],
) -> np.ndarray:
    """(x, y)を中心に、数字の高さが`DIGIT_HEIGHT`になる倍率で`size`(幅, 高さ)の画像を切り出す。"""
    scale = digit_height / DIGIT_HEIGHT
    width, height = size
    # 切り出し後の座標(u, v) -> 元の画像の座標。画素の中心どうしを対応させる
    matrix = np.array(
        [
            [scale, 0.0, center[0] - scale * (width - 1) / 2],
            [0.0, scale, center[1] - scale * (height - 1) / 2],
        ],
        dtype=np.float32,
    )
    return cv2.warpAffine(
        gray,
        matrix,
        (width, height),
        flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
        borderMode=cv2.BORDER_REPLICATE,
    ).astype(np.float32)


def _search_size(size: tuple[int, int]) -> tuple[int, int]:
    return (size[0] + 2 * SEARCH_MARGIN, size[1] + 2 * SEARCH_MARGIN)


# 数字のまわりの切り出しの大きさ。並びの型をSEARCH_MARGINまでずらしたうえで、桁ごとの四角を
# さらにCELL_MARGINずらせるだけの広さ
NUMBER_PATCH_SIZE = (
    NUMBER_SIZE[0] + 2 * (SEARCH_MARGIN + CELL_MARGIN),
    NUMBER_SIZE[1] + 2 * (SEARCH_MARGIN + CELL_MARGIN),
)


def number_patch(gray: np.ndarray, slot: tuple[float, float, float]) -> np.ndarray:
    """数字のまわり(`NUMBER_PATCH_SIZE`)を切り出す。"""
    cx, cy, digit_height = slot
    return extract_patch(gray, (cx, cy), digit_height, NUMBER_PATCH_SIZE)


def icon_patch(gray: np.ndarray, slot: tuple[float, float, float]) -> np.ndarray:
    """記号のまわり(見本より`SEARCH_MARGIN`ずつ広い範囲)を切り出す。"""
    cx, cy, digit_height = slot
    return extract_patch(gray, (cx, cy + ICON_OFFSET_Y * digit_height), digit_height, _search_size(ICON_SIZE))


def slot_region(slot: tuple[float, float, float]) -> tuple[int, int, int, int]:
    """1スロットの読み取りに使う範囲(記号と数字の両方、x1, y1, x2, y2)。

    食い違ったときに残す切り出し画像(`state/match_state.py`)と、それを見本作りに
    使うとき(`scripts/build_vs_rank_templates.py`)の両方がこの範囲を使う。
    """
    cx, cy, digit_height = slot
    scale = digit_height / DIGIT_HEIGHT
    icon_width, icon_height = _search_size(ICON_SIZE)
    number_height = NUMBER_PATCH_SIZE[1]
    half_width = scale * icon_width / 2 + 2
    top = cy + ICON_OFFSET_Y * digit_height - scale * icon_height / 2 - 2
    bottom = cy + scale * number_height / 2 + 2
    return (int(np.floor(cx - half_width)), int(np.floor(top)), int(np.ceil(cx + half_width)), int(np.ceil(bottom)))


def label_for(rank: SlotRank) -> str:
    """ファイル名に使えるランクの表記("inf39"・"S8"・"A23"・数値が読めなければ"S"、バッジ無しは"none")。"""
    if rank.tier is None:
        return "none"
    return TIER_FILE_NAMES[rank.tier] + ("" if rank.value is None else str(rank.value))


def parse_label(label: str) -> Optional[SlotRank]:
    """`label_for()`の逆。読めない表記ならNone(バッジ無しは`SlotRank(None, None)`)。"""
    if label == "none":
        return SlotRank(None, None)
    for tier, name in TIER_FILE_NAMES.items():
        if label.startswith(name):
            rest = label[len(name) :]
            if rest == "":
                return SlotRank(tier, None)
            if rest.isdigit():
                return SlotRank(tier, int(rest))
    return None


def _read_gray(path: Path) -> Optional[np.ndarray]:
    # cv2.imreadはWindowsで日本語を含むパスを読めないため、バイト列から読む
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
    except OSError:
        return None
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)


# 桁の並び(桁ごとの幅)。「1」だけ幅が狭いため、1を含むかどうかで並びが変わる
_WIDE = DIGIT_WIDTHS[0]
_NARROW = DIGIT_WIDTHS[1]
_LAYOUTS: tuple[tuple[int, ...], ...] = (
    (_WIDE,),
    (_NARROW,),
    (_WIDE, _WIDE),
    (_NARROW, _WIDE),
    (_WIDE, _NARROW),
    (_NARROW, _NARROW),
)


def layout_cells(widths: tuple[int, ...]) -> list[tuple[int, int]]:
    """桁の並びの型(`NUMBER_SIZE`)の中での、桁ごとの(左端x, 幅)。全体を左右の中央に置く。"""
    total = sum(widths) + DIGIT_GAP * (len(widths) - 1)
    x = (NUMBER_SIZE[0] - total) // 2
    cells = []
    for width in widths:
        cells.append((x, width))
        x += width + DIGIT_GAP
    return cells


def _layout_top() -> int:
    return (NUMBER_SIZE[1] - DIGIT_HEIGHT) // 2


@lru_cache(maxsize=1)
def _layout_templates() -> tuple[tuple[tuple[int, ...], np.ndarray], ...]:
    templates = []
    for widths in _LAYOUTS:
        canvas = np.zeros((NUMBER_SIZE[1], NUMBER_SIZE[0]), dtype=np.float32)
        for x, width in layout_cells(widths):
            canvas[_layout_top() : _layout_top() + DIGIT_HEIGHT, x : x + width] = 255.0
        templates.append((widths, canvas))
    return tuple(templates)


def find_layout(patch: np.ndarray) -> tuple[Optional[tuple[int, ...]], float, tuple[int, int]]:
    """数字のまわりの切り出しに一番合う桁の並びと、その一致度・位置(型の左上のx, y)。

    模様の無い切り出しなら並びはNone。見本作り(`scripts/build_vs_rank_templates.py`)でも
    同じ位置決めを使う。
    """
    best: tuple[Optional[tuple[int, ...]], float, tuple[int, int]] = (None, 0.0, (0, 0))
    for widths in _LAYOUTS:
        score, origin = locate_layout(patch, widths)
        if score > best[1]:
            best = (widths, score, origin)
    return best


def locate_layout(patch: np.ndarray, widths: tuple[int, ...]) -> tuple[float, tuple[int, int]]:
    """決まった桁の並びの型が一番合う位置(型の左上のx, y)と、その一致度。"""
    # 外側のCELL_MARGINは、桁ごとの四角をずらすために残しておく
    inner = patch[CELL_MARGIN : patch.shape[0] - CELL_MARGIN, CELL_MARGIN : patch.shape[1] - CELL_MARGIN]
    if float(inner.std()) < 1.0:
        return 0.0, (0, 0)
    template = dict(_layout_templates())[widths]
    result = cv2.matchTemplate(inner, template, cv2.TM_CCOEFF_NORMED)
    _min, score, _min_loc, location = cv2.minMaxLoc(result)
    if not np.isfinite(score):
        return 0.0, (0, 0)
    return float(score), (int(location[0]) + CELL_MARGIN, int(location[1]) + CELL_MARGIN)


def cell_patch(patch: np.ndarray, origin: tuple[int, int], cell: tuple[int, int]) -> Optional[np.ndarray]:
    """桁1つ分の四角を、周りに`CELL_MARGIN`ずつ付けて切り出す。切り出しからはみ出すならNone。"""
    x1 = origin[0] + cell[0] - CELL_MARGIN
    y1 = origin[1] + _layout_top() - CELL_MARGIN
    x2 = x1 + cell[1] + 2 * CELL_MARGIN
    y2 = y1 + DIGIT_HEIGHT + 2 * CELL_MARGIN
    if x1 < 0 or y1 < 0 or x2 > patch.shape[1] or y2 > patch.shape[0]:
        return None
    return patch[y1:y2, x1:x2]


@lru_cache(maxsize=1)
def _load_templates() -> tuple[dict[str, np.ndarray], tuple[tuple[int, np.ndarray], ...]]:
    """(帯→記号の見本, (数字, 見本)の並び)。大きさの合わないファイルは使わない。"""
    tiers: dict[str, np.ndarray] = {}
    for tier, name in TIER_FILE_NAMES.items():
        image = _read_gray(TEMPLATE_DIR / f"tier_{name}.png")
        if image is not None and (image.shape[1], image.shape[0]) == ICON_SIZE:
            tiers[tier] = image.astype(np.float32)
    digits: list[tuple[int, np.ndarray]] = []
    for path in sorted(TEMPLATE_DIR.glob("digit_*.png")):
        parts = path.stem.split("_")
        if len(parts) != 3 or not parts[1].isdigit() or len(parts[1]) != 1:
            continue
        digit = int(parts[1])
        image = _read_gray(path)
        if image is not None and image.shape == (DIGIT_HEIGHT, DIGIT_WIDTHS[digit]):
            digits.append((digit, image.astype(np.float32)))
    return tiers, tuple(digits)


def available_digits() -> set[int]:
    """見本のある数字(1桁)。"""
    _tiers, digits = _load_templates()
    return {digit for digit, _image in digits}


def _best_score(patch: np.ndarray, template: np.ndarray) -> float:
    """見本をずらしながら取った正規化相関の最大値。模様の無い(ほぼ単色の)切り出しは0。"""
    if float(patch.std()) < 1.0:
        return 0.0
    result = cv2.matchTemplate(patch, template, cv2.TM_CCOEFF_NORMED)
    score = float(result.max())
    # 見本を重ねた範囲が単色だと分母が0になり、inf/nanが返ることがある
    return score if np.isfinite(score) else 0.0


def match_digit(cell: np.ndarray, width: int) -> tuple[Optional[int], float, float]:
    """桁1つ分の切り出しに一番近い数字と、その一致度・2番目に近い別の数字との差。"""
    _tiers, digits = _load_templates()
    best: dict[int, float] = {}
    for digit, template in digits:
        if template.shape[1] != width:
            continue
        score = _best_score(cell, template)
        if score > best.get(digit, -1.0):
            best[digit] = score
    if not best:
        return None, 0.0, 0.0
    ranked = sorted(best.items(), key=lambda item: item[1], reverse=True)
    digit, score = ranked[0]
    margin = score - ranked[1][1] if len(ranked) > 1 else score
    return digit, score, margin


def read_number(patch: np.ndarray) -> tuple[Optional[int], float, float]:
    """数字のまわりの切り出しから(数, 一致度, 2番目との差)を読む。

    一致度・差は桁ごとの値のうち低い方。桁の並びが決まらない・どれかの桁が
    `VALUE_SCORE_MIN`に届かない場合、数はNone。
    """
    widths, layout_score, origin = find_layout(patch)
    if widths is None or layout_score < LAYOUT_SCORE_MIN:
        return None, 0.0, 0.0
    text = ""
    value_score = 1.0
    value_margin = 1.0
    for cell in layout_cells(widths):
        crop = cell_patch(patch, origin, cell)
        if crop is None:
            return None, 0.0, 0.0
        digit, score, margin = match_digit(crop, cell[1])
        value_score = min(value_score, score)
        value_margin = min(value_margin, margin)
        if digit is None:
            return None, 0.0, 0.0
        text += str(digit)
    if value_score < VALUE_SCORE_MIN:
        return None, value_score, value_margin
    return int(text), value_score, value_margin


def read_slot(gray: np.ndarray, slot: tuple[float, float, float]) -> TemplateSlotReading:
    """1スロット分を読む。grayはフレーム全体のグレースケール画像。"""
    tiers, _digits = _load_templates()

    icon = icon_patch(gray, slot)
    tier: Optional[str] = None
    tier_score = 0.0
    for name, template in tiers.items():
        score = _best_score(icon, template)
        if score > tier_score:
            tier, tier_score = name, score
    if tier is None or tier_score < TIER_SCORE_MIN:
        return TemplateSlotReading(None, None, tier_score, 0.0, 0.0)

    value, value_score, value_margin = read_number(number_patch(gray, slot))
    low, high = TIER_VALUE_RANGES[tier]
    if value is not None and not (low <= value <= high):
        value = None
    return TemplateSlotReading(tier, value, tier_score, value_score, value_margin)


def read_vs_screen_ranks_by_template(
    frame: np.ndarray,
) -> tuple[list[TemplateSlotReading], list[TemplateSlotReading]]:
    """両チーム4人分ずつを読む。戻り値は(自チーム, 相手チーム)、各スロット0(手前)〜3(奥)の順。"""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    mine = [read_slot(gray, tuple(slot)) for slot in MINE_SLOTS]
    opponent = [read_slot(gray, tuple(slot)) for slot in OPPONENT_SLOTS]
    return mine, opponent
