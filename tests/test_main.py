"""main.pyの配線(capture -> state -> database)がつながっていることを確認する統合テスト。

detection/の各判定ロジック自体の精度はtest_banner.py・test_rank_ocr.py等で
既に検証済みのため、ここでは「実際にrun()を実行したときにDBへ1件正しく
記録されるか」という配線そのものだけを見る。動画ファイルは-re(実時間速度)で
読み込むため、動画の長さ分だけ実行に時間がかかる(このテストが遅い理由)。
"""

import sqlite3
import sys
import webbrowser
from datetime import datetime

import numpy as np
import pytest

from conftest import requires_video_fixtures
from nss_tracker import config
from nss_tracker.database import db
from nss_tracker.detection.rank_ocr import GAUGE_ROI_ENLARGED
from nss_tracker.detection.vs_rank import SlotRank
from nss_tracker.rank_entry_clips import (
    GAUGE_TARGET_WIDTH,
    RankEntryClipRecorder,
)
from nss_tracker.state.match_state import MatchResult, VsScreenEvent
from nss_tracker.timeutil import JST, now_jst

import main

VIDEO_NAME = "29_lose_blue_hdr_off.mp4"


class _FakeMachine:
    """main()の配線だけを確かめるテスト用。本物はOCR用のプロセスを2つ起動し、
    モデルの読み込みと後始末に1件あたり十数秒かかる(Issue #586)。
    """

    def __init__(self):
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_machine(monkeypatch):
    machine = _FakeMachine()
    monkeypatch.setattr(main, "_make_match_state_machine", lambda fps: machine)
    return machine


def test_generate_log_file_path_uses_jst_timestamp():
    """Issue #71: ログファイルをセッション(起動時刻)ごとに分けるため、
    ファイル名にJSTの起動時刻を埋め込むことを確認する。
    """
    now = datetime(2026, 7, 20, 21, 5, 9, tzinfo=JST)

    path = main._generate_log_file_path(now)

    assert path == main.LOG_DIR / "tracker_20260720_210509.log"


def test_make_reader_without_video_uses_capture_env_config(monkeypatch):
    monkeypatch.setenv("CAPTURE_DEVICE_NAME", "Custom Capture Device")
    monkeypatch.setenv("CAPTURE_WIDTH", "1280")
    monkeypatch.setenv("CAPTURE_HEIGHT", "720")

    reader = main._make_reader(None)

    assert reader._width == 1280
    assert reader._height == 720
    assert reader._input_args == ["-f", "dshow", "-video_size", "1280x720", "-i", "video=Custom Capture Device"]


def test_main_starts_and_stops_web_server(monkeypatch, tmp_path, fake_machine):
    """Issue #81: main()がWebサーバーを起動し、終了時にstop()まで呼ぶことを確認する。

    検知ループ本体(run())やOCR初期化は重いため差し替え、main()の配線
    (get_db_path/get_web_host/get_web_portで得た値でstart_web_server_threadを
    呼び、finallyでweb_handle.stop()を呼ぶこと)だけを軽量に検証する。
    """
    monkeypatch.setattr(main, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(main, "run", lambda reader, machine, conn, session_id, obs_controller, fps, clip_recorder, gauge_clip_recorder, blackout_watcher=None, virtual_camera_monitor=None: None)
    # Issue #379: main()は/admin側の「確認完了」ボタンが押されるまでOBS/YouTube接続の
    # 手前でブロックする。ここでは実際のブラウザ操作を伴わないよう待ち自体は無効化しつつ、
    # 呼ばれたこと自体(配線が壊れていないこと)はspyで確認する
    wait_calls = []
    monkeypatch.setattr(main.startup_gate, "wait_for_confirmation", lambda: wait_calls.append(True) or True)

    db_path = tmp_path / "test.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("WEB_HOST", "127.0.0.1")
    monkeypatch.setenv("WEB_PORT", "8768")
    monkeypatch.setenv("NSS_TRACKER_LOG_LEVEL", "INFO")
    monkeypatch.setenv("GOAL_RECORD_MODE", "allowlist")
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "session")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    # OBS未起動でもmain()が異常終了しないことを兼ねて確認する(Issue #83、接続失敗はWARNINGログのみ)
    monkeypatch.setenv("OBS_WEBSOCKET_HOST", "127.0.0.1")
    monkeypatch.setenv("OBS_WEBSOCKET_PORT", "48765")
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "none")
    monkeypatch.setenv("OBS_SCENE_IN_MATCH", "InMatch")
    monkeypatch.setenv("OBS_SCENE_BETWEEN_MATCHES", "BetweenMatches")
    monkeypatch.setenv("OBS_BROWSER_SOURCE_NAMES", "none")
    monkeypatch.setenv("OBS_SCENE_SWITCHING_ENABLED", "true")
    monkeypatch.setenv("YOUTUBE_CHAT_DIVE_TIME_ENABLED", "false")
    monkeypatch.setattr(sys, "argv", ["main.py", "--video", "dummy.mp4"])

    original_start = main.start_web_server_thread
    captured = {}

    def spy_start(app, host, port):
        handle = original_start(app, host=host, port=port)
        captured["handle"] = handle
        captured["host"] = host
        captured["port"] = port
        return handle

    monkeypatch.setattr(main, "start_web_server_thread", spy_start)
    opened_urls = []
    monkeypatch.setattr(main.webbrowser, "open", lambda url: opened_urls.append(url))

    main.main()

    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8768
    assert not captured["handle"].thread.is_alive()
    assert db_path.exists()
    # Issue #129: 設定画面(/admin)を起動時に自動的に開くことを確認する
    # Issue #306: ランク手動入力画面(/rank-entry)も同様に自動的に開く
    assert opened_urls == ["http://127.0.0.1:8768/admin", "http://127.0.0.1:8768/rank-entry"]
    # Issue #379: ブラウザを開いた後、OBS/YouTube接続の手前で起動確認ゲートを待つ
    assert wait_calls == [True]
    # Issue #485: 終了時にOCR用のExecutorを止める
    assert fake_machine.closed


