import re
import sys
import threading
from pathlib import Path

import pytest

# main.pyはプロジェクトルート直下(パッケージ外)にあるため、
# tests/test_main.pyから`import main`できるようにルートをsys.pathへ追加する
sys.path.insert(0, str(Path(__file__).parent.parent))

FIXTURES_DIR = Path(__file__).parent.parent / "fixtures" / "screenshots"
VIDEOS_DIR = Path(__file__).parent.parent / "fixtures" / "videos"

requires_fixtures = pytest.mark.skipif(
    not any(FIXTURES_DIR.glob("*.png")),
    reason="fixtures/screenshots に画像が存在しません(.gitignore対象のためローカルにのみ配置。"
    ".gitkeepのみのCI環境ではこのテストはskipされる想定)",
)

requires_video_fixtures = pytest.mark.skipif(
    not any(VIDEOS_DIR.glob("*.mp4")),
    reason="fixtures/videos に動画が存在しません(.gitignore対象のためローカルにのみ配置。"
    "metadata.jsonのみのCI環境ではこのテストはskipされる想定)",
)

# docs/screen_states.md記載の命名規則(`{番号}_{説明}.png`)に沿ったファイルのみを
# 対象にする。fixtures/screenshots/はローカル環境で手動管理しており、この規則に
# 沿わないファイル(OS標準のスクリーンショットツール等が別目的で保存したもの)が
# 混ざることがあるため、「配下の全pngを無条件にfixtureとして扱う」テストでは
# このヘルパーで事前にフィルタする
_FIXTURE_NAME_PATTERN = re.compile(r"^\d+_")


@pytest.fixture(autouse=True)
def _reset_shutdown_request(monkeypatch):
    """Issue #485: 終了要求はモジュールレベルの状態(threading.Eventはset()が不可逆)で、
    main.run()が毎フレーム確認するため、テスト間で漏れないよう全テストでリセットする。
    """
    monkeypatch.setattr("nss_tracker.shutdown_request._requested_event", threading.Event())


@pytest.fixture(autouse=True)
def _reset_private_room_state(monkeypatch):
    """Issue #506: 新しい専用部屋の要求・自動切り替えの表示はモジュールレベルの状態のため、
    テスト間で漏れないよう全テストでリセットする。
    """
    monkeypatch.setattr("nss_tracker.private_room._new_room_requested", False)
    monkeypatch.setattr("nss_tracker.private_room._auto_switched_at", None)
    # Issue #519: /adminで選んだ大会の部屋
    monkeypatch.setattr("nss_tracker.private_room._tournament_selection", None)
    # Issue #569: アリーナの部屋の選択も同じ
    monkeypatch.setattr("nss_tracker.private_room._arena_selection", None)
    # Issue #528: 部屋の設定画面で作った部屋
    monkeypatch.setattr("nss_tracker.private_room._active_room_id", None)


@pytest.fixture(autouse=True)
def _reset_live_match(monkeypatch):
    """Issue #522: 進行中の試合の内容もモジュールレベルの状態のため、全テストでリセットする。"""
    monkeypatch.setattr("nss_tracker.live_match._current", None)


def list_screenshot_fixtures(fixtures_dir: Path) -> list[Path]:
    return sorted(p for p in fixtures_dir.glob("*.png") if _FIXTURE_NAME_PATTERN.match(p.name))


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES_DIR


@pytest.fixture
def videos_dir() -> Path:
    return VIDEOS_DIR
