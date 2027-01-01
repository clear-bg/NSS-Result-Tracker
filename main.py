"""アプリケーションのエントリーポイント。

capture(FfmpegFrameReader) → state(MatchStateMachine) → database(db)を
つなぎ、常時稼働する検知ループとして実行する。ログ設定もここで一箇所に
まとめる(CLAUDE.md記載のログ方針: コンソール+ファイルの両方に出力、
レベルは環境変数NSS_TRACKER_LOG_LEVELで切り替え)。ログの
タイムスタンプはOSのタイムゾーン設定によらず常にJST表記で出力する
(DB側もtimeutil.now_jstで統一済み、本ファイルの_jst_converter参照)。

ログファイルはIssue #71対応でセッション(プロセス起動)ごとに分けている
(`logs/tracker_{起動時刻(JST)}.log`、_generate_log_file_path参照)。以前は
単一ファイルをサイズでローテーションする方式だったが、複数回に分けて
実プレイした際にセッション単位で見返しやすいよう変更した。

`uv run python main.py` で実行するとOBS Virtual Camera(dshow)からの
実キャプチャを試みる。OBS/Switchをまだ用意していない段階でも配線全体を
確認できるよう、`uv run python main.py --video path/to/file.mp4` を渡すと
fixtures/videos等の動画ファイルを入力に差し替えて同じループを試せる。

Issue #379: 起動直後はWebサーバー(`/admin`・`/rank-entry`)だけを起動し、
OBS Virtual Camera・OBS(obs-websocket)・YouTube連携への接続は`/admin`で
「確認完了」ボタンが押されるまで行わない(`nss_tracker.startup_gate`参照)。

Issue #485: Ctrl+Cに加えて`/admin`からも終了できる(`nss_tracker.shutdown_request`参照)。
どちらで終了しても同じ後始末(録画中クリップの破棄・`reader.stop()`・OCR用Executorの
停止・OBS/YouTube連携とWebサーバーの停止・配信セッションの終了)を通す。
"""

import argparse
import logging
import sqlite3
import sys
import time
import webbrowser
from concurrent.futures import ProcessPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import cv2
import numpy as np

from nss_tracker.capture.ffmpeg_capture import FfmpegFrameReader
from nss_tracker.config import (
    ConfigError,
    get_capture_device_name,
    get_capture_fps,
    get_capture_resolution,
    get_db_path,
    get_frame_read_timeout_seconds,
    get_goal_record_mode,
    get_log_level,
    get_obs_browser_source_names,
    get_obs_scene_between_matches,
    get_obs_scene_in_match,
    get_obs_scene_switching_enabled,
    get_obs_websocket_host,
    get_obs_websocket_password,
    get_obs_websocket_port,
    get_rank_delta_distribution_scope,
    get_rank_graph_match_limit,
    get_room_type,
    get_web_host,
    get_web_port,
    get_youtube_chat_dive_time_enabled,
)
from nss_tracker.database import db
from nss_tracker.database import arena_rooms as arena_room_db
from nss_tracker.database import goal_sides as goal_side_db
from nss_tracker.database import participants as participant_db
from nss_tracker.database.startup_backup import backup_on_startup
from nss_tracker.database import vs_screenshots as vs_screenshot_db
from nss_tracker.detection.motion import BlackoutWatcher, StabilityMonitor, is_full_blackout
from nss_tracker.detection.rank_ocr import (
    GAUGE_ROI_ENLARGED,
    RANK_ROI,
    _get_reader,
)
from nss_tracker.detection.vs_rank import _get_reader as _get_vs_rank_reader
from nss_tracker import detection_pause, live_match, match_activity, match_transition, private_room, shutdown_request, startup_gate
from nss_tracker import participants as participant_rules
from nss_tracker import vs_screenshots
from nss_tracker.obs_control import ObsSceneController
from nss_tracker.rank_entry_clips import (
    DEFAULT_CLIPS_DIR,
    GAUGE_CLIPS_DIR,
    GAUGE_SAMPLE_FPS,
    GAUGE_TARGET_WIDTH,
    RankEntryClipRecorder,
    _draw_gauge_ticks,
)
from nss_tracker.room_scenes import RoomSceneSync
from nss_tracker.state.vs_rank_shadow import DEFAULT_MISMATCH_DIR, VsRankTemplateShadow
from nss_tracker.state.match_state import (
    VS_SCREEN_LOCKOUT_SECONDS,
    MatchResult,
    MatchStateMachine,
    VsScreenEvent,
    _run_goal_ocr,
    _run_vs_screen_ocr,
)
from nss_tracker.timeutil import JST, now_jst
from nss_tracker.tournaments import registry as tournament_registry
from nss_tracker.virtual_camera_status import VirtualCameraMonitor
from nss_tracker.web.runner import start_web_server_thread
from nss_tracker.web.server import create_app
from nss_tracker.youtube_chat import DiveTimeWatcher

LOG_DIR = Path("logs")
# Issue #255: 実キャプチャ時のfpsは.envのCAPTURE_FPSを使う(get_capture_fps参照)。
# これは--video指定時、動画ファイルからのfps自動検出(_detect_fps)が失敗した
# 場合にのみ使うフォールバック値
DEFAULT_CAPTURE_FPS = 30.0
# Issue #383: watching状態(次の試合待ち)が長引く間、検知ループの処理速度に
# 異常が無いかを事後に追えるよう、一定間隔でframes_produced/frames_consumedを
# DEBUGログへ出すハートビートの間隔。tracking_rank状態は毎フレームDEBUGログ
# (ランクゲージ)が既にあるため対象外(_run()参照)
WATCHING_HEARTBEAT_INTERVAL_SECONDS = 5.0
# Issue #383: フレーム読み取り間隔(前回reader.read()が返ってから今回までの
# 経過時間)が「想定フレーム間隔(1/fps)のこの倍数」を超えたら、検知ループの
# 処理が一時的に詰まっていた可能性ありとしてDEBUGログを出す。frames_produced/
# frames_consumedのハートビート(5秒間隔)では均されてしまう短時間のスパイクを
# 直接捉える目的(_run()参照)
FRAME_READ_STALL_LOG_THRESHOLD_MULTIPLIER = 5.0

logger = logging.getLogger("nss_tracker")


_JST_OFFSET_SECONDS = JST.utcoffset(None).total_seconds()