def test_main_continues_when_browser_cannot_be_opened(monkeypatch, tmp_path, fake_machine):
    """Issue #129: ブラウザが無い環境等で設定画面の自動起動に失敗しても、アプリ全体は止めない。"""
    monkeypatch.setattr(main, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(main, "run", lambda reader, machine, conn, session_id, obs_controller, fps, clip_recorder, gauge_clip_recorder, blackout_watcher=None, virtual_camera_monitor=None: None)
    # Issue #379: main()は/admin側の「確認完了」ボタンが押されるまでOBS/YouTube接続の
    # 手前でブロックするため、ここではその待ち自体を検証対象外として無効化する
    monkeypatch.setattr(main.startup_gate, "wait_for_confirmation", lambda: True)

    db_path = tmp_path / "test.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("WEB_HOST", "127.0.0.1")
    monkeypatch.setenv("WEB_PORT", "8769")
    monkeypatch.setenv("NSS_TRACKER_LOG_LEVEL", "INFO")
    monkeypatch.setenv("GOAL_RECORD_MODE", "allowlist")
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "session")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    monkeypatch.setenv("OBS_WEBSOCKET_HOST", "127.0.0.1")
    monkeypatch.setenv("OBS_WEBSOCKET_PORT", "48766")
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "none")
    monkeypatch.setenv("OBS_SCENE_IN_MATCH", "InMatch")
    monkeypatch.setenv("OBS_SCENE_BETWEEN_MATCHES", "BetweenMatches")
    monkeypatch.setenv("OBS_BROWSER_SOURCE_NAMES", "none")
    monkeypatch.setenv("OBS_SCENE_SWITCHING_ENABLED", "true")
    monkeypatch.setenv("YOUTUBE_CHAT_DIVE_TIME_ENABLED", "false")
    monkeypatch.setattr(sys, "argv", ["main.py", "--video", "dummy.mp4"])

    def raise_error(url):
        raise webbrowser.Error("no browser")

    monkeypatch.setattr(main.webbrowser, "open", raise_error)

    main.main()  # 例外を送出せず正常終了することを確認する

    assert db_path.exists()


def test_record_vs_screen_event_writes_snapshot_immediately(tmp_path):
    """Issue #145: 試合結果確定(_record_match_result)を待たず、VS画面確定を検知した
    瞬間にDBへ即時反映されることを確認する。
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(db._SCHEMA)
    conn.commit()
    session_id = db.create_session(conn)

    event = VsScreenEvent(
        mine_ranks=[SlotRank("∞", 38)],
        opponent_ranks=[SlotRank("∞", 10)],
        mine_team_color="#64bde2",
        opponent_team_color="#f87abe",
    )

    main._record_vs_screen_event(conn, session_id, event)

    header = db.fetch_latest_vs_rank_snapshot(conn)
    assert header is not None
    assert header["session_id"] == session_id
    assert header["mine_team_color"] == "#64bde2"
    slots = db.fetch_vs_rank_snapshot_slots(conn, header["id"])
    assert [row["rank_tier"] for row in slots] == [38, 10]
    conn.close()


def test_record_vs_screen_event_skips_when_ranks_empty(tmp_path):
    """VS画面自体は確定したがランク読み取りが失敗した場合(両方空リスト)は書き込まない。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(db._SCHEMA)
    conn.commit()
    session_id = db.create_session(conn)

    event = VsScreenEvent(mine_ranks=[], opponent_ranks=[], mine_team_color=None, opponent_team_color=None)

    main._record_vs_screen_event(conn, session_id, event)

    assert db.fetch_latest_vs_rank_snapshot(conn) is None
    conn.close()


