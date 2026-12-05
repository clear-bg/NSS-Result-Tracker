"""VS画面の8人の名前タグの読み取りROIを確認する診断スクリプト
(fixtures/ocr_debug/vs_name/、Issue #529、自動テストではない)。

名前の読み取りは専用部屋(大会の部屋を含む)のときだけ行うため、ランクバッジの
ROI(vs_rank/)とはフォルダを分けている。ROIの値は#520の検証で使った値(detection/vs_name.py)。
名前タグの横位置はランクバッジの有無で約40pxずれるため、バッジあり・なしの
両方と、タグ右端の小さなアイコンを含む広めの範囲にしてある。称号の行は含めない。

下のROI変数を書き換えてこのスクリプトを直接実行すれば
(`uv run python scripts/generate_ocr_debug_images/vs_name.py`)、変更後の枠で
`*_annotated.png`・`roi_mask.png`・`README.md`を再生成できる。
スロット0が画面手前(自チーム側は自分自身)、スロット3が最も奥。
"""

from common import (
    Category,
    OUTPUT_ROOT,
    draw_categories,
    draw_categories_mask,
    load_fixture,
    roi_table_markdown,
    write_annotated,
    write_mask,
)

from nss_tracker.detection.vs_name import MINE_NAME_ROIS as _MINE_NAME_ROIS
from nss_tracker.detection.vs_name import OPPONENT_NAME_ROIS as _OPPONENT_NAME_ROIS

# ROI変数(x1, y1, x2, y2)— ここを書き換えてこのスクリプトを実行する
# (デフォルトはdetection/vs_name.pyの現在値と同じ)
MINE_NAME_ROIS = _MINE_NAME_ROIS
OPPONENT_NAME_ROIS = _OPPONENT_NAME_ROIS

# annotated画像を生成する対象fixture(fixtures/screenshots/配下)。
# ランクバッジなし(専用部屋と同じ見え方)とバッジありの両方で位置を確かめる
SOURCE_FILENAMES = [
    "72_matching_hdr_off_1.png",
    "73_matching_hdr_off_2.png",
    "87_matching_hdr_off_3.png",
    "82_matching_with_rank_4v3_hdr_off.png",
    "86_matching_with_rank_4v4_hdr_off.png",
]


def main() -> None:
    output_dir = OUTPUT_ROOT / "vs_name"
    print("vs_name:")

    categories = [
        Category("mine_name (MINE_NAME_ROIS)", "OCR", (0, 140, 255), list(MINE_NAME_ROIS)),
        Category("opponent_name (OPPONENT_NAME_ROIS)", "OCR", (255, 0, 200), list(OPPONENT_NAME_ROIS)),
    ]

    image = None
    for source in SOURCE_FILENAMES:
        image = load_fixture(source)
        write_annotated(output_dir, source, draw_categories(image, categories))
    write_mask(output_dir, "roi_mask", draw_categories_mask(image.shape[:2], categories))

    readme = output_dir / "README.md"
    readme.write_text(
        f"""# VS画面の名前タグのROI(Issue #529)

VS画面で8人分の名前を読み、試合ごとの出場者を記録するためのROI。
**専用部屋(大会の部屋を含む)のときだけ読む**ため、ランクバッジのROI
(`vs_rank/`)とはフォルダを分けている。

- **mine_name (MINE_NAME_ROIS)** — 自チームの名前タグの名前部分(称号の行は含めない)
- **opponent_name (OPPONENT_NAME_ROIS)** — 相手チームの名前タグの名前部分

スロット0が画面手前(自チーム側は自分自身)、スロット3が最も奥。画像内の枠の中の
小さい数字(0〜3)がスロット番号に対応する。

名前タグの横位置はランクバッジの有無で約40pxずれるため、バッジあり・なしの
両方と、タグ右端の小さなアイコンを含む広めの範囲にしている(#520の検証で使った値)。
縦位置は人数が欠けても変わらない(4対3では一番奥のタグが無いだけ)。

{roi_table_markdown(categories)}

- `72`/`73`/`87`: ランクバッジなし(専用部屋と同じ見え方)
- `82`/`86`: ランクバッジあり(野良。名前は読まないが、タグの位置のずれを確かめる用)

`roi_mask.png`はROI枠のみを描画し、それ以外は透過にした画像。手元の任意の画像
(専用部屋の配信のスクリーンショット等)に重ねて位置を確認する用途に使う。
""",
        encoding="utf-8",
    )
    print(f"  wrote {readme.relative_to(OUTPUT_ROOT.parent.parent)}")


if __name__ == "__main__":
    main()