def _jst_converter(secs: float) -> time.struct_time:
    """ログのタイムスタンプ変換を、OSのタイムゾーン設定に依存せず常にJSTにする。

    logging.Formatter.converterのデフォルト(time.localtime)はOS設定に従うため、
    OS側がJST以外の場合にログとDB(timeutil.now_jst参照、常にJST)の表記が
    ズレてしまう。gmtime基準にtimeutil.JSTのオフセット分ずらすことで、OS設定に
    よらず常にJSTのカレンダー時刻を計算する(zoneinfo等のタイムゾーンDBは不要)。
    """
    return time.gmtime(secs + _JST_OFFSET_SECONDS)


def _generate_log_file_path(now: Optional[datetime] = None) -> Path:
    """セッション(プロセス起動)ごとに固有のログファイルパスを生成する。

    Issue #71: 単一ファイルをサイズでローテーションする方式から、
    起動時刻(JST)をファイル名に埋め込んでセッションごとに分ける方式に変更した
    (複数回に分けて実プレイした際、ログをセッション単位で見返しやすくするため)。
    nowを省略した場合はJSTの現在時刻を使う(テスト用に注入できるようにしている)。
    """
    if now is None:
        now = datetime.now(JST)
    return LOG_DIR / f"tracker_{now.strftime('%Y%m%d_%H%M%S')}.log"


def _setup_logging() -> Path:
    level = get_log_level()

    LOG_DIR.mkdir(exist_ok=True)
    log_file = _generate_log_file_path()
    formatter = logging.Formatter("%(asctime)s JST [%(levelname)s] %(name)s: %(message)s")
    formatter.converter = _jst_converter

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)

    logger.handlers.clear()
    logger.setLevel(level)
    logger.addHandler(console_handler)
    logger.addHandler(file_handler)
    # 依存ライブラリ(torch等)がroot loggerに独自のhandlerを設定していることがあり、
    # propagateしたままだと同じメッセージが二重・三重に出力されてしまう
    logger.propagate = False
    return log_file


def _make_reader(
    video_path: Optional[Path], frame_observer: Optional[Callable[[np.ndarray], None]] = None
) -> FfmpegFrameReader:
    """フレームリーダーを組み立てる。

    Issue #398: frame_observerには、読み取りスレッド側で全フレームを見たい処理
    (BlackoutWatcher.observe)を渡す。read()は最新フレームしか返さないため、
    検知ループが重い処理で止まっている間に届いたフレームはここでしか観測できない。
    """
    if video_path is None:
        width, height = get_capture_resolution()
        return FfmpegFrameReader(
            device_name=get_capture_device_name(),
            width=width,
            height=height,
            frame_observer=frame_observer,
        )
    # -re: 動画をファイルの本来のfpsで(実時間と同じ速さで)読み込む。
    # 付けない場合ffmpegはデコードできる限り高速に全フレームを吐き出してしまい、
    # FfmpegFrameReaderの「追いつかない間の古いフレームは破棄する」設計と組み合わさると
    # 実際にはほとんどのフレームが読み飛ばされてしまい、実キャプチャの動作を再現できない
    return FfmpegFrameReader(input_args=["-re", "-i", str(video_path)], frame_observer=frame_observer)


def _detect_fps(video_path: Path) -> float:
    cap = cv2.VideoCapture(str(video_path))
    try:
        fps = cap.get(cv2.CAP_PROP_FPS)
    finally:
        cap.release()
    return fps if fps and fps > 0 else DEFAULT_CAPTURE_FPS


def _make_match_state_machine(fps: float) -> MatchStateMachine:
    """MatchStateMachineを構築する。

    Issue #388: デバウンス閾値はすべて実時間(秒)ベースになったため、以前
    ここで行っていたfpsに応じたフレーム数換算(round(fps * 秒数))は不要になった。
    fps引数は`StabilityMonitor`(ピクセル差分ベースで別の仕組み、Issue #388の
    対象外、state/match_state.pyのモジュールdocstring参照)の閾値換算にのみ
    引き続き使う。

    Issue #327: ゴール検知のOCR一式(_run_goal_ocr、PaddleOCR)用に、ここで
    ProcessPoolExecutorを明示的に渡す。MatchStateMachine側のデフォルト
    (ThreadPoolExecutor)はGILの制約でCPUバウンドなPaddleOCR推論の間メインループを
    道連れでブロックしてしまうため、本番実行では別プロセスで真に並列実行する必要が
    ある(state/match_state.pyのモジュールdocstring参照)。ワーカープロセスは
    `MatchStateMachine`のライフタイム(=アプリのセッション全体)を通じて使い回される
    ため、モデル読み込みのコールドスタートは実質的に最初の1回だけで済む。

    Issue #396: 帯番号の定期再チェック(#303のtier_recheck_executor)はGRACE中の
    帯番号OCRごと廃止した。

    Issue #397: 代わりにVS画面ランクOCR(旧バックグラウンドスレッド)と結果バナー
    確定時のランクバッジ読み取り(旧同期呼び出し)を同じ理由で別プロセスへ移したため、
    ここで渡すExecutorはrank_ocr_executor(この2つを共有)とgoal_ocr_executorの2つ。
    """
    rank_ocr_executor = ProcessPoolExecutor(max_workers=1)
    # Issue #397: ワーカープロセス側のOCRモデル読み込み(コールドスタート)を
    # 実際に必要になる前(=最初のVS画面確定)に前倒しで済ませておく
    # Issue #529: 名前タグの読み取り(専用部屋のみ)と同じOCRエンジンも読み込んでおく
    rank_ocr_executor.submit(_run_vs_screen_ocr, np.zeros((1080, 1920, 3), dtype=np.uint8), True)
    goal_ocr_executor = ProcessPoolExecutor(max_workers=1)
    # Issue #327: ワーカープロセス側のPaddleOCRモデル読み込み(コールドスタート、
    # 実測3.8〜7秒程度)を、実際に必要になる前に前倒しで済ませておく。結果は使わず
    # 投げっぱなしでよい(_warmup_ocr_engines()と同じ狙いだが、こちらは別プロセスで
    # 実行されるためメインプロセス側のフレーム取得を一切妨げない)
    goal_ocr_executor.submit(_run_goal_ocr, np.zeros((1080, 1920, 3), dtype=np.uint8))
    return MatchStateMachine(
        # Issue #67: 通常プレイ中の背景誤検知(実測1.3秒程度持続)がデバウンス(1秒)を
        # すり抜けて結果バナーの誤検知が発生したため、banner_confirm_secondsのみ2秒に延長。
        # Issue #76: 「試合終了」バナーを確認できていれば、Issue #67修正前と同じ1秒に
        # 短縮する(state/match_state.pyのモジュールdocstring参照)
        banner_confirm_seconds=2.0,
        banner_confirm_seconds_after_match_end=1.0,
        banner_absence_confirm_seconds=1.0,
        goal_confirm_seconds=1.0,
        vs_screen_confirm_seconds=1.0,
        vs_screen_lockout_seconds=VS_SCREEN_LOCKOUT_SECONDS,
        # Issue #588: VS画面ランクのテンプレート照合をPaddleOCRと並べて確かめる(記録には使わない)
        vs_rank_shadow=VsRankTemplateShadow(mismatch_dir=DEFAULT_MISMATCH_DIR),
        # Issue #190: このデバウンスは安全マージンとして機能しておらず(真偽の判定は
        # OCR文字一致confirm_match_end_textが担う)、「試合終了」バナーは実測最短
        # 7フレーム(60fps)程度しか綺麗に表示されないことがあるため、色候補判定を
        # 満たした最初のフレームで即OCR確認する(0.0秒=即時、state/match_state.py参照)
        match_end_confirm_seconds=0.0,
        demotion_label_confirm_seconds=1.0,
        rank_ocr_executor=rank_ocr_executor,
        goal_ocr_executor=goal_ocr_executor,
        league_change_grace_seconds=5.0,
        rank_recheck_interval_seconds=0.25,
        # Issue #224: 試合終了時のOBSシーン切替は、暗転を最初に検知してから一定時間後。
        # Issue #371: 起点が「試合終了」OCR確認へ前倒しになり、拾う暗転が暗転2から
        # 暗転1(実測で試合終了の7〜9秒後)へ変わったため、1秒→5秒に延長して
        # 体感の切替タイミングを従来どおり(試合終了の12〜14秒後)に保つ
        obs_switch_delay_after_blackout_seconds=5.0,
        rank_stability_monitor=StabilityMonitor(roi=RANK_ROI, stable_frames_required=round(fps * 0.5)),
    )