def test_record_match_result_resets_snapshot_when_vs_screen_missed(tmp_path):
    """Issue #145: VS画面を見逃した試合が終わった際、対戦相手ランク比較ウィジェットの
    表示が前の試合の値のまま残らないよう、none/noneにリセットするスナップショットを
    書き込むことを確認する。
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(db._SCHEMA)
    conn.commit()
    session_id = db.create_session(conn)

    main._record_vs_screen_event(
        conn,
        session_id,
        VsScreenEvent(
            mine_ranks=[SlotRank("∞", 38)],
            opponent_ranks=[SlotRank("∞", 10)],
            mine_team_color="#64bde2",
            opponent_team_color="#f87abe",
        ),
    )

    result = MatchResult(result="win", rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst())
    main._record_match_result(conn, session_id, result)

    header = db.fetch_latest_vs_rank_snapshot(conn)
    assert header["mine_team_color"] is None
    assert header["opponent_team_color"] is None
    assert db.fetch_vs_rank_snapshot_slots(conn, header["id"]) == []
    conn.close()


@pytest.mark.slow
@requires_video_fixtures
def test_run_wires_capture_state_and_database(videos_dir, monkeypatch, tmp_path):
    # 得点者名は実名を含みうるため、許可リストを空にしてgoalsへの記録内容を
    # テストの関心から外す(配線確認のみが目的。名前は検証しない)
    monkeypatch.setenv("ALLOWED_PLAYERS", "")
    monkeypatch.setenv("GOAL_RECORD_MODE", "allowlist")
    monkeypatch.setenv("FRAME_READ_TIMEOUT_SECONDS", "5.0")

    video_path = videos_dir / VIDEO_NAME
    assert video_path.is_file(), f"{VIDEO_NAME}がfixtures/videos/に見つからない"

    fps = main._detect_fps(video_path)
    reader = main._make_reader(video_path)
    machine = main._make_match_state_machine(fps)
    # Issue #590: この動画は「試合終了」の前後から切り出してありVS画面が入っていない。
    # VS画面を確認していない試合は記録されない(Issue #229)ため、VS画面で自分の
    # ランクバッジを確認済みの、ランクを賭けた試合(Issue #235)として始める
    machine._vs_confirmed_this_match = True
    machine._pending_vs_mine_ranks = [SlotRank("∞", None)]
    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(db._SCHEMA)
        conn.commit()
        session_id = db.create_session(conn)

        class _NoOpObsController:
            def set_in_match(self, in_match: bool) -> None:
                pass

        clip_recorder = RankEntryClipRecorder(output_dir=tmp_path / "rank_entry_clips")
        gauge_clip_recorder = RankEntryClipRecorder(
            output_dir=tmp_path / "rank_gauge_clips", target_width=GAUGE_TARGET_WIDTH, crop_roi=GAUGE_ROI_ENLARGED
        )
        main.run(
            reader,
            machine,
            conn,
            session_id,
            _NoOpObsController(),
            fps,
            clip_recorder,
            gauge_clip_recorder,
        )

        rows = db.fetch_all_matches(conn)
        assert len(rows) == 1, f"記録された試合数が{len(rows)}件(期待は1件)"
        row = rows[0]
        assert row["result"] == "lose"
        assert row["rank_before"] is not None
        # Issue #306: rank_afterは手動入力専用になったため、自動検知だけでは
        # NULLのまま(手動入力待ち)。自動検知の読み取り値はrank_after_ocrで確認する
        assert row["rank_after"] is None
        assert row["rank_after_ocr"] is not None
        assert row["created_at"] is not None
        assert row["updated_at"] is not None
        assert row["session_id"] == session_id
    finally:
        conn.close()


def test_run_notifies_match_transition_only_on_true_to_false(monkeypatch, tmp_path):
    """Issue #361: match_transition.notify_between_matches()は、machine.in_matchが
    True->Falseになった瞬間(obs_controller.set_in_matchを呼んでいるのと同じ検知箇所)
    だけ呼ばれ、False->True(試合開始)や変化無しでは呼ばれないことを確認する。

    実画像・OCRに依存しないロジック(main.pyのループ配線そのもの)のため、
    MatchStateMachine/FfmpegFrameReaderの代わりに最小限のフェイクを使い、
    fixture・OCR初期化(_warmup_ocr_engines、実測3.8秒)無しでCI・クローン直後でも
    常に実行できるようにする(CLAUDE.mdのテスト方針参照)。
    """
    monkeypatch.setattr(main, "_warmup_ocr_engines", lambda: None)

    # 各フレーム処理後のin_matchの値(初期値Falseからの遷移):
    # True(試合開始)->True(変化無し)->False(試合終了)->True(次の試合開始)
    in_match_sequence = [True, True, False, True]
    notify_calls = []
    monkeypatch.setattr(main.match_transition, "notify_between_matches", lambda: notify_calls.append(1))

    class _FakeMachine:
        def __init__(self):
            self.current_state = "watching"
            self.in_match = False
            self.match_end_seen = False
            self.session_match_no = 0
            self.live_version = 0
            self.current_match_has_rank = False
            self._sequence = iter(in_match_sequence)

        def process_frame(self, frame, blackout=None):
            self.in_match = next(self._sequence)
            return None

        def pop_vs_screen_event(self):
            return None

    class _FakeReader:
        def __init__(self, frame_count):
            self._remaining = frame_count
            self.is_running = True
            self.error = None
            self.frames_produced = 0
            self.frames_consumed = 0

        def start(self):
            pass

        def read(self, timeout):
            if self._remaining <= 0:
                self.is_running = False
                return None
            self._remaining -= 1
            self.frames_produced += 1
            self.frames_consumed += 1
            return np.zeros((2, 2, 3), dtype=np.uint8)

        def stop(self):
            pass

    set_in_match_calls = []

    class _RecordingObsController:
        def set_in_match(self, in_match):
            set_in_match_calls.append(in_match)

    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(db._SCHEMA)
        conn.commit()
        session_id = db.create_session(conn)
        clip_recorder = RankEntryClipRecorder(output_dir=tmp_path / "rank_entry_clips")
        gauge_clip_recorder = RankEntryClipRecorder(
            output_dir=tmp_path / "rank_gauge_clips", target_width=GAUGE_TARGET_WIDTH, crop_roi=GAUGE_ROI_ENLARGED
        )

        main.run(
            _FakeReader(len(in_match_sequence)),
            _FakeMachine(),
            conn,
            session_id,
            _RecordingObsController(),
            30.0,
            clip_recorder,
            gauge_clip_recorder,
        )

        assert set_in_match_calls == [True, False, True]
        assert len(notify_calls) == 1
    finally:
        conn.close()


def test_run_resets_vs_rank_snapshot_only_on_true_to_false(monkeypatch, tmp_path):
    """Issue #438: 対戦相手ランク比較ウィジェットのリセット(空スナップショット書き込み)は、
    match_transition.notify_between_matches()と全く同じ検知箇所(in_matchがTrue->False
    になった瞬間)でのみ発火し、False->True(試合開始)や変化無しでは発火しないことを確認する。

    test_run_notifies_match_transition_only_on_true_to_falseと同じフェイク構成を使う。
    """
    monkeypatch.setattr(main, "_warmup_ocr_engines", lambda: None)

    # True(試合開始)->True(変化無し)->False(試合終了)->True(次の試合開始)
    in_match_sequence = [True, True, False, True]

    class _FakeMachine:
        def __init__(self):
            self.current_state = "watching"
            self.in_match = False
            self.match_end_seen = False
            self.session_match_no = 0
            self.live_version = 0
            self.current_match_has_rank = False
            self._sequence = iter(in_match_sequence)

        def process_frame(self, frame, blackout=None):
            self.in_match = next(self._sequence)
            return None

        def pop_vs_screen_event(self):
            return None

    class _FakeReader:
        def __init__(self, frame_count):
            self._remaining = frame_count
            self.is_running = True
            self.error = None
            self.frames_produced = 0
            self.frames_consumed = 0

        def start(self):
            pass

        def read(self, timeout):
            if self._remaining <= 0:
                self.is_running = False
                return None
            self._remaining -= 1
            self.frames_produced += 1
            self.frames_consumed += 1
            return np.zeros((2, 2, 3), dtype=np.uint8)

        def stop(self):
            pass

    class _RecordingObsController:
        def set_in_match(self, in_match):
            pass

    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(db._SCHEMA)
        conn.commit()
        session_id = db.create_session(conn)
        clip_recorder = RankEntryClipRecorder(output_dir=tmp_path / "rank_entry_clips")
        gauge_clip_recorder = RankEntryClipRecorder(
            output_dir=tmp_path / "rank_gauge_clips", target_width=GAUGE_TARGET_WIDTH, crop_roi=GAUGE_ROI_ENLARGED
        )

        main.run(
            _FakeReader(len(in_match_sequence)),
            _FakeMachine(),
            conn,
            session_id,
            _RecordingObsController(),
            30.0,
            clip_recorder,
            gauge_clip_recorder,
        )

        snapshot = db.fetch_latest_vs_rank_snapshot(conn, session_id=session_id)
        assert snapshot is not None
        assert snapshot["mine_team_color"] is None
        assert snapshot["opponent_team_color"] is None
        assert db.fetch_vs_rank_snapshot_slots(conn, snapshot["id"]) == []
        # in_matchの変化はTrue->False1回だけのため、スナップショットも1件のみ書かれる
        assert conn.execute("SELECT COUNT(*) FROM vs_rank_snapshots").fetchone()[0] == 1
    finally:
        conn.close()


def test_run_skips_process_frame_while_detection_paused(monkeypatch, tmp_path):
    """Issue #440: detection_pause.is_paused()がTrueの間は、machine.process_frame()
    自体が一切呼ばれないことを確認する(他競技プレイ中に検知処理を止める仕組み)。
    """
    monkeypatch.setattr(main, "_warmup_ocr_engines", lambda: None)
    monkeypatch.setattr(main.detection_pause, "_paused", False)

    # 一時停止中(True)2フレーム -> 再開後(False)2フレーム
    pause_sequence = [True, True, False, False]
    process_frame_calls = []

    class _FakeMachine:
        def __init__(self):
            self.current_state = "watching"
            self.in_match = False
            self.match_end_seen = False
            self.session_match_no = 0
            self.live_version = 0
            self.current_match_has_rank = False

        def process_frame(self, frame, blackout=None):
            process_frame_calls.append(1)
            return None

        def pop_vs_screen_event(self):
            return None

    class _FakeReader:
        def __init__(self, sequence):
            self._sequence = iter(sequence)
            self.is_running = True
            self.error = None
            self.frames_produced = 0
            self.frames_consumed = 0

        def start(self):
            pass

        def read(self, timeout):
            try:
                paused = next(self._sequence)
            except StopIteration:
                self.is_running = False
                return None
            main.detection_pause.set_paused(paused)
            self.frames_produced += 1
            self.frames_consumed += 1
            return np.zeros((2, 2, 3), dtype=np.uint8)

        def stop(self):
            pass

    class _RecordingObsController:
        def set_in_match(self, in_match):
            pass

    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(db._SCHEMA)
        conn.commit()
        session_id = db.create_session(conn)
        clip_recorder = RankEntryClipRecorder(output_dir=tmp_path / "rank_entry_clips")
        gauge_clip_recorder = RankEntryClipRecorder(
            output_dir=tmp_path / "rank_gauge_clips", target_width=GAUGE_TARGET_WIDTH, crop_roi=GAUGE_ROI_ENLARGED
        )

        main.run(
            _FakeReader(pause_sequence),
            _FakeMachine(),
            conn,
            session_id,
            _RecordingObsController(),
            30.0,
            clip_recorder,
            gauge_clip_recorder,
        )

        # 一時停止中の2フレーム分はスキップされ、再開後の2フレームだけ処理される
        assert len(process_frame_calls) == 2
    finally:
        conn.close()
        main.detection_pause.set_paused(False)


def test_run_drains_blackout_watcher_while_detection_paused(monkeypatch, tmp_path):
    """Issue #440: 一時停止中もblackout_watcher.consume()は毎フレーム呼び、観測を捨てる。

    呼ばないと、一時停止中に他競技側でたまたま暗転が起きた場合、再開後最初の
    process_frame呼び出しにその観測がそのまま渡ってしまう(main.pyのコメント参照)。
    """
    monkeypatch.setattr(main, "_warmup_ocr_engines", lambda: None)
    monkeypatch.setattr(main.detection_pause, "_paused", False)
    main.detection_pause.set_paused(True)

    consume_calls = []

    class _FakeBlackoutWatcher:
        def consume(self):
            consume_calls.append(1)
            return None

    class _FakeMachine:
        def __init__(self):
            self.current_state = "watching"
            self.in_match = False
            self.match_end_seen = False
            self.session_match_no = 0
            self.live_version = 0
            self.current_match_has_rank = False

        def process_frame(self, frame, blackout=None):
            return None

        def pop_vs_screen_event(self):
            return None

    class _FakeReader:
        def __init__(self, frame_count):
            self._remaining = frame_count
            self.is_running = True
            self.error = None
            self.frames_produced = 0
            self.frames_consumed = 0

        def start(self):
            pass

        def read(self, timeout):
            if self._remaining <= 0:
                self.is_running = False
                return None
            self._remaining -= 1
            self.frames_produced += 1
            self.frames_consumed += 1
            return np.zeros((2, 2, 3), dtype=np.uint8)

        def stop(self):
            pass

    class _RecordingObsController:
        def set_in_match(self, in_match):
            pass

    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(db._SCHEMA)
        conn.commit()
        session_id = db.create_session(conn)
        clip_recorder = RankEntryClipRecorder(output_dir=tmp_path / "rank_entry_clips")
        gauge_clip_recorder = RankEntryClipRecorder(
            output_dir=tmp_path / "rank_gauge_clips", target_width=GAUGE_TARGET_WIDTH, crop_roi=GAUGE_ROI_ENLARGED
        )

        main.run(
            _FakeReader(3),
            _FakeMachine(),
            conn,
            session_id,
            _RecordingObsController(),
            30.0,
            clip_recorder,
            gauge_clip_recorder,
            blackout_watcher=_FakeBlackoutWatcher(),
        )

        assert len(consume_calls) == 3
    finally:
        conn.close()
        main.detection_pause.set_paused(False)


def test_run_writes_clip_even_when_match_id_arrives_after_max_duration(monkeypatch, tmp_path):
    """Issue #395: 録画が上限時間に達した後で試合結果が確定した場合でも、
    クリップが破棄されず書き出されることを確認する。

    以前のmain.pyは「上限に達したのにmatch_idが未判明」を異常系とみなして
    バッファを捨て録画をリセットしていた。_finalize()はクリップ開始から
    3.1〜36.5秒とばらつき、実配信3セッション25試合のうち13試合が上限(18秒)より
    遅かったため、この経路を残したまま上限を短くするとその13試合のクリップが
    1本も残らなくなる。

    test_run_notifies_match_transition_only_on_true_to_falseと同じく、実画像・
    OCRに依存しないmain.pyのループ配線そのものだけを最小限のフェイクで検証する。
    """
    monkeypatch.setattr(main, "_warmup_ocr_engines", lambda: None)
    config.set_room_type("random")

    # 上限は3フレーム(0.3秒 * 10fps)。旧実装は上限に達するたびにバッファを捨てて
    # 録画をリセットしていたため、リセット直後にMatchResultが払い出されてループが
    # 終わるこの並びでは、クリップが1本も残らなかった
    frame_count = 8
    result_at_frame = 8

    class _FakeMachine:
        def __init__(self):
            self.current_state = "watching"
            self.in_match = True
            self.match_end_seen = False
            self.session_match_no = 0
            self.live_version = 0
            self.current_match_has_rank = False
            self._n = 0

        def process_frame(self, frame, blackout=None):
            self._n += 1
            self.current_state = "tracking_rank"
            if self._n == result_at_frame:
                return MatchResult(
                    result="lose",
                    rank_before=None,
                    rank_after=None,
                    league_changed=None,
                    detected_at=now_jst(),
                )
            return None

        def pop_vs_screen_event(self):
            return None

    class _FakeReader:
        def __init__(self, remaining):
            self._remaining = remaining
            self.is_running = True
            self.error = None
            self.frames_produced = 0
            self.frames_consumed = 0

        def start(self):
            pass

        def read(self, timeout):
            if self._remaining <= 0:
                self.is_running = False
                return None
            self._remaining -= 1
            self.frames_produced += 1
            self.frames_consumed += 1
            # is_full_blackout()がTrueにならないよう明るいフレームを返す
            # (このテストが検証したいのは上限到達側の経路のため)
            return np.full((4, 4, 3), 255, dtype=np.uint8)

        def stop(self):
            pass

    class _NoOpObs:
        def set_in_match(self, in_match):
            pass

    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(db._SCHEMA)
        conn.commit()
        session_id = db.create_session(conn)
        clip_dir = tmp_path / "rank_entry_clips"
        clip_recorder = RankEntryClipRecorder(
            output_dir=clip_dir, target_sample_fps=10.0, max_duration_seconds=0.3
        )
        gauge_clip_recorder = RankEntryClipRecorder(
            output_dir=tmp_path / "rank_gauge_clips", target_sample_fps=10.0, max_duration_seconds=0.3
        )

        main.run(
            _FakeReader(frame_count),
            _FakeMachine(),
            conn,
            session_id,
            _NoOpObs(),
            10.0,
            clip_recorder,
            gauge_clip_recorder,
        )

        if clip_recorder._last_encode_thread is not None:
            clip_recorder._last_encode_thread.join(timeout=10)
        assert list(clip_dir.glob("*.mp4")), "上限到達後にmatch_idが判明した場合もクリップが残るはず"
    finally:
        conn.close()


class _ScriptedMachine:
    """フレームごとの状態を台本どおりに返すフェイク(Issue #430)。

    台本の各要素はそのフレームの処理後に変化する値だけを持つdict
    (state / match_end_seen / match_no / has_rank / result)。
    """

    def __init__(self, script):
        self._script = iter(script)
        self.current_state = "watching"
        self.in_match = True
        self.match_end_seen = False
        self.session_match_no = 1
        self.live_version = 0
        self.current_match_has_rank = True

    def process_frame(self, frame, blackout=None):
        step = next(self._script)
        self.current_state = step.get("state", self.current_state)
        self.match_end_seen = step.get("match_end_seen", self.match_end_seen)
        self.session_match_no = step.get("match_no", self.session_match_no)
        self.current_match_has_rank = step.get("has_rank", self.current_match_has_rank)
        return step.get("result")

    def pop_vs_screen_event(self):
        return None


class _ListReader:
    def __init__(self, frames):
        self._frames = list(frames)
        self.is_running = True
        self.error = None
        self.frames_produced = 0
        self.frames_consumed = 0

    def start(self):
        pass

    def read(self, timeout):
        if not self._frames:
            self.is_running = False
            return None
        self.frames_produced += 1
        self.frames_consumed += 1
        return self._frames.pop(0)

    def stop(self):
        pass


_BRIGHT_FRAME = np.full((4, 4, 3), 255, dtype=np.uint8)
_BLACK_FRAME = np.zeros((4, 4, 3), dtype=np.uint8)


def _match_result(session_match_no):
    return MatchResult(
        result="lose",
        rank_before=None,
        rank_after=None,
        league_changed=None,
        detected_at=now_jst(),
        session_match_no=session_match_no,
    )


def _run_scripted(monkeypatch, tmp_path, script, frames):
    """台本どおりに動くフェイクでmain.run()を回し、(画面全体の録画, 書き出し時のフレーム数)を返す。

    test_run_notifies_match_transition_only_on_true_to_falseと同じく、実画像・OCRに
    依存しないmain.pyのループ配線そのものだけを検証する。fps=10・サンプリング10fpsのため、
    録画中は全フレームがバッファに積まれる。
    """
    monkeypatch.setattr(main, "_warmup_ocr_engines", lambda: None)
    config.set_room_type("random")

    class _NoOpObs:
        def set_in_match(self, in_match):
            pass

    recorders = [
        RankEntryClipRecorder(output_dir=tmp_path / name, target_sample_fps=10.0)
        for name in ("rank_entry_clips", "rank_gauge_clips")
    ]
    clip_recorder = recorders[0]
    finished = {}
    original_finish = clip_recorder.finish

    def spy_finish(match_id):
        finished["frames"] = len(clip_recorder._frames)
        original_finish(match_id)

    clip_recorder.finish = spy_finish

    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(db._SCHEMA)
        conn.commit()
        session_id = db.create_session(conn)
        main.run(_ListReader(frames), _ScriptedMachine(script), conn, session_id, _NoOpObs(), 10.0, *recorders)
    finally:
        conn.close()
    if clip_recorder._last_encode_thread is not None:
        clip_recorder._last_encode_thread.join(timeout=10)
    return clip_recorder, finished.get("frames")


def test_run_starts_clip_at_match_end_for_ranked_match(monkeypatch, tmp_path):
    """Issue #430: ランクを賭けた試合では、「試合終了」を確認した時点から録画を始め、
    結果バナー確定(watching -> tracking_rank)で録画をやり直さないことを確認する。

    以前は結果バナー確定の遷移で録画を始めており、その遷移は試合前ランクの読み取り
    完了を待った後にしか起こらないため、ランク変動アニメーションを取りこぼしていた。
    """
    script = [
        {},
        {"match_end_seen": True},  # 「試合終了」確認 → ここから録画
        {},
        {"match_end_seen": False, "state": "tracking_rank"},  # 結果バナー確定
        {},
        {"state": "cooldown", "result": _match_result(1)},
        {},  # 暗転 → 書き出し
    ]
    frames = [_BRIGHT_FRAME] * 6 + [_BLACK_FRAME]

    clip_recorder, finished_frames = _run_scripted(monkeypatch, tmp_path, script, frames)

    assert finished_frames == 6, (
        f"「試合終了」確認(2フレーム目)〜暗転(7フレーム目)の6フレームが入るはず(実際: {finished_frames})"
    )
    assert list((tmp_path / "rank_entry_clips").glob("*.mp4")), "クリップが書き出されるはず"
    assert not clip_recorder.is_recording


def test_run_discards_clip_when_next_match_starts_without_result(monkeypatch, tmp_path):
    """Issue #430: 「試合終了」確認から録画を始めたのに結果バナーを確定できないまま
    次の試合が始まった場合、その録画を捨て、次の試合の結果に紐付けないことを確認する。
    """
    script = [
        {},
        {"match_end_seen": True},  # 1試合目の「試合終了」確認 → 録画開始
        {},
        {"match_end_seen": False, "match_no": 2, "has_rank": False},  # 結果が無いまま2試合目へ
        {"state": "cooldown", "result": _match_result(2)},  # 2試合目(ランク無し)の結果
        {},
    ]
    frames = [_BRIGHT_FRAME] * 5 + [_BLACK_FRAME]

    clip_recorder, finished_frames = _run_scripted(monkeypatch, tmp_path, script, frames)

    assert finished_frames is None, "どの試合にも紐付かない録画は書き出さないはず"
    assert not list((tmp_path / "rank_entry_clips").glob("*.mp4"))
    assert not clip_recorder.is_recording


def test_run_does_not_record_clip_for_unranked_match(monkeypatch, tmp_path):
    """Issue #430: ランクを賭けない試合は、「試合終了」を確認しても録画しないことを確認する。"""
    script = [
        {"has_rank": False},
        {"match_end_seen": True},
        {"state": "cooldown", "result": _match_result(1)},
        {},
    ]
    frames = [_BRIGHT_FRAME] * 3 + [_BLACK_FRAME]

    clip_recorder, finished_frames = _run_scripted(monkeypatch, tmp_path, script, frames)

    assert finished_frames is None
    assert not list((tmp_path / "rank_entry_clips").glob("*.mp4"))
    assert not clip_recorder.is_recording


def test_run_observes_virtual_camera_even_while_detection_is_paused(monkeypatch, tmp_path):
    """Issue #470: 映像が来ているかの監視は検知の一時停止(Issue #440)とは無関係なため、
    一時停止中も毎フレーム行うことを確認する(一時停止中は状態機械には一切触れない)。
    """
    monkeypatch.setattr(main, "_warmup_ocr_engines", lambda: None)
    monkeypatch.setattr(main.detection_pause, "is_paused", lambda: True)

    observed = []

    class _SpyMonitor:
        def observe(self, frame, now):
            observed.append(frame)

    recorders = [
        RankEntryClipRecorder(output_dir=tmp_path / name, target_sample_fps=10.0)
        for name in ("rank_entry_clips", "rank_gauge_clips")
    ]
    conn = sqlite3.connect(":memory:")
    try:
        main.run(
            _ListReader([_BRIGHT_FRAME, _BLACK_FRAME, _BRIGHT_FRAME]),
            _ScriptedMachine([]),
            conn,
            None,
            None,
            10.0,
            *recorders,
            None,
            _SpyMonitor(),
        )
    finally:
        conn.close()

    assert len(observed) == 3


class _ShutdownAfterReader(_ListReader):
    """指定枚数のフレームを返した直後に、/adminからの終了要求(Issue #485)を出すリーダー。"""

    def __init__(self, frames, shutdown_after):
        super().__init__(frames)
        self._shutdown_after = shutdown_after

    def read(self, timeout):
        frame = super().read(timeout)
        if self.frames_consumed == self._shutdown_after:
            main.shutdown_request.request_shutdown()
        return frame


def test_run_stops_on_shutdown_request_and_discards_recording_clip(monkeypatch, tmp_path):
    """Issue #485: /adminから終了が要求されたら検知ループを抜け、録画中のクリップは
    試合結果と紐付いていないため書き出さずに捨てる。
    """
    monkeypatch.setattr(main, "_warmup_ocr_engines", lambda: None)
    config.set_room_type("random")

    class _NoOpObs:
        def set_in_match(self, in_match):
            pass

    script = [
        {},
        {"match_end_seen": True},  # 「試合終了」確認 → 録画開始
        {},
        {},  # このフレームを処理する前に終了要求が来る
    ]
    reader = _ShutdownAfterReader([_BRIGHT_FRAME] * 4, shutdown_after=3)
    recorders = [
        RankEntryClipRecorder(output_dir=tmp_path / name, target_sample_fps=10.0)
        for name in ("rank_entry_clips", "rank_gauge_clips")
    ]

    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(db._SCHEMA)
        conn.commit()
        session_id = db.create_session(conn)
        main.run(reader, _ScriptedMachine(script), conn, session_id, _NoOpObs(), 10.0, *recorders)
    finally:
        conn.close()

    assert reader.frames_consumed == 3, "終了要求の後はフレームを読まないはず"
    for recorder in recorders:
        assert not recorder.is_recording
    assert not list((tmp_path / "rank_entry_clips").glob("*.mp4"))


def test_main_exits_without_connecting_when_shutdown_requested_before_confirm(monkeypatch, tmp_path, fake_machine):
    """Issue #485: 起動確認ゲートの待機中に/adminから終了が要求された場合、OBS・YouTube・
    検知ループには一切進まずに、Webサーバーの停止・配信セッションの終了まで行う。
    """
    monkeypatch.setattr(main, "LOG_DIR", tmp_path / "logs")
    run_calls = []
    monkeypatch.setattr(main, "run", lambda *args, **kwargs: run_calls.append(True))
    obs_calls = []
    monkeypatch.setattr(main, "ObsSceneController", lambda **kwargs: obs_calls.append(True))
    monkeypatch.setattr(main.startup_gate, "wait_for_confirmation", lambda: False)

    db_path = tmp_path / "test.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("WEB_HOST", "127.0.0.1")
    monkeypatch.setenv("WEB_PORT", "8770")
    monkeypatch.setenv("NSS_TRACKER_LOG_LEVEL", "INFO")
    monkeypatch.setenv("GOAL_RECORD_MODE", "allowlist")
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "session")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    monkeypatch.setenv("OBS_WEBSOCKET_HOST", "127.0.0.1")
    monkeypatch.setenv("OBS_WEBSOCKET_PORT", "48767")
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "none")
    monkeypatch.setenv("OBS_SCENE_IN_MATCH", "InMatch")
    monkeypatch.setenv("OBS_SCENE_BETWEEN_MATCHES", "BetweenMatches")
    monkeypatch.setenv("OBS_BROWSER_SOURCE_NAMES", "none")
    monkeypatch.setenv("OBS_SCENE_SWITCHING_ENABLED", "true")
    monkeypatch.setenv("YOUTUBE_CHAT_DIVE_TIME_ENABLED", "false")
    monkeypatch.setattr(sys, "argv", ["main.py", "--video", "dummy.mp4"])
    monkeypatch.setattr(main.webbrowser, "open", lambda url: None)

    original_start = main.start_web_server_thread
    captured = {}

    def spy_start(app, host, port):
        captured["handle"] = original_start(app, host=host, port=port)
        return captured["handle"]

    monkeypatch.setattr(main, "start_web_server_thread", spy_start)

    main.main()

    assert run_calls == []
    assert obs_calls == []
    assert fake_machine.closed
    assert not captured["handle"].thread.is_alive()
    conn = sqlite3.connect(db_path)
    try:
        ended_at = conn.execute("SELECT ended_at FROM sessions").fetchone()[0]
    finally:
        conn.close()
    assert ended_at is not None


