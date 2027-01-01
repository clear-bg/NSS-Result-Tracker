"""VS画面のランクバッジ(Issue #588)の見本を作る。

正解のランクが分かっている画像から、記号(∞/S/A)と数字(0〜9)を切り出して
`src/nss_tracker/detection/vs_rank_templates/`に保存する。切り出し方は
`detection/vs_rank_template.py`の読み取りと同じ(スロットごとの位置と倍率で揃える)。

画像は2種類渡せる。どちらも正解は人が目で確かめた値を書くこと(読み取り結果を
そのまま写さない)。

1. VS画面全体のスクリーンショット(1920x1080)。8人分の正解を、自チームの手前から奥、
   相手チームの手前から奥の順にカンマ区切りで書く。表記は inf39 / S8 / A23、
   バッジが無い・使わないスロットは none

    uv run python scripts/build_vs_rank_templates.py \
        --frame fixtures/screenshots/82_matching_with_rank_4v3_hdr_off.png inf39,S8,inf9,inf34,S1,inf41,inf33,none

2. 1スロット分の切り出し画像を入れたフォルダ。並走中に読み取りが食い違ったとき
   `clips/vs_rank_mismatch/`に残る画像(`..._{m0〜m3|o0〜o3}_ocr-..._tpl-....png`)を、
   目で確かめたうえで末尾を`_label-{正解}.png`に変えて別のフォルダへ移したもの

    uv run python scripts/build_vs_rank_templates.py --frame ... --crops fixtures/vs_rank_samples

既存の見本はすべて消してから作り直すため、これまで使った画像も毎回一緒に渡す。

見本は数字・記号だけの小さな画像で、プレイヤー名等は写らないためgitで管理する
(元の画像はfixtures/と同じ理由でコミットしない)。
"""

import argparse
import re
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from nss_tracker.detection.vs_rank import SlotRank  # noqa: E402
from nss_tracker.detection.vs_rank_template import (  # noqa: E402
    CELL_MARGIN,
    DIGIT_WIDTHS,
    ICON_SIZE,
    LAYOUT_SCORE_MIN,
    MINE_SLOTS,
    OPPONENT_SLOTS,
    SEARCH_MARGIN,
    TEMPLATE_DIR,
    TIER_FILE_NAMES,
    cell_patch,
    icon_patch,
    layout_cells,
    locate_layout,
    number_patch,
    parse_label,
    slot_region,
)

_SLOTS = {f"m{i}": tuple(slot) for i, slot in enumerate(MINE_SLOTS)}
_SLOTS.update({f"o{i}": tuple(slot) for i, slot in enumerate(OPPONENT_SLOTS)})
_SLOT_ORDER = [f"m{i}" for i in range(4)] + [f"o{i}" for i in range(4)]
_CROP_NAME = re.compile(r"_(?P<slot>[mo][0-3])_.*_label-(?P<label>[A-Za-z0-9]+)\.png$")


def _read_image(path: Path) -> np.ndarray | None:
    data = np.fromfile(str(path), dtype=np.uint8)
    return cv2.imdecode(data, cv2.IMREAD_GRAYSCALE) if data.size else None


def _stretch(patch: np.ndarray) -> np.ndarray:
    """暗い所を0・明るい所を1に揃える。"""
    low, high = np.percentile(patch, (2, 98))
    if high - low < 1:
        return np.zeros_like(patch)
    return np.clip((patch - low) / (high - low), 0.0, 1.0)


def _split_digits(patch: np.ndarray, text: str) -> list[np.ndarray] | None:
    """数字のまわりの切り出しから、1桁ずつ(高さDIGIT_HEIGHT、幅はDIGIT_WIDTHS)を取り出す。

    位置は読み取りと同じく、正解の桁の並びの型が一番合う所にする。
    """
    widths = tuple(DIGIT_WIDTHS[int(char)] for char in text)
    score, origin = locate_layout(patch, widths)
    if score < LAYOUT_SCORE_MIN:
        return None
    digits = []
    for cell in layout_cells(widths):
        crop = cell_patch(patch, origin, cell)
        if crop is None:
            return None
        digits.append(_stretch(crop[CELL_MARGIN:-CELL_MARGIN, CELL_MARGIN:-CELL_MARGIN]))
    return digits