def _record_match_result(conn: sqlite3.Connection, session_id: Optional[int], result: MatchResult) -> int:
    match_id = db.save_match_result(conn, result, session_id=session_id)
    # Issue #306: rank_after/league_changedは手動入力が確定させるまでDBにはNULLの
    # ままのため、ここでのresult.rank_after/league_changedはあくまで自動検知(OCR)の
    # 参考値であることが分かるようにログの文言を変える(rank_after_ocr参照)
    logger.info(
        "%d試合目 試合結果を記録しました: id=%d result=%s rank_before=%s rank_after_ocr=%s(参考、正の値は手動入力待ち) "
        "goals=%d team_color=%s->%s",
        result.session_match_no,
        match_id,
        result.result,
        result.rank_before,
        result.rank_after,
        len(result.goals),
        result.mine_team_color,
        result.opponent_team_color,
    )
    # Issue #493: 専用部屋でゴール後の中央スコア表示を読めた試合は、そのスコアと
    # 「試合終了」を見ないまま中断した試合かどうかも出す
    if result.score is not None or result.interrupted:
        logger.info(
            "%d試合目 スコア: %s%s",
            result.session_match_no,
            f"{result.score[0]}-{result.score[1]}" if result.score is not None else "未読",
            "(「試合終了」を見ないまま中断した試合)" if result.interrupted else "",
        )
    # Issue #530: 専用部屋の試合は、許可リストに関わらずすべてのゴールを保存する
    # (部屋の得点ランキング・プレイヤーへの結び付けに使うため)
    room_row = conn.execute("SELECT room_type FROM matches WHERE id = ?", (match_id,)).fetchone()
    is_private = room_row is not None and room_row["room_type"] == "private"
    goal_ids: dict[int, int] = {}
    for goal in result.goals:
        goal_id = db.save_goal(
            conn,
            match_id,
            goal.scorer_name,
            goal.assist_name,
            goal.detected_at,
            is_own_goal=goal.is_own_goal,
            record_all=is_private,
        )
        if goal_id is not None:
            goal_ids[goal.seq] = goal_id
            # Issue #522: どちらの得点か(中央スコアの左右の動きから決めたもの)
            goal_side_db.set_detected_side(conn, goal_id, goal.scoring_side, goal.points)
            logger.info(
                "%d試合目 ゴールを記録しました: match_id=%d scorer=%s assist=%s 得点した側=%s",
                result.session_match_no,
                match_id,
                goal.scorer_name,
                goal.assist_name,
                goal.scoring_side or "不明",
            )

    if result.vs_mine_ranks or result.vs_opponent_ranks:
        db.save_vs_slot_ranks(conn, match_id, result.vs_mine_ranks, result.vs_opponent_ranks)
        # Issue #236: rankの移り変わりは「試合結果を記録しました」ログにも出ているが、
        # VS画面のランク(mine/opponent)とあわせて見比べやすいようこちらにも出す
        logger.info(
            "%d試合目 VS画面のランクを記録しました: match_id=%d mine=%s opponent=%s rank=%s->%s",
            result.session_match_no,
            match_id,
            result.vs_mine_ranks,
            result.vs_opponent_ranks,
            result.rank_before,
            result.rank_after,
        )
    else:
        logger.info(
            "%d試合目 VS画面を検知できなかったため、VSスロットランクは記録しません: match_id=%d",
            result.session_match_no,
            match_id,
        )
        # Issue #145: VS画面を見逃した試合が終わった際は、対戦相手ランク比較ウィジェットの
        # 表示を前の試合の値のまま残さず、none/noneにリセットする(db._recordの
        # モジュールdocstring参照)
        db.save_vs_rank_snapshot(conn, session_id, [], [], None, None, result.detected_at)

    if result.vs_mine_names or result.vs_opponent_names:
        _record_participants(conn, match_id, result)
    if is_private:
        _link_goals(conn, match_id, result)
        _apply_live_corrections(conn, match_id, result.session_match_no, goal_ids)
    for module in tournament_registry.MODULES:
        # Issue #522: 大会固有のコードの不具合で、試合の記録自体を止めない
        try:
            module.on_match_saved(conn, match_id)
        except Exception:
            logger.exception("大会固有の処理(%s)に失敗しました: match_id=%d", module.CODE, match_id)
    if result.vs_frame is not None:
        _store_vs_screenshot(conn, match_id, result)

    return match_id