def test_run_switches_room_type_to_random_after_saving_interrupted_private_match(monkeypatch, tmp_path):
    """Issue #506: VS画面で自分のランクバッジを読めた(ランクを賭けた試合)ら、設定を野良へ
    切り替えて次の専用部屋の試合を新しい部屋にする。ただし同じフレームで保存する
    「やりなおす」で中断した前の試合は、切り替える前の専用部屋の試合として保存する。
    """
    monkeypatch.setattr(main, "_warmup_ocr_engines", lambda: None)
    monkeypatch.setattr(config, "_current_room_type", "private")

    interrupted = MatchResult(
        result="draw",
        rank_before=None,
        rank_after=None,
        league_changed=None,
        detected_at=datetime(2026, 12, 1, 22, 0, tzinfo=JST),
        interrupted=True,
        session_match_no=1,
    )
    ranked_event = VsScreenEvent(
        mine_ranks=[SlotRank("∞", 40)],
        opponent_ranks=[],
        mine_team_color=None,
        opponent_team_color=None,
        session_match_no=2,
    )

    class _FakeMachine:
        def __init__(self):
            self.current_state = "watching"
            self.in_match = False
            self.match_end_seen = False
            self.session_match_no = 2
            self.live_version = 0
            self.current_match_has_rank = False
            self._frames = 0

        def process_frame(self, frame, blackout=None):
            self._frames += 1
            return interrupted if self._frames == 1 else None

        def pop_vs_screen_event(self):
            return ranked_event if self._frames == 1 else None

    class _FakeReader:
        def __init__(self):
            self._remaining = 1
            self.is_running = True
            self.error = None
            self.frames_produced = 0
            self.frames_consumed = 0

        def start(self):
            pass

        def read(self, timeout):
            if self._remaining == 0:
                self.is_running = False
                return None
            self._remaining -= 1
            return np.zeros((2, 2, 3), dtype=np.uint8)

        def stop(self):
            pass

    class _ObsController:
        def set_in_match(self, in_match):
            pass

    # Issue #530: 専用部屋の試合はゴールの結び付けの列(goals)も使うため、マイグレーション込みで作る
    conn = db.connect(":memory:")
    try:
        session_id = db.create_session(conn)
        main.run(
            _FakeReader(),
            _FakeMachine(),
            conn,
            session_id,
            _ObsController(),
            30.0,
            RankEntryClipRecorder(output_dir=tmp_path / "rank_entry_clips"),
            RankEntryClipRecorder(
                output_dir=tmp_path / "rank_gauge_clips", target_width=GAUGE_TARGET_WIDTH, crop_roi=GAUGE_ROI_ENLARGED
            ),
        )

        row = conn.execute("SELECT room_type, private_room_id FROM matches").fetchone()
        assert row["room_type"] == "private"
        assert row["private_room_id"] is not None
        assert config.get_room_type() == "random"
        assert main.private_room.is_new_room_requested() is True
    finally:
        conn.close()
