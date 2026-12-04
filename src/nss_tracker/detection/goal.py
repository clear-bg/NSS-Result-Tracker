"""ゴール演出(得点・アシスト)の検知。

「ゴール!」の斜めバナーはチームカラーに依存する(banner.pyの勝敗バナーとは
異なり、青チーム得点時は青系、赤チーム得点時はピンク系)。閾値は
scripts/inspect_goal_colors.py でfixtures/screenshotsの該当・非該当状態を
実測して決定した。

得点者・アシスト名はOCRで読み取る。rank_ocr.pyで使っているEasyOCRは
このゲーム特有の縁取り太字フォントに対して信頼度0.00〜0.16程度でまともに
読めないことを確認済み。PaddleOCR(lang="japan")に切り替えたところ、
同じ画像でほぼ全て信頼度0.90以上で正しく読み取れた。そのため名前OCRは
PaddleOCRを使う(rank_ocr.pyの数字読み取りは既存どおりEasyOCRのまま)。

名前パネルは画面下部に上から「ゴール」ラベル→得点者名→「アシスト」ラベル→
アシスト者名、という4行の固定グリッドで構成される(Issue #141)。以前は
4行全体を1つの広いROI(NAME_PANEL_ROI)でまとめてOCRし、検出された行の
並び順(「アシスト」という文字列が出てくるまでは得点者ブロック、以降は
アシストブロック)から役割を推測していたが、行ごとに個別のROIへ分割し、
各ラベル行が実際に何と書かれているかを読んで役割を判定する方式に変更した
(GOAL_LABEL_ROI/ASSIST_LABEL_ROI参照)。

アシスト無しの単独ゴールの場合、「ゴール」ラベル+得点者名の組がアシスト側の
本来の位置(3行目・4行目)にそのままずれて表示される(2行目までに詰まる
のではなく、本来アシスト用の位置を使う)。この場合ASSIST_LABEL_ROIには
「アシスト」ではなく「ゴール」が表示される。read_scorer_name()は
GOAL_LABEL_ROI・ASSIST_LABEL_ROIの両方を確認し、実際にどちらに「ゴール」が
読めたかで得点者名の位置を判定するため、位置がずれても正しく対応できる。
この単独ゴール(アシスト無し・オウンゴールでもない)のケースは、Issue #153で
収集した参照fixture(fixtures/screenshots/83_goal_without_assist_blue_hdr_off.png)
で実データ検証済み。

オウンゴールは上記4行のグリッドとは別に「オウンゴール」という単独ラベルのみが
表示され、得点者名は表示されない(実データで確認済み、
fixtures/screenshots/75_goal_blue_owngoal_hdr_off.png参照)。そのため
read_scorer_name()・read_assist_name()はオウンゴールの場合常にNoneを返す。

Issue #186: is_goal_event()は画面上部の色のみを見る軽量な候補判定のため、
青空・スタジアムのミント/ティール色天蓋(banner.py/league_change.pyで既知の
Issue #67/#159/#150と同系統の背景)がBANNER_ROI_LEFT/RIGHTに写り込むと、
本物の青ゴールバナーと誤って区別できずTrueを返すことが広域監査で判明した
(本物の青ゴールバナーとHSVが実測で重複しており、色閾値のみでの安全な
分離は不可と判明済み)。対応として、得点者名パネルの各ラベル行
(「ゴール」「アシスト」「オウンゴール」)が固定語彙でOCRの信頼性が高い点に
着目し(プレイヤー名のような自由文字列とは異なり、既知の誤読パターンのみを
許容する厳密一致で判定できる。得点者・アシスト名自体は毎回変わるため
確認材料には使えない)、confirm_goal_text()を追加した。detection.match_end の
is_match_end_screen()→confirm_match_end_text()と同じ2段構成で、
state/match_state.pyがis_goal_event()の候補判定がgoal_confirm_frames回連続した
タイミングで1回だけconfirm_goal_text()を呼び、実際にラベル文字が読み取れた
場合のみゴールとして確定する(state/match_state.pyのモジュールdocstring参照)。
"""

from functools import lru_cache
from typing import Optional

import cv2
import numpy as np

from nss_tracker.detection_config import get_detection_value