def _store_vs_screenshot(conn: sqlite3.Connection, match_id: int, result: MatchResult) -> None:
    """Issue #525: 専用部屋のVS画面のフレームを、残す試合ならJPEGで保存して試合に紐付ける。

    大会本番の部屋は全試合、それ以外の部屋は部屋の最初の試合だけ残す。保存に失敗しても
    試合の記録には影響させない(WARNINGだけ出す)。
    """
    if not vs_screenshot_db.should_store(conn, match_id):
        return
    try:
        name = vs_screenshots.save(result.vs_frame, result.vs_detected_at or result.detected_at)
    except (OSError, ValueError) as exc:
        logger.warning("%d試合目 VS画面のスクリーンショットを保存できませんでした: %s", result.session_match_no, exc)
        return
    vs_screenshot_db.set_screenshot(conn, match_id, name)
    logger.info("%d試合目 VS画面のスクリーンショットを保存しました: match_id=%d %s", result.session_match_no, match_id, name)


def _record_participants(conn: sqlite3.Connection, match_id: int, result: MatchResult) -> None:
    """Issue #529: 専用部屋でVS画面の名前タグから読んだ名前を出場者として記録し、割り当てた人をログに出す。

    ランクを賭けた試合と判断されて野良として保存された試合では記録しない(知らない人の名前を
    残さないため。名前を読む時点では、専用部屋の設定のまま野良へ移ったことが分からない)。
    """
    row = conn.execute("SELECT room_type FROM matches WHERE id = ?", (match_id,)).fetchone()
    if row is None or row["room_type"] != "private":
        logger.info(
            "%d試合目 野良の試合として記録したため、VS画面の名前は記録しません: match_id=%d",
            result.session_match_no,
            match_id,
        )
        return
    assignments = participant_db.save_match_participants(conn, match_id, result.vs_mine_names, result.vs_opponent_names)
    player_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM players")}
    read_names = {"mine": result.vs_mine_names, "opponent": result.vs_opponent_names}

    def _describe(side: str) -> str:
        parts = []
        for assignment in assignments:
            if assignment.side != side:
                continue
            names = read_names[side]
            read = names[assignment.slot] if assignment.slot < len(names) else None
            if read is None:
                parts.append("-")
            elif assignment.player_id is None:
                parts.append(f"{read}→未確定")
            else:
                parts.append(f"{read}→{player_names.get(assignment.player_id, assignment.player_id)}")
        return "[" + ", ".join(parts) + "]"

    logger.info(
        "%d試合目 出場者を記録しました: match_id=%d mine=%s opponent=%s",
        result.session_match_no,
        match_id,
        _describe("mine"),
        _describe("opponent"),
    )


def _link_goals(conn: sqlite3.Connection, match_id: int, result: MatchResult) -> None:
    """Issue #530: 専用部屋の試合のゴールの得点者・アシスト者をプレイヤーに結び付け、ログに出す。"""
    participant_db.link_match_goals(conn, match_id)
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM players")}

    def _describe(read: Optional[str], player_id: Optional[int]) -> str:
        if not read:
            return "-"
        return f"{read}→{names.get(player_id, player_id)}" if player_id is not None else f"{read}→未確定"

    for goal in participant_db.fetch_match_goals(conn, match_id):
        logger.info(
            "%d試合目 ゴールを結び付けました: goal_id=%d scorer=%s assist=%s",
            result.session_match_no,
            goal["id"],
            _describe(goal["scorer_name"], goal["scorer_player_id"]),
            _describe(goal["assist_name"], goal["assist_player_id"]),
        )


def _apply_live_corrections(
    conn: sqlite3.Connection, match_id: int, match_no: Optional[int], goal_ids: dict[int, int]
) -> None:
    """Issue #522: 試合中に画面で直したゴール(live_match)を、保存したゴールへ反映する。

    goal_idsは検知したゴールの通し番号→保存したgoals.id。
    """
    live = live_match.get()
    if live is None or live.match_no != match_no:
        return
    for goal in live.goals:
        try:
            if goal.is_added:
                if goal.choice is not None:
                    goal_side_db.add_goal(conn, match_id, goal.choice, goal.detected_at)
            elif goal.seq not in goal_ids:
                continue
            elif goal.deleted:
                goal_side_db.delete_goal(conn, goal_ids[goal.seq])
            elif goal.choice is not None:
                goal_side_db.update_goal(conn, goal_ids[goal.seq], goal.choice)
        except ValueError as exc:
            logger.warning("試合中に直したゴールを反映できませんでした: match_id=%d %s", match_id, exc)


def _publish_live_match(conn: sqlite3.Connection, machine: MatchStateMachine) -> None:
    """Issue #522: 進行中の試合の内容を、大会のページ・OBSウィジェット用にlive_matchへ渡す。

    大会・アリーナ(Issue #570)の部屋を選んでいるときだけ(部屋がまだ無い場合は、どの部屋の
    ものか決められないため渡さない)。出場者・得点者は、保存時と同じ決め方でこの時点の仮の割り当てをする。
    """
    view = machine.live_view()
    selection = private_room.get_room_selection()
    if view is None or get_room_type() != "private" or selection is None or selection.room_id is None:
        live_match.clear()
        return
    started_at = view.vs_detected_at or now_jst()
    participants, candidates = participant_db.preview_match(
        conn, selection.room_id, view.mine_names, view.opponent_names, started_at
    )
    live_match.publish(
        live_match.LiveMatch(
            match_no=view.session_match_no,
            room_id=selection.room_id,
            started_at=started_at,
            participants=participants,
            goals=[
                live_match.LiveGoal(
                    seq=goal.seq,
                    detected_at=goal.detected_at,
                    scorer_name=goal.scorer_name,
                    is_own_goal=goal.is_own_goal,
                    scorer_player_id=(
                        None if goal.is_own_goal else participant_rules.link_scorer(goal.scorer_name, candidates)
                    ),
                    scoring_side=goal.scoring_side,
                    points=goal.points,
                )
                for goal in view.goals
            ],
            score=view.score,
        )
    )


def _handle_ranked_match(conn: sqlite3.Connection) -> None:
    """ランクを賭けた試合を検知したときの、専用部屋の設定の扱い(Issue #506/#569)。

    普段は野良へ自動で切り替える。ただしアリーナの14試合が終わっていない間は、途中で野良に
    行くことはなく誤検知と考えられるため、WARNINGを出すだけで設定も部屋も変えない
    (ユーザーとの相談で決定)。
    """
    selection = private_room.get_arena_selection()
    if get_room_type() == "private" and selection is not None:
        room = arena_room_db.fetch_room(conn, selection.room_id) if selection.room_id is not None else None
        if room is None or not room.is_finished:
            logger.warning(
                "アリーナの途中(記録済み%d試合)にランクを賭けた試合を検知しました。誤検知の可能性があるため、"
                "野良へは切り替えません(本当に野良で遊んでいる場合は/adminで切り替えてください)",
                room.match_count if room is not None else 0,
            )
            return
    private_room.notify_ranked_match(now_jst())