def _aligned_icon(patch: np.ndarray, reference: np.ndarray | None) -> np.ndarray:
    """記号の切り出し(探索用の広い範囲)から、見本の大きさの部分を取り出す。

    2枚目以降は最初の1枚に一番よく重なる位置で切る(フレームごとに1px程度ずれるため)。
    """
    width, height = ICON_SIZE
    if reference is None:
        x = y = SEARCH_MARGIN
    else:
        result = cv2.matchTemplate(patch, reference.astype(np.float32), cv2.TM_CCOEFF_NORMED)
        _min, _max, _min_loc, (x, y) = cv2.minMaxLoc(result)
    return _stretch(patch[y : y + height, x : x + width])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--frame", nargs=2, action="append", default=[], metavar=("IMAGE", "LABELS"))
    parser.add_argument("--crops", type=Path, action="append", default=[], help="切り出し画像のフォルダ")
    args = parser.parse_args()

    # (説明, グレースケールのフレーム, スロット, 正解)
    samples: list[tuple[str, np.ndarray, tuple[float, float, float], SlotRank]] = []
    for image_path, labels in args.frame:
        gray = _read_image(Path(image_path))
        if gray is None or gray.shape != (1080, 1920):
            print(f"1920x1080の画像として読み込めません: {image_path}")
            return 1
        parts = labels.split(",")
        if len(parts) != 8:
            print(f"正解は8人分をカンマ区切りで書いてください: {labels}")
            return 1
        for slot_name, label in zip(_SLOT_ORDER, parts):
            rank = parse_label(label)
            if rank is None:
                print(f"正解の表記を読めません: {label}")
                return 1
            samples.append((f"{Path(image_path).name} {slot_name}", gray, _SLOTS[slot_name], rank))
    for folder in args.crops:
        for path in sorted(folder.glob("*.png")):
            match = _CROP_NAME.search(path.name)
            if match is None:
                continue
            rank = parse_label(match.group("label"))
            crop = _read_image(path)
            slot = _SLOTS[match.group("slot")]
            x1, y1, x2, y2 = slot_region(slot)
            if rank is None or crop is None or crop.shape != (y2 - y1, x2 - x1):
                print(f"切り出し画像を使えません(正解の表記か大きさが違います): {path}")
                return 1
            gray = np.zeros((1080, 1920), dtype=np.uint8)
            gray[y1:y2, x1:x2] = crop
            samples.append((path.name, gray, slot, rank))

    icons: dict[str, list[np.ndarray]] = {}
    digits: dict[int, list[np.ndarray]] = {}
    for description, gray, slot, rank in samples:
        if rank.tier is None:
            continue
        references = icons.setdefault(rank.tier, [])
        references.append(_aligned_icon(icon_patch(gray, slot), references[0] if references else None))
        if rank.value is None:
            continue
        text = str(rank.value)
        parts = _split_digits(number_patch(gray, slot), text)
        if parts is None:
            print(f"数字の位置を決められません: {description}")
            return 1
        for char, part in zip(text, parts):
            digits.setdefault(int(char), []).append(part)

    TEMPLATE_DIR.mkdir(parents=True, exist_ok=True)
    for old in TEMPLATE_DIR.glob("*.png"):
        old.unlink()
    for tier, images in icons.items():
        mean = np.mean(images, axis=0)
        cv2.imwrite(str(TEMPLATE_DIR / f"tier_{TIER_FILE_NAMES[tier]}.png"), np.round(mean * 255).astype(np.uint8))
    for digit, images in digits.items():
        for index, image in enumerate(images, start=1):
            cv2.imwrite(str(TEMPLATE_DIR / f"digit_{digit}_{index:02d}.png"), np.round(image * 255).astype(np.uint8))

    print(f"見本を保存しました: {TEMPLATE_DIR}")
    print("記号ごとの枚数:", {TIER_FILE_NAMES[tier]: len(images) for tier, images in sorted(icons.items())})
    print("数字ごとの枚数:", {digit: len(images) for digit, images in sorted(digits.items())})
    missing = sorted(set(range(10)) - set(digits))
    if missing:
        print(f"見本の無い数字: {missing}(これらを含む数は読めません)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