# 「ゴール!」バナーの完全に単色の領域を左右2箇所実測した(Issue #141)。
# 従来の単一ROI(100, 280, 400, 350)はバナーの斜め境界にわずかにかかっており、
# フレームによっては背景色(芝生等)が混ざった状態で色閾値が調整されていた
# ことが判明したため、境界・文字・キャラクターを避けた領域に差し替えた。
# 左右をまとめて1つの大きなサンプルとして平均を取る(is_goal_event()参照)。
# 右側は文字・キャラクター・HUD要素に一切かからず完全に単色。左側も境界は
# 避けているが、フレームによってはプレイヤーキャラクターが横切り一時的に
# 単色でなくなる箇所がある(視点・タイミングによる変動)ため、これを見込んだ
# 上でのマージン設定で進める方針(ユーザーとの相談で決定)
BANNER_ROI_LEFT = get_detection_value("goal", "BANNER_ROI_LEFT", (100, 305, 650, 415))
BANNER_ROI_RIGHT = get_detection_value("goal", "BANNER_ROI_RIGHT", (1300, 305, 1850, 415))

# 実測(fixtures/screenshots/75_goal_blue_owngoal_hdr_off.png、BANNER_ROI_LEFT/RIGHT
# 左右合算): 青チーム得点 H≈96-105(平均98.8)。既存のBLUE_HUE_RANGEに収まって
# いるため変更不要
BLUE_HUE_RANGE = get_detection_value("goal", "BLUE_HUE_RANGE", (83, 100))
# 実測(fixtures/screenshots/74_goal_with_assist_red_hdr_off.png、左右合算):
# 赤チーム得点 H≈158-166(平均161.1)。従来のRED_HUE_RANGE=(130, 155)から
# 外れていたため再較正した。HDR無効化後の赤チームgoal fixtureが現時点で
# この1件のみのため単一サンプルでのマージン設定(feedback:
# 色閾値は範囲+マージンで、の方針どおり複数fixtureが増え次第再確認すること)
RED_HUE_RANGE = get_detection_value("goal", "RED_HUE_RANGE", (150, 172))
SAT_MIN = get_detection_value("goal", "SAT_MIN", 100)
VAL_MIN = get_detection_value("goal", "VAL_MIN", 190)

# 得点者名パネルの4行グリッド(Issue #141、実測)
GOAL_LABEL_ROI = get_detection_value("goal", "GOAL_LABEL_ROI", (915, 751, 1009, 787))
SCORER_NAME_ROI = get_detection_value("goal", "SCORER_NAME_ROI", (842, 835, 1145, 878))
ASSIST_LABEL_ROI = get_detection_value("goal", "ASSIST_LABEL_ROI", (900, 900, 1020, 938))
ASSIST_NAME_ROI = get_detection_value("goal", "ASSIST_NAME_ROI", (842, 986, 1145, 1028))
# オウンゴールは上記4行とは別の単独ラベル(実測)
OWN_GOAL_LABEL_ROI = get_detection_value("goal", "OWN_GOAL_LABEL_ROI", (845, 957, 1073, 1004))

# 各ラベルROIは該当のラベル文字以外が写り込まない領域まで絞ってあるため
# (Issue #141)、既知の誤読パターンだけを許容する厳密一致で十分。
# OCRが「ゴール」を「コール」等に誤読することがあるため、既知のバリエーションは
# 許容する(_ASSIST_LABEL_VARIANTS/_OWN_GOAL_LABEL_VARIANTSは今のところ既知の
# 誤読例が無いため厳密一致のみ。新たな誤読パターンが判明次第ここに追加する)
_GOAL_LABEL_VARIANTS = {"ゴール", "コール"}
_ASSIST_LABEL_VARIANTS = {"アシスト"}
_OWN_GOAL_LABEL_VARIANTS = {"オウンゴール"}