def _record_vs_screen_event(conn: sqlite3.Connection, session_id: Optional[int], event: VsScreenEvent) -> None:
    """VS画面確定を検知した瞬間に、対戦相手ランク比較ウィジェット用のスナップショットを即書き込む(Issue #145)。

    試合結果確定(_record_match_result)を待たないため、ウィジェットの表示が
    1試合分遅れる問題を解消する。VS画面検知自体はできたがランク読み取り自体が
    失敗した場合(mine_ranks/opponent_ranksが両方空)は何も書かない(このフレーム
    時点では単なる読み取り失敗か本当にVS画面自体を見逃したか区別できないため、
    最終的な扱いは試合終了時の_record_match_resultに委ねる)。
    """
    if not event.mine_ranks and not event.opponent_ranks:
        return
    db.save_vs_rank_snapshot(
        conn,
        session_id,
        event.mine_ranks,
        event.opponent_ranks,
        event.mine_team_color,
        event.opponent_team_color,
        now_jst(),
    )
    logger.info(
        "%d試合目 VS画面のランクを即時反映しました: mine=%s opponent=%s team_color=%s->%s",
        event.session_match_no,
        event.mine_ranks,
        event.opponent_ranks,
        event.mine_team_color,
        event.opponent_team_color,
    )


def _warmup_ocr_engines() -> None:
    """OCRエンジン(EasyOCR・PaddleOCR)を事前に構築しておく。

    実測: モデル読み込みを伴う初回構築は約3.8秒かかる(2回目以降は0.2秒未満)。
    ループ中に初めて呼び出すと、その数秒間フレーム取得側が実時間で進み続け、
    FfmpegFrameReaderの「追いつかない間は古いフレームを破棄する」設計と
    組み合わさって、ちょうどランクバッジの安定待ちが始まる直後というもっとも
    重要な数秒間分のフレームを丸ごと読み飛ばしてしまう。ループ開始前に
    済ませておくことでこれを避ける。

    Issue #327: 得点者・アシスト名OCR(PaddleOCR、旧_get_name_reader())は
    goal_ocr_executor(別プロセス)側に移したため、ここでのウォームアップは不要になった
    (_make_match_state_machine()のgoal_ocr_executorウォームアップ投入を参照)。
    """
    logger.info("OCRエンジンを初期化しています(数秒かかります)")
    _get_reader()
    _get_vs_rank_reader()
    logger.info("OCRエンジンの初期化が完了しました")


