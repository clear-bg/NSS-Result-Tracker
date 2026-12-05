"""専用部屋・大会のVS画面のスクリーンショットのファイル(Issue #525)。

VS画面を確定したときのフレームをJPEGで`screenshots/vs/`に保存する。他プレイヤーの名前が
写るため、クリップ(`clips/`)と同じくgitの管理外のローカル保存にする。ファイル名は試合IDでは
なく時刻にする(記録漏れ試合の手動追加(Issue #489)で試合IDがずれても付け替えずに済むように)。
どの試合の画像かは`matches.vs_screenshot`に持つ。
"""

import re
from datetime import datetime
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

SCREENSHOTS_DIR = Path("screenshots/vs")
JPEG_QUALITY = 90

_NAME_PATTERN = re.compile(r"^vs_\d{8}_\d{6}_\d{3}(_\d+)?\.jpg$")


def save(frame: np.ndarray, at: datetime, directory: Optional[Path] = None) -> str:
    """フレームを1920x1080のままJPEGで保存し、ファイル名を返す。"""
    directory = directory or SCREENSHOTS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"vs_{at:%Y%m%d_%H%M%S}_{at.microsecond // 1000:03d}"
    name = f"{stem}.jpg"
    suffix = 1
    while (directory / name).exists():
        name = f"{stem}_{suffix}.jpg"
        suffix += 1
    ok, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    if not ok:
        raise ValueError("VS画面のJPEGへの変換に失敗しました")
    (directory / name).write_bytes(data.tobytes())
    return name


def path_for(name: str, directory: Optional[Path] = None) -> Optional[Path]:
    """ファイル名(DBの値・URL)から実際のパスを返す。形式が違う・ファイルが無ければNone。"""
    directory = directory or SCREENSHOTS_DIR
    if not _NAME_PATTERN.match(name):
        return None
    path = directory / name
    return path if path.is_file() else None


def delete(name: Optional[str], directory: Optional[Path] = None) -> None:
    directory = directory or SCREENSHOTS_DIR
    if name and _NAME_PATTERN.match(name):
        (directory / name).unlink(missing_ok=True)