def goal_banner_hsv(
    frame: np.ndarray,
    roi_left: tuple[int, int, int, int] = BANNER_ROI_LEFT,
    roi_right: tuple[int, int, int, int] = BANNER_ROI_RIGHT,
) -> tuple[float, float, float]:
    """is_goal_event()が判定に使う、左右2領域を合わせたHSVの平均値を返す。

    Issue #502: ゴールの見逃しを調べるためのDEBUGログ(state/match_state.py)でも使う。
    """
    x1, y1, x2, y2 = roi_left
    crop_left = frame[y1:y2, x1:x2]
    x1, y1, x2, y2 = roi_right
    crop_right = frame[y1:y2, x1:x2]
    combined = np.concatenate([crop_left.reshape(-1, 3), crop_right.reshape(-1, 3)], axis=0)
    if combined.size == 0:
        # ROIがフレームの外(1920x1080より小さいフレーム)の場合。DEBUGログ用の計測で
        # 検知ループを止めないよう、帯ではない値を返す
        return 0.0, 0.0, 0.0
    hsv = cv2.cvtColor(combined.reshape(1, -1, 3), cv2.COLOR_BGR2HSV).reshape(-1, 3)
    h, s, v = hsv.mean(axis=0)
    return float(h), float(s), float(v)


def is_goal_event(
    frame: np.ndarray,
    roi_left: tuple[int, int, int, int] = BANNER_ROI_LEFT,
    roi_right: tuple[int, int, int, int] = BANNER_ROI_RIGHT,
) -> bool:
    """「ゴール!」バナーが表示されているかを判定する(色ベース、チームカラー問わず)。

    左右2箇所(バナーの斜め境界・文字・キャラクターを避けた完全に単色の領域)を
    まとめて1つのサンプルとして平均を取る(Issue #141)。
    """
    h, s, v = goal_banner_hsv(frame, roi_left, roi_right)
    if s < SAT_MIN or v < VAL_MIN:
        return False
    return (BLUE_HUE_RANGE[0] <= h <= BLUE_HUE_RANGE[1]) or (RED_HUE_RANGE[0] <= h <= RED_HUE_RANGE[1])


@lru_cache(maxsize=1)
def _get_name_reader():
    from paddleocr import PaddleOCR

    return PaddleOCR(
        lang="japan",
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        enable_mkldnn=False,
    )


def _read_panel_boxes(frame: np.ndarray, roi: tuple[int, int, int, int]) -> list[tuple[float, float, float, str, float]]:
    """roiの領域をOCRし、検出した文字列ごとに(左端x, 上端y, 下端y, 文字列, 信頼度)を返す。"""
    x1, y1, x2, y2 = roi
    crop = frame[y1:y2, x1:x2]
    results = _get_name_reader().predict(crop)

    boxes: list[tuple[float, float, float, str, float]] = []
    for result in results:
        texts = result.get("rec_texts", [])
        scores = result.get("rec_scores", [])
        rec_boxes = result.get("rec_boxes", [])
        for text, score, box in zip(texts, scores, rec_boxes):
            boxes.append((float(box[0]), float(box[1]), float(box[3]), text, float(score)))
    return boxes


def _read_panel_lines(frame: np.ndarray, roi: tuple[int, int, int, int]) -> list[tuple[float, str, float]]:
    lines = [(top, text, score) for _left, top, _bottom, text, score in _read_panel_boxes(frame, roi)]
    lines.sort(key=lambda line: line[0])
    return lines


def _label_matches(frame: np.ndarray, roi: tuple[int, int, int, int], variants: set[str]) -> bool:
    """roiの領域に、variantsのいずれかに一致する文字列が読み取れるかを判定する。"""
    return any(text in variants for _y, text, _score in _read_panel_lines(frame, roi))


def _join_name_boxes(boxes: list[tuple[float, float, float, str, float]]) -> Optional[tuple[str, float]]:
    """OCRの検出結果から、最も下の行の文字列を左から順につなげて1つの名前にする(Issue #527)。

    名前の途中に空白がある場合(「姓 名」等)、OCRは空白の前後を別々の文字列として
    検出する。以前は最後の1つしか返していなかったため、片方の語しか記録されなかった。
    上下方向の範囲が重なる文字列を同じ行とみなし、空白1つでつなげる。信頼度は
    つなげた文字列の最小値(一番自信の無い部分に合わせる)。

    複数行検出された場合に最も下の行を採用するのは以前と同じ(名前の上に称号の
    一部が写り込むことがあるため)。
    """
    boxes = [box for box in boxes if box[3].strip()]
    if not boxes:
        return None
    lines: list[list[tuple[float, float, float, str, float]]] = []
    for box in sorted(boxes, key=lambda b: (b[1] + b[2]) / 2):
        center = (box[1] + box[2]) / 2
        if lines and min(b[1] for b in lines[-1]) <= center <= max(b[2] for b in lines[-1]):
            lines[-1].append(box)
        else:
            lines.append([box])
    last = sorted(lines[-1], key=lambda b: b[0])
    return " ".join(b[3].strip() for b in last), min(b[4] for b in last)