def run(
    reader: FfmpegFrameReader,
    machine: MatchStateMachine,
    conn: sqlite3.Connection,
    session_id: Optional[int],
    obs_controller: ObsSceneController,
    fps: float,
    clip_recorder: RankEntryClipRecorder,
    gauge_clip_recorder: RankEntryClipRecorder,
    blackout_watcher: Optional[BlackoutWatcher] = None,
    virtual_camera_monitor: Optional[VirtualCameraMonitor] = None,
) -> None:
    prev_state = machine.current_state
    prev_in_match = machine.in_match
    prev_live_version = machine.live_version
    room_scenes = RoomSceneSync()
    frame_read_timeout_seconds = get_frame_read_timeout_seconds()
    # Issue #71: Ctrl+C受信時にセッションサマリを出すための内訳カウンタ
    session_results = {"win": 0, "lose": 0, "draw": 0}
    # Issue #307/#312: 画面全体・ゲージクローズアップの2本を、全く同じ録画区間
    # (トリガー・タイミング)で並行して生成する(rank_entry_clips.pyのモジュール
    # docstring参照)。両方とも同じ試合の録画のため、対応するmatch_idは共通の
    # 1変数で管理する
    clip_recorders = [clip_recorder, gauge_clip_recorder]
    # 録画中の区間に対応する試合のID。試合結果確定(_record_match_result)
    # の時点で判明するまではNone(録画自体はそれより前、「試合終了」確認の時点で
    # 始まっているため)。clip_recorder.is_recordingがFalseの間は常にNone
    pending_clip_match_id: Optional[int] = None
    # Issue #430: 録画中のクリップがどの試合(セッション内の試合番号)のものか。
    # 結果が確定しないまま次の試合が始まった録画を捨てる判定と、試合結果との
    # 紐付けの確認に使う
    clip_match_no: Optional[int] = None
    prev_match_end_seen_for_clip = machine.match_end_seen
    # Issue #383: watching状態に入り直すたびにリセットし、その状態に留まって
    # いる間だけWATCHING_HEARTBEAT_INTERVAL_SECONDSごとにハートビートを出す
    last_watching_heartbeat = time.monotonic()
    # Issue #383: reader.read()が実際にフレームを返すたびの間隔を計測し、
    # 想定フレーム間隔を大きく超えた場合にDEBUGログを出す(FRAME_READ_STALL_LOG_
    # THRESHOLD_MULTIPLIER参照)。frames_produced/frames_consumedの5秒間隔
    # ハートビートでは均されてしまう短時間の詰まりを直接捉える目的
    expected_frame_interval_seconds = 1.0 / fps
    last_frame_read_at = time.monotonic()

    # Issue #566: 起動時に大会・アリーナの部屋を選んでいれば、OCRの準備を待たずに専用のシーンへ切り替える
    if not detection_pause.is_paused():
        room_scenes.sync(conn, obs_controller, machine.in_match)

    _warmup_ocr_engines()

    logger.info("フレーム取得を開始します")
    reader.start()
    try:
        while True:
            # Issue #485: /adminからの終了要求。Ctrl+Cのときと同じく、このループを
            # 抜けて後始末(finally節・main()側のfinally節)を通す
            if shutdown_request.is_requested():
                _log_session_summary("設定画面(/admin)から終了が要求されたため終了します", session_results)
                break
            frame = reader.read(timeout=frame_read_timeout_seconds)
            if frame is None:
                if reader.is_running:
                    logger.warning("フレーム取得が%.0f秒以内に来ませんでした。継続します", frame_read_timeout_seconds)
                    # 入力終了直後はread()が待機せず即座にNoneを返し続けることがあるため、
                    # is_running(プロセスの終了検知)が追いつくまでの間ビジーループしないよう
                    # 一呼吸置く
                    time.sleep(0.1)
                    continue
                if reader.error is not None:
                    logger.error("ffmpegの読み取りでエラーが発生しました: %s", reader.error)
                else:
                    logger.error("ffmpegプロセスが終了し、フレームが取得できなくなりました")
                break

            now = time.monotonic()
            read_gap_seconds = now - last_frame_read_at
            if read_gap_seconds >= expected_frame_interval_seconds * FRAME_READ_STALL_LOG_THRESHOLD_MULTIPLIER:
                # Issue #383: このgapは主に「前回ループの処理(process_frame以下)に
                # かかった時間」を表す(reader側は常に最新フレームを返すため、
                # 処理が詰まっていなければ次のread()はほぼ即座に返る)。暗転の
                # 取りこぼしと時間的に重なっていないかを事後に突き合わせる用途
                logger.debug(
                    "フレーム読み取り間隔が異常に空きました: %.0fms(想定間隔の約%.1f倍、推定%d フレーム分)",
                    read_gap_seconds * 1000,
                    read_gap_seconds / expected_frame_interval_seconds,
                    round(read_gap_seconds / expected_frame_interval_seconds),
                )
            last_frame_read_at = now

            # Issue #470: OBSの「仮想カメラ開始」の押し忘れに気づけるよう、届いた映像が
            # 停止中のプレースホルダー画像のままかを監視する(virtual_camera_status.py参照)。
            # 映像の有無は検知の一時停止とは無関係なため、一時停止の判定より前で行う
            if virtual_camera_monitor is not None:
                virtual_camera_monitor.observe(frame, now)

            # Issue #489: 記録漏れ試合の手動追加(/match-entry)は試合IDをずらすため、
            # 試合IDをメモリ上に持っている間(試合中・クリップの録画中/書き出し中)は
            # 受け付けないようにする(match_activity.pyのモジュールdocstring参照)
            match_activity.set_in_progress(
                machine.in_match or any(recorder.is_recording or recorder.is_encoding for recorder in clip_recorders)
            )

            # Issue #440: 他競技をプレイしている間、/adminから検知処理そのものを
            # 一時停止できる。reader.read()は止めず読み続けて捨てるだけにする
            # (ffmpeg側のパイプが詰まらないようにするため)。記録・クリップ録画・
            # OBSシーン切替は一切行わない(detection_pause.pyのモジュールdocstring参照)。
            # blackout_watcherだけは毎フレームdrainしておく(観測自体は捨てる)。
            # そうしないと一時停止中に他競技側でたまたま暗転が起きた場合、再開後
            # 最初のprocess_frame呼び出しにその観測がそのまま渡ってしまうため
            if detection_pause.is_paused():
                if blackout_watcher is not None:
                    blackout_watcher.consume()
                continue

            # Issue #566: /adminで大会・アリーナの選択が変わったら、シーン切替の行き先を合わせる
            room_scenes.sync(conn, obs_controller, prev_in_match)

            # Issue #398: read()が返した1枚だけでなく、前回の処理以降に
            # キャプチャ側が受け取った全フレームの暗転観測結果を渡す
            # (メインループが止まっていた間に過ぎ去った暗転を取りこぼさないため)
            blackout = blackout_watcher.consume() if blackout_watcher is not None else None
            result = machine.process_frame(frame, blackout)

            vs_screen_event = machine.pop_vs_screen_event()
            if vs_screen_event is not None:
                _record_vs_screen_event(conn, session_id, vs_screen_event)

            # Issue #430: 結果バナーを確定できないまま次の試合が始まった場合、
            # その録画はどの試合にも紐付かないため捨てる(そのまま続けると次の試合の
            # 結果に誤って紐付いてしまう)
            if clip_recorder.is_recording and pending_clip_match_id is None and clip_match_no != machine.session_match_no:
                for recorder in clip_recorders:
                    recorder.discard()
                logger.info(
                    "%s試合目の動画クリップは試合結果が確定しないまま次の試合が始まったため破棄しました",
                    clip_match_no,
                )
                clip_match_no = None

            # Issue #430: ランク手動入力用クリップは「試合終了」を確認した時点から録画する
            # (rank_entry_clips.pyのモジュールdocstring参照)。以前の開始点
            # (watching -> tracking_rank)は試合前ランクの読み取り完了を待った後で、
            # その間にランク変動アニメーションが終わってしまっていた
            match_end_seen = machine.match_end_seen
            clip_started_for_this_match = clip_recorder.is_recording and clip_match_no == machine.session_match_no
            if (
                match_end_seen
                and not prev_match_end_seen_for_clip
                and machine.current_match_has_rank
                and not clip_started_for_this_match
            ):
                for recorder in clip_recorders:
                    recorder.start(fps)
                pending_clip_match_id = None
                clip_match_no = machine.session_match_no
                clip_started_for_this_match = True
                logger.info("%d試合目 動画クリップの録画を開始しました(「試合終了」を確認)", clip_match_no)
            prev_match_end_seen_for_clip = match_end_seen

            if machine.current_state != prev_state:
                # Issue #307: ランクを賭けた試合の結果バナー確定〜GRACEフェーズ突入の
                # 瞬間(ランクを賭けない試合はこの遷移自体が起こらない)。Issue #430で
                # 開始点を「試合終了」確認へ前倒ししたため、ここは「試合終了」を
                # 確認できなかった試合のための予備のきっかけ
                if (
                    prev_state == "watching"
                    and machine.current_state == "tracking_rank"
                    and not clip_started_for_this_match
                ):
                    for recorder in clip_recorders:
                        recorder.start(fps)
                    pending_clip_match_id = None
                    clip_match_no = machine.session_match_no
                    logger.info("%d試合目 動画クリップの録画を開始しました(結果バナー確定)", clip_match_no)
                # 処理落ち(フレーム抜け)の実測用。この累計値を状態遷移のたびに出すことで、
                # 例えばtracking_rank突入〜離脱の間の差分から、ランク確定処理中に
                # どれだけフレームを読み捨てたかを事後に追えるようにする
                logger.info(
                    "状態遷移: %s -> %s (frames_produced=%d frames_consumed=%d)",
                    prev_state,
                    machine.current_state,
                    reader.frames_produced,
                    reader.frames_consumed,
                )
                prev_state = machine.current_state
                last_watching_heartbeat = time.monotonic()

            # Issue #383: watching状態が長引く間、検知ループの処理速度に異常が
            # 無いかを事後に追えるよう一定間隔でハートビートを出す。状態遷移を
            # またいでいない間はframes_produced/frames_consumedのログが無く、
            # 処理レートが実際に落ちていた期間をログだけから特定できなかったため
            if machine.current_state == "watching":
                now = time.monotonic()
                if now - last_watching_heartbeat >= WATCHING_HEARTBEAT_INTERVAL_SECONDS:
                    logger.debug(
                        "watching状態ハートビート: frames_produced=%d frames_consumed=%d",
                        reader.frames_produced,
                        reader.frames_consumed,
                    )
                    last_watching_heartbeat = now

            if machine.in_match != prev_in_match:
                obs_controller.set_in_match(machine.in_match)
                if prev_in_match and not machine.in_match:
                    # Issue #361: 試合間シーンへ切り替わった瞬間を、ランク推移グラフ等の
                    # 登場アニメーション用にウィジェット側へ知らせる(OBS_SCENE_SWITCHING_ENABLED
                    # の値に関わらず発火する。OBS側のシーン切替そのものではなく、試合状態の
                    # 遷移自体を表す信号のため)
                    match_transition.notify_between_matches()
                    # Issue #438: 同じタイミングで対戦相手ランク比較ウィジェットの表示も
                    # リセットする。空スナップショットを書き込む点はVS画面を見逃した試合の
                    # _record_match_resultと同じ仕組みで、fetch_latest_vs_rank_snapshotが
                    # id順(=時系列順)に最新を返す既存の仕組みにそのまま乗るため、次のVS画面
                    # 確定によるsave_vs_rank_snapshot呼び出しとの前後関係を別途気にする必要が
                    # ない。OBS_SCENE_SWITCHING_ENABLEDの値には関わらず常に発火する
                    db.save_vs_rank_snapshot(conn, session_id, [], [], None, None, now_jst())
                prev_in_match = machine.in_match

            # Issue #522: 試合の保存と、進行中の試合の内容の入れ替えの間をWeb側に見せない
            # (同じ試合が二重に出るため。live_match.pyのモジュールdocstring参照)
            live_changed = machine.live_version != prev_live_version
            with live_match.lock if result is not None or live_changed else nullcontext():
                if result is not None:
                    match_id = _record_match_result(conn, session_id, result)
                    session_results[result.result] += 1
                    # Issue #430: 録画中のクリップがこの試合のものである場合だけ紐付ける
                    if clip_recorder.is_recording and clip_match_no == result.session_match_no:
                        pending_clip_match_id = match_id

                # Issue #506: ランクを賭けた試合(VS画面で自分のランクバッジを読めた試合)は
                # 野良でしか成立しないため、確実に一度専用部屋を出ている。次の専用部屋の試合を
                # 新しい部屋にし、設定が専用部屋のままなら野良へ切り替える(private_room.py参照)。
                # 「やりなおす」で中断した前の試合は次のVS画面と同じフレームで保存されるため、
                # 設定を切り替えるのはその保存(上のresult)より後にする
                if (
                    vs_screen_event is not None
                    and vs_screen_event.mine_ranks
                    and vs_screen_event.mine_ranks[0].tier is not None
                ):
                    _handle_ranked_match(conn)

                if live_changed:
                    prev_live_version = machine.live_version
                    try:
                        _publish_live_match(conn, machine)
                    except Exception:
                        # 試合中の表示のための付加機能なので、検知・記録は続ける
                        logger.exception("進行中の試合の内容を表示用に渡せませんでした")
                        live_match.clear()

            if clip_recorder.is_recording:
                # Issue #307: 暗転を検知した時点、または上限時間(MAX_DURATION_SECONDS)に
                # 達した時点のどちらかで区間を終える
                # 各recorderのadd_frame()には毎フレームバッファする副作用があるため、
                # any()に生成式を渡して短絡評価させない(片方だけ呼ばれず
                # フレームが抜けるバグを避けるため、リスト内包表記で全て評価する)
                duration_exceeded = any([recorder.add_frame(frame) for recorder in clip_recorders])
                # Issue #395: 上限に達しても、match_idが判明するまではバッファを
                # 保持したまま待つ。pending_clip_match_idは_finalize()がMatchResultを
                # 返して初めて入るが、finalizeはクリップ開始から3.1〜36.5秒とばらつき、
                # 実配信25試合中13試合が上限(18秒)より遅かった。以前はこの場合に
                # クリップを破棄してリセットしていたため、上限を短くするとその13試合が
                # 1本も残らなくなる。add_frame()側が上限到達後のフレーム追加を止めて
                # いるため、待っている間にバッファが増え続けることはない
                # Issue #398: クリップの終了トリガーも同じ観測結果を使う
                blackout_seen = blackout.blackout if blackout is not None else is_full_blackout(frame)
                if pending_clip_match_id is not None and (duration_exceeded or blackout_seen):
                    for recorder in clip_recorders:
                        recorder.finish(pending_clip_match_id)
                    pending_clip_match_id = None
    except KeyboardInterrupt:
        _log_session_summary("Ctrl+Cを受け取ったため終了します", session_results)
    finally:
        # Issue #485: 録画中のクリップは試合結果と紐付いていないため捨てる
        # (/rank-entryで使えないため。ユーザーとの相談で決定)
        if clip_recorder.is_recording:
            for recorder in clip_recorders:
                recorder.discard()
            logger.info("終了時に録画中だったランク入力用クリップを破棄しました")
        live_match.clear()
        reader.stop()


