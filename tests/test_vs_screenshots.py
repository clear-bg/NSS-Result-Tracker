"""Issue #525: 専用部屋・大会のVS画面のスクリーンショットのテスト。"""

from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

import main as main_module
from nss_tracker import private_room, vs_screenshots
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.database.db import connect, create_session, split_private_room
from nss_tracker.private_room import TournamentSelection
from nss_tracker.state.match_state import MatchResult
from nss_tracker.timeutil import JST
from nss_tracker.tournaments import core
from nss_tracker.web.server import create_app

_BASE_TIME = datetime(2026, 12, 5, 21, 0, 0, 250000, tzinfo=JST)


@pytest.fixture(autouse=True)
def _private_and_tmp_dir(monkeypatch, tmp_path):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    monkeypatch.setattr(vs_screenshots, "SCREENSHOTS_DIR", tmp_path / "screenshots" / "vs")
    yield
    private_room.set_tournament_selection(None)


def _frame():
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    frame[:, :960] = (246, 208, 32)
    return frame


def _result(minutes, with_frame=True):
    return MatchResult(
        result="win",
        rank_before=None,
        rank_after=None,
        league_changed=None,
        detected_at=_BASE_TIME + timedelta(minutes=minutes, seconds=40),
        vs_detected_at=_BASE_TIME + timedelta(minutes=minutes),
        vs_frame=_frame() if with_frame else None,
    )


def _record(conn, session_id, minutes, with_frame=True):
    match_id = main_module._record_match_result(conn, session_id, _result(minutes, with_frame))
    return match_id, conn.execute("SELECT vs_screenshot FROM matches WHERE id = ?", (match_id,)).fetchone()[0]


def _tournament_selection(conn, kind):
    row = conn.execute("SELECT id FROM tournaments WHERE code = 'cup'").fetchone()
    tournament_id = row[0] if row is not None else tournament_db.create_tournament(
        conn, "cup", core.parse_tournament_input(name="架空カップ", entry_format="team4", host_name="", memo="", days=())
    )
    private_room.set_tournament_selection(TournamentSelection(tournament_id, kind))


def test_save_writes_a_full_size_jpeg_named_by_time(tmp_path):
    name = vs_screenshots.save(_frame(), _BASE_TIME)
    assert name == "vs_20261205_210000_250.jpg"
    assert vs_screenshots.save(_frame(), _BASE_TIME) == "vs_20261205_210000_250_1.jpg"
    import cv2

    image = cv2.imread(str(vs_screenshots.path_for(name)))
    assert image.shape == (1080, 1920, 3)
    assert vs_screenshots.path_for("../secret.jpg") is None
    assert vs_screenshots.path_for("vs_20261205_210000_999.jpg") is None


def test_normal_room_keeps_only_the_first_match():
    conn = connect(":memory:")
    session_id = create_session(conn)
    _, first = _record(conn, session_id, 0)
    _, second = _record(conn, session_id, 10)
    assert first is not None and vs_screenshots.path_for(first) is not None
    assert second is None
    # 新しい部屋の最初の試合はまた残す
    private_room.request_new_room()
    _, third = _record(conn, session_id, 20)
    assert third is not None


def test_tournament_practice_keeps_first_and_main_keeps_every_match():
    conn = connect(":memory:")
    session_id = create_session(conn)
    _tournament_selection(conn, "practice")
    assert [_record(conn, session_id, m)[1] is not None for m in (0, 10)] == [True, False]
    _tournament_selection(conn, "main")
    assert [_record(conn, session_id, m)[1] is not None for m in (20, 30, 40)] == [True, True, True]


def test_random_matches_and_matches_without_a_frame_keep_nothing(monkeypatch):
    conn = connect(":memory:")
    session_id = create_session(conn)
    assert _record(conn, session_id, 0, with_frame=False)[1] is None
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    assert _record(conn, session_id, 10)[1] is None


@pytest.fixture
def client_and_conn(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = connect(db_path)
    yield TestClient(create_app(db_path)), conn
    conn.close()


def test_room_lists_and_room_page_show_the_thumbnail(client_and_conn):
    client, conn = client_and_conn
    session_id = create_session(conn)
    first_id, first = _record(conn, session_id, 0)
    second_id, _ = _record(conn, session_id, 10)
    room_id = conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (first_id,)).fetchone()[0]
    new_room = split_private_room(conn, room_id, second_id)

    page = client.get("/private-rooms").text
    assert f'src="/vs-screenshots/{first}"' in page
    # 後から分けた部屋の最初の試合は撮っていない
    assert page.count("VS画面なし") == 1
    assert f'href="/vs-screenshots/{first}"' in client.get(f"/private-rooms/{room_id}").text
    assert "/vs-screenshots/" not in client.get(f"/private-rooms/{new_room}").text

    response = client.get(f"/vs-screenshots/{first}")
    assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
    assert client.get("/vs-screenshots/vs_20000101_000000_000.jpg").status_code == 404


def test_tournament_main_room_links_every_match_and_practice_does_not(client_and_conn):
    client, conn = client_and_conn
    session_id = create_session(conn)
    _tournament_selection(conn, "main")
    main_ids = [_record(conn, session_id, m)[0] for m in (0, 10)]
    main_room = conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (main_ids[0],)).fetchone()[0]
    page = client.get(f"/private-rooms/{main_room}").text
    assert page.count(">VS画面</a>") == 2

    _tournament_selection(conn, "practice")
    practice_id, _ = _record(conn, session_id, 20)
    practice_room = conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (practice_id,)).fetchone()[0]
    assert ">VS画面</a>" not in client.get(f"/private-rooms/{practice_room}").text


def test_deleting_a_match_removes_its_screenshot(client_and_conn):
    client, conn = client_and_conn
    session_id = create_session(conn)
    match_id, name = _record(conn, session_id, 0)
    client.post("/health-check/match/delete", data={"match_id": match_id})
    assert vs_screenshots.path_for(name) is None