def _read_name(frame: np.ndarray, roi: tuple[int, int, int, int]) -> Optional[tuple[str, float]]:
    """roiの領域からプレイヤー名を読み取る。

    プレイヤー名は任意の文字列のため、ラベルのような既知バリエーションでの
    吸収はせず、OCR結果をそのまま返す(複数行検出された場合は最後の行を採用し、
    同じ行の文字列は左から順につなげる。_join_name_boxes参照)。
    """
    return _join_name_boxes(_read_panel_boxes(frame, roi))


def read_scorer_name(frame: np.ndarray) -> Optional[tuple[str, float]]:
    """得点者名をOCRで読み取る。

    パネルが表示されていない場合、またはオウンゴールで得点者名自体が
    表示されない場合はNoneを返す。戻り値は(名前, OCRの信頼度スコア)のタプル
    (Issue #71: 誤読診断のため信頼度も返す)。
    """
    if _label_matches(frame, GOAL_LABEL_ROI, _GOAL_LABEL_VARIANTS):
        return _read_name(frame, SCORER_NAME_ROI)
    if _label_matches(frame, ASSIST_LABEL_ROI, _GOAL_LABEL_VARIANTS):
        # 単独ゴール(アシスト無し)で「ゴール」行がアシスト側の位置にずれる
        # ケース(モジュールdocstring参照)
        return _read_name(frame, ASSIST_NAME_ROI)
    return None


def read_assist_name(frame: np.ndarray) -> Optional[tuple[str, float]]:
    """アシスト者名をOCRで読み取る。アシストが無い場合はNoneを返す。

    戻り値は(名前, OCRの信頼度スコア)のタプル(Issue #71: 誤読診断のため信頼度も返す)。
    """
    if _label_matches(frame, ASSIST_LABEL_ROI, _ASSIST_LABEL_VARIANTS):
        return _read_name(frame, ASSIST_NAME_ROI)
    return None


def is_own_goal_event(frame: np.ndarray, roi: tuple[int, int, int, int] = OWN_GOAL_LABEL_ROI) -> bool:
    """「オウンゴール」ラベルが表示されているかを判定する(Issue #141)。

    オウンゴールは得点者名が表示されないため、read_scorer_name()・
    read_assist_name()はどちらもNoneを返す(それ単独で正しく空扱いになる)。
    この関数は「ゴール自体は検知したが名前が無い」ことの理由がオウンゴールで
    あることを区別したい呼び出し元向けの補助。試合単位でオウンゴールをどう
    扱うか(MatchResult・DBスキーマへの反映方法)は未着手・要相談のため、
    state/match_state.py側でこの関数を直接使った記録方針の分岐はまだ無い
    (Issue #186対応のconfirm_goal_text()からは、ゴール自体が本物かどうかの
    判定材料の1つとして間接的に使われる)。
    """
    return _label_matches(frame, roi, _OWN_GOAL_LABEL_VARIANTS)


def confirm_goal_text(frame: np.ndarray) -> bool:
    """得点者名パネルのラベル文字をOCRで読み取り、実際に本物のゴールシーンか確認する。

    is_goal_event()は色ベースの候補判定のため、青空・スタジアム天蓋の映り込み
    (Issue #186)等でも誤ってTrueを返しうる。得点者・アシスト名自体は毎回
    変わる自由文字列でOCRの信頼性を判定材料にできないが、各ラベル行
    (「ゴール」「アシスト」「オウンゴール」)は固定語彙で読み取り精度が高いため、
    このいずれかが実際に読み取れた場合のみ本物のゴールシーンとして確認する
    (detection.match_end.confirm_match_end_text()と同じ2段構成の考え方。
    モジュールdocstring参照)。呼び出し側は、is_goal_event()の候補判定が
    一定時間連続したタイミングで1回だけこの関数を呼ぶこと
    (state/match_state.py参照)。
    """
    return (
        _label_matches(frame, GOAL_LABEL_ROI, _GOAL_LABEL_VARIANTS)
        or _label_matches(frame, ASSIST_LABEL_ROI, _GOAL_LABEL_VARIANTS)
        or is_own_goal_event(frame)
    )