def _log_session_summary(reason: str, session_results: dict[str, int]) -> None:
    logger.info(
        "%s(このセッションで記録した試合数: %d件 win=%d lose=%d draw=%d)",
        reason,
        sum(session_results.values()),
        session_results["win"],
        session_results["lose"],
        session_results["draw"],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--video",
        type=Path,
        default=None,
        help="OBS Virtual Cameraの代わりに読み込む動画ファイル(配線確認用。未指定時は実キャプチャ)",
    )
    parser.add_argument(
        "--fps",
        type=float,
        default=None,
        help="キャプチャのfps(状態機械の閾値スケーリングに使用)。"
        "--video指定時は未指定ならファイルから自動検出、実キャプチャ時は未指定なら.envのCAPTURE_FPSを使用",
    )
    args = parser.parse_args()

    try:
        log_file = _setup_logging()
    except ConfigError as exc:
        # ロガーが未設定のため標準エラー出力に直接書く
        print(f"設定エラー: {exc}", file=sys.stderr)
        sys.exit(1)
    logger.info("ログファイル: %s", log_file)

    try:
        # Issue #398: 暗転判定を読み取りスレッド側で全フレームに対して行う
        blackout_watcher = BlackoutWatcher()
        reader = _make_reader(args.video, frame_observer=blackout_watcher.observe)
        fps = args.fps
        if fps is None:
            # Issue #255: 実キャプチャ時は.envのCAPTURE_FPSを使う(OBS Virtual Cameraの
            # 実際の出力fpsは環境ごとに異なりうるため、他の実キャプチャ設定と同様に
            # 未設定ならConfigErrorで明示的に失敗させる)
            fps = _detect_fps(args.video) if args.video is not None else get_capture_fps()
        db_path = get_db_path()
        web_host = get_web_host()
        web_port = get_web_port()
        obs_host = get_obs_websocket_host()
        obs_port = get_obs_websocket_port()
        obs_password = get_obs_websocket_password()
        obs_scene_in_match = get_obs_scene_in_match()
        obs_scene_between_matches = get_obs_scene_between_matches()
        obs_browser_source_names = get_obs_browser_source_names()
        get_goal_record_mode()  # 値自体はdb.py/match_state.pyが都度参照するため、ここでは早期に検証するだけ
        get_rank_graph_match_limit()  # 値自体はweb/server.pyが都度参照するため、ここでは早期に検証するだけ
        get_rank_delta_distribution_scope()  # 値自体はweb/server.pyが都度参照するため、ここでは早期に検証するだけ
        get_obs_scene_switching_enabled()  # 値自体はobs_control.pyが都度参照するため、ここでは早期に検証するだけ
        youtube_chat_dive_time_enabled = get_youtube_chat_dive_time_enabled()
    except ConfigError as exc:
        logger.error("設定エラー: %s", exc)
        sys.exit(1)
    logger.info("fps=%.2fとして状態機械の閾値をスケーリングします", fps)
    if args.video is None:
        logger.info(
            "キャプチャ設定: device=%s resolution=%dx%d",
            get_capture_device_name(),
            *get_capture_resolution(),
        )
    else:
        logger.info("動画ファイルを入力として使用します: %s", args.video)
    machine = _make_match_state_machine(fps)
    # Issue #481: マイグレーション(db.connect())より前の中身を残す。失敗しても起動は続ける
    backup_on_startup(db_path, now_jst())
    conn = db.connect(db_path)
    session_id = db.create_session(conn)
    logger.info("配信セッションを開始しました: session_id=%d", session_id)
    web_handle = start_web_server_thread(create_app(db_path), host=web_host, port=web_port)
    logger.info("Webダッシュボードを起動しました: http://%s:%d/", web_host, web_port)
    # Issue #485: 起動確認ゲートの待機中に終了した場合も同じ後始末を通すよう、
    # Webサーバー起動直後からtry/finallyで囲む
    obs_controller: Optional[ObsSceneController] = None
    dive_time_watcher: Optional[DiveTimeWatcher] = None
    try:
        admin_url = f"http://{web_host}:{web_port}/admin"
        # Issue #129: 配信中に調整したくなり得る設定項目(ALLOWED_PLAYERS等)をGUIで
        # 編集できる管理画面を起動時に自動的に開く。失敗してもアプリ全体を止める
        # 理由にはならない(ブラウザが無い環境等)ため、WARNINGログのみで継続する
        try:
            webbrowser.open(admin_url)
        except Exception:
            logger.warning("設定画面を自動的に開けませんでした。手動で開いてください: %s", admin_url)
        # Issue #306: ランク確定値(rank_after)の手動入力ページも、/adminと同様に
        # 起動時に自動的に別ブラウザで開く(いずれ同一画面に統合する可能性はあるが、
        # 現段階では別ページのまま、ユーザー確認済み)
        rank_entry_url = f"http://{web_host}:{web_port}/rank-entry"
        try:
            webbrowser.open(rank_entry_url)
        except Exception:
            logger.warning("ランク手動入力画面を自動的に開けませんでした。手動で開いてください: %s", rank_entry_url)

        # Issue #379: 「起動できたことに満足して専用部屋なのにrandomのまま等の設定忘れ」を
        # 防ぐため、/adminで「確認完了」ボタンが押されるまでOBS Virtual Camera・OBS
        # (obs-websocket)・YouTube連携への接続を一切行わない(startup_gate.pyのモジュール
        # docstring参照)。タイムアウトは設けず無期限に待つ
        logger.info("設定確認待ちです。%sで設定を確認し、「確認完了」ボタンを押してください", admin_url)
        # Issue #485: 確認前に/adminからシステム終了が要求された場合は、何にも接続せずに終了する
        try:
            confirmed = startup_gate.wait_for_confirmation()
        except KeyboardInterrupt:
            logger.info("Ctrl+Cを受け取ったため終了します(設定確認前のため、何も記録していません)")
            return
        if not confirmed:
            logger.info("設定画面(/admin)から終了が要求されたため終了します(設定確認前のため、何も記録していません)")
            return
        logger.info("設定確認が完了しました。OBS・YouTube連携への接続を開始します")

        obs_controller = ObsSceneController(
            host=obs_host,
            port=obs_port,
            password=obs_password,
            scene_in_match=obs_scene_in_match,
            scene_between_matches=obs_scene_between_matches,
            browser_source_names=obs_browser_source_names,
        )
        if youtube_chat_dive_time_enabled:
            dive_time_watcher = DiveTimeWatcher()
            dive_time_watcher.start()
        clip_recorder = RankEntryClipRecorder(output_dir=DEFAULT_CLIPS_DIR, db_path=db_path)
        # Issue #312: ゲージのROI(GAUGE_ROI_ENLARGED)だけを切り出し、目盛り線を
        # 合成したクローズアップ動画を並行して生成する(rank_entry_clips.pyの
        # モジュールdocstring参照)
        gauge_clip_recorder = RankEntryClipRecorder(
            output_dir=GAUGE_CLIPS_DIR,
            target_width=GAUGE_TARGET_WIDTH,
            crop_roi=GAUGE_ROI_ENLARGED,
            overlay_fn=_draw_gauge_ticks,
            db_path=db_path,
            # Issue #399: ランク変動が止まった瞬間の値を目盛りに合わせて読み取れるよう、
            # ゲージ動画だけサンプリングを上げる。あわせて拡大・目盛り描画を書き出し時に
            # 回し、バッファには生クロップ(1枚約28KB)だけを保持する
            target_sample_fps=GAUGE_SAMPLE_FPS,
            resize_on_encode=True,
        )
        run(
            reader,
            machine,
            conn,
            session_id,
            obs_controller,
            fps,
            clip_recorder,
            gauge_clip_recorder,
            blackout_watcher,
            VirtualCameraMonitor(),
        )
    finally:
        if dive_time_watcher is not None:
            dive_time_watcher.stop()
        if obs_controller is not None:
            obs_controller.close()
        # Issue #485: OCR用のProcessPoolExecutorを明示的に止める(以前はプロセス終了任せだった)
        machine.close()
        web_handle.stop()
        db.end_session(conn, session_id)
        conn.close()
        logger.info("終了しました")


if __name__ == "__main__":
    main()
