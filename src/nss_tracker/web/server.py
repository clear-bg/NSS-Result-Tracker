"""配信画面向けWebダッシュボードのFastAPIアプリ。

Issue #80(技術検証PoC)ではヘルスチェックとDB読み取りが動くことの確認用に
JSON APIのみを最小限で実装した。Issue #81ではこれに加えて、値が実際に
読めることをブラウザ(OBSのブラウザソース含む)で目視確認できる最小限の
HTMLページ(`/`)を追加した。

実際の表示ウィジェットはIssue #92(表示内容の確定)配下のsub-issueごとに
`/overlay/xxx`という個別のURLで追加していく想定(#83のOBSシーン切り替えで
ウィジェットごとにbrowser sourceを分けて配置できるようにするため)。現段階では
装飾はせず、読めれば良いレベルのプレーンテキストで実装し、必要に応じて後から
見た目を磨く(Issue #94、勝率ウィジェットが最初の例)。

HTML/CSSはPython文字列に埋め込まず、`web/templates/`(Jinja2、`FastAPI`標準の
`Jinja2Templates`)・`web/static/`(`StaticFiles`でマウント)に分離する(Issue #94、
当初はPython文字列埋め込みだったが、今後グラフ等JSが絡むウィジェットが増える前に
切り替えた)。ビジネスロジック(勝率計算等)はPython側に残し、テンプレート側は
値を並べるだけの薄いものにする。

`/overlay/xxx`は全てOBSの「ブラウザソース」として、ゲーム画面ワイプの
空きスペースに他の部品と重ねて配置される想定のため、`static/overlay.css`で
html/bodyの背景を明示的に`transparent`にする。CSSで背景色を何も指定しないと
レンダラーのデフォルト挙動に依存してしまい、狙って透過にしているわけではない
(OBSのブラウザソースはbrowser source自体に指定した幅×高さの矩形をまるごと
キャプチャするため、意図せず不透明になると文字の無い部分も含めてその矩形全体が
背後の他の部品を隠してしまう)。値確認用の`/`ページはOBSへの配置を想定していない
(通常のブラウザで見る用)ため、この透過スタイルは適用しない。

Issue #129: `/admin`は配信中に調整したくなり得る項目(ALLOWED_PLAYERS・
GOAL_RECORD_MODE・RANK_GRAPH_MATCH_LIMIT・RANK_DELTA_DISTRIBUTION_SCOPE・
OBS_SCENE_SWITCHING_ENABLED(Issue #248)、`config.py`の`_EDITABLE_ENV_KEYS`参照)
をブラウザから編集する管理画面。`/`と同様にOBSへの配置を想定しないため
`overlay.css`の透過スタイルは使わない。
POST後は同じ`/admin`へのリダイレクト(PRGパターン)で結果(成功/エラー文言)を
クエリパラメータ経由で表示し、ブラウザの再読み込みで二重送信されないようにする。

Issue #257: `/admin`には上記設定フォームに加え、各`/overlay/xxx`ウィジェットへの
リンク一覧も表示する(OBSのブラウザソースごとに分かれているURLへ、動作確認等で
すぐアクセスできるようにするため)。リンク先はテンプレートにハードコードせず、
`_overlay_widget_links()`が実際に登録された`/overlay/xxx`ルート(`app.routes`)から
機械的に集める。表示ラベルのみ`_OVERLAY_WIDGET_LABELS`で個別に管理し、新しい
overlayルートを追加した際にラベルの追記を忘れるとアプリ起動時にRuntimeErrorで
気づける設計にした。

Issue #306: `matches.rank_after`(ランク変動確定後の値)は、GRACEフェーズの
自動OCR(`detection/rank_ocr.py`)の精度・パフォーマンス面の限界(Issue #287〜#303
参照)から、手動入力に切り替えた。`/rank-entry`は`/admin`とは別ページとして
用意し(`main.py`起動時に別ブラウザで自動的に開く想定)、未確定(`rank_after`が
NULL)の試合のうち最も古い1件を表示・入力させる(`database.db.
fetch_oldest_pending_manual_rank_match`)。`/admin`と同じPRGパターンで実装する。
未確定一覧のキュー表示・rank_beforeのチェーン解決等は範囲外(Issue #308で扱う)。
自動検知(OCR)自体は引き続きバックグラウンドで動き続け、読み取れた値は
比較用の`rank_after_ocr`列に保存される(`database.db.save_match_result`参照)。

エンドポイントごとに新規のsqlite3コネクションを開いて処理後すぐ閉じる。
sqlite3のコネクションはデフォルトでは開いたスレッド以外から使えず
(check_same_thread=True)、FastAPI/uvicornは同期defのエンドポイントを
スレッドプール上の任意のスレッドで実行するため、検知ループ側のコネクション
(database.db.connect())を使い回すことはできない。SQLiteは複数の読み取り専用
コネクションが同時に存在すること自体は問題ないため、リクエストごとに開閉する
方式で十分。

Issue #104: 全`/overlay/xxx`ページは`static/overlay-refresh.js`により自動更新される。
OBSのブラウザソースは一度読み込むと明示的にリロードしない限り表示が固定されるため、
ページ自身のURLを定期的にfetchし直し`<body>`だけを差し替える(ページ遷移を伴う
`<meta http-equiv="refresh">`は配信中に一瞬白塗き/点滅するリスクがあるため不採用、
ユーザーとの相談で決定)。検知ループ→Webサーバーへの直接イベント通知は行わず、
あくまでDB経由のポーリングのみで実現する(#83実装以降も含め、全ウィジェットで
更新方式を統一するため)。更新間隔は`_OVERLAY_REFRESH_INTERVAL_MS`(既定5秒)だが、
対戦相手ランク比較([#100](../issues/100))のみVS画面確定後できるだけ早く反映してほしい
という要望から`_VS_RANK_COMPARISON_REFRESH_INTERVAL_MS`(1秒)を使う。ランク推移グラフ
(`/overlay/rank-graph`)は`_RANK_GRAPH_REFRESH_INTERVAL_MS`(0.5秒)を使う(Issue #361、
下記「試合間シーン切替時の登場アニメーション」節参照)。

Issue #259: 全`/overlay/xxx`ページは、クエリパラメータ`?debug_bg=1`(値は問わず有無のみ判定、
`_overlay_debug_bg_style()`参照)が付いている場合だけ`<body>`の背景を黒にする。OBSの
ブラウザソースが実際に使うURLにはこのパラメータを付けないため、配信時の見た目(透過)には
影響しない。`/admin`のoverlayリンク一覧(#257)はこのパラメータ付きのURLにすることで、
通常のブラウザで開いても白文字(overlay.cssのcolor: #fff)が読めるようにする。

Issue #358: `/admin`には上記の項目とは別に野良/専用部屋の切り替えがある。
`config.get_room_type`/`set_room_type`は`.env`へ永続化せずプロセス起動のたびに
リセットされる値のため、保存先は`_EDITABLE_ENV_KEYS`とは別のままだが、フォーム
自体はIssue #410で1つに統合した(当初は`/admin/room-type`への独立したPOSTだった。
下記「起動確認ゲート」節参照)。累計勝率
(`_fetch_matches_count`のsession_id省略時)のみroom_type='random'の試合に絞り込み、
配信セッション単位の集計・直近試合結果ログ(`/overlay/match-log`)はroom_typeを問わず
従来通り表示する。得点/アシスト統計(`_fetch_goal_stats`)は元々配信セッション単位のみで
累計表示が無いため、ランク推移グラフ(`_fetch_rank_history`)はランクが検出された試合が
常にroom_type='random'として保存される(`database.db.save_match_result`参照)ため、
いずれも対象外(自然と野良のみになる)。

Issue #422: 上記のうち直近試合結果ログ(`/overlay/match-log`、`_fetch_match_log`)は
room_typeを問わない扱いをやめ、**現在の`config.get_room_type()`と同じroom_typeの
試合だけ**を表示するようにした(専用部屋で配信した翌回に野良へ切り替えると前回の
勝敗バッジが残る問題への対応)。野良・未選択は従来どおり配信セッションをまたいだ
直近N件、専用部屋は今回の配信セッションの試合のみ、と対象期間が異なる。
バッジが0件のときはパネルごと描画しない(詳細は`_fetch_match_log`のdocstring参照)。

Issue #361: 試合間シーンへ切り替わった瞬間、ランク推移グラフ(`/overlay/rank-graph`)に
控えめな登場アニメーション(折れ線が左から伸びる)を再生する。OBSのブラウザソースは
シーン切り替わり自体をページへ通知しない(`window.obsstudio`が実機で`undefined`だった
ことを確認済み、利用不可)ため、`main.py`の`machine.in_match`がTrue→Falseになった瞬間
(OBSシーン自動切替と同じ検知箇所)に`match_transition.notify_between_matches()`で
インメモリのエポックカウンタを1つ進め、`_render_rank_graph_svg`がレンダリングのたびに
その値をsvg要素の`data-epoch`属性へ埋め込む。ブラウザ側は`static/overlay-refresh.js`の
signalモード(`data-animate-on-change="signal"`、#360のcountモードの拡張)がポーリング
前後でこの属性を比較し、変化していれば`nss-animate-entrance`クラスを一時的に付与する。
実際の見た目(折れ線・塗り・点のアニメーション)は`static/rank_graph.css`側に委ねる。

この方式はポーリングベースのため、実際のシーン切り替わりから最大でもポーリング間隔分
遅れてアニメーションが再生される(ユーザー確認済みのトレードオフ。プッシュ通知方式
(WebSocket/SSE)への転換はIssue #104で意図的に避けた設計のため、今回のスコープ外)。
この遅れを人間の目に気にならない程度まで縮めるため、`/overlay/rank-graph`だけ
`_RANK_GRAPH_REFRESH_INTERVAL_MS`(0.5秒)を使う。

Issue #407: `/rank-entry`は、手動入力された`rank_after`の矛盾を検出して警告を表示する。
判定そのものは`nss_tracker/rank_warnings.py`(DBにもWebにも依存しない純粋関数)が持ち、
このモジュールは判定に必要な値をDBから集めて渡す役割に徹する(#408の健全性チェック
一覧ページからも同じロジックを使うため)。警告には原理的に無くせない誤検知が含まれる
(チームの人数がDBに無く、味方が抜けて3人になった試合のΔ=0を区別できない)ため、
ルール単位で「確認済み」にして隠せる(`POST /rank-entry/warnings`、
`matches`とは別の`match_rank_warning_acks`テーブル)。

Issue #379: `main.py`はWebサーバー起動・`/admin`/`/rank-entry`の自動オープンまでを
終えた後、`startup_gate.confirm_start()`が呼ばれるまでOBS Virtual Camera・
OBS(obs-websocket)・YouTube連携への接続を一切行わずブロックする(詳細は
`startup_gate.py`のモジュールdocstring参照)。ゲートの対象は`room_type`と
`OBS_SCENE_SWITCHING_ENABLED`の2項目で、`/admin`の他フィールドと異なり
起動のたびに前回値をプリフィルせず空欄から始まる(`admin.html`参照)。

Issue #408: `/health-check`は、DB全体のランク記録の矛盾を一覧表示し、その場で
`rank_after`を修正できるページ。判定は#407と同じ`rank_warnings.evaluate()`を
`include_next_badge=True`で呼び、ルールH(次の試合のバッジ読み取り値との乖離)も
有効にする(次の試合が記録されて初めて判定できるため`/rank-entry`には出さない)。
修正フォームを出すのはクリップが残っていない行だけで、クリップがある行は
`/rank-entry?match_id=N`(#409)へのリンクにする。書き込みは`/rank-entry`と同じ
`db.save_manual_rank_after()`を使うため、`rank_before`チェーンの連動更新も
そのまま効く。自動更新(ポーリング)は入れない(入力途中のフォームが差し替わる
Issue #307の不具合を避けるため)。

Issue #410: `/admin`のフォームは1つだけで、送信先も`POST /admin`のみ(`admin_update`)。
当初は「野良/専用部屋」「配信中の設定」「起動確認」の3フォーム・3エンドポイントに
分かれており、起動のたびに3回送信する必要があったため統合した。送信ボタンは常に
押せる状態で、ゲート対象2項目のいずれかが未選択なら、その項目の直下にエラーを
表示して起動確認だけを保留する(選択済みの項目の反映自体は行う)。Issue #379時点の
「機械的に押してしまうリスクを下げるためボタン自体をdisabledにし、エラー表示で
弾く方式は採らない」という判断は、この統合にあたり意図的に覆した(ユーザーとの
相談で決定)。未選択のまま接続が始まらない点は`confirm_start()`側の
`can_confirm_start()`チェックで従来どおり担保される。

Issue #424: `/overlay/vs-rank-comparison`のピルの背景色は、`detection/team_color.py`が
VS画面から実測した色をそのまま使うのではなく、`_normalize_team_color()`で「青系」
「ピンク系」の2つの固定色に分類してから使う。どちらにも分類できない値は
`_DEFAULT_TEAM_COLOR`(灰色)にする。実測値をそのまま使う方式(Issue #113)は、ROIが
名前タグから外れた瞬間に芝生の緑がそのまま配信画面に出てしまう弱点があったため
(詳細は`_normalize_team_color()`と`detection/team_color.py`のdocstring参照)。
分類は表示側でのみ行い、`detection/team_color.py`とDBには実測値をそのまま残す
(後から帯を見直したくなったときに保存済みの値から再判定できるようにするため。
「検知層はポリシーを持たず見えたものをそのまま報告する」という既存方針とも揃う)。

Issue #470: `/admin`の配信設定欄の先頭に、OBS Virtual Cameraから実際の映像が届いて
いるか(`virtual_camera_status.get_status()`)を表示する。「仮想カメラ開始」の押し忘れに
ブラウザ側でも気づけるようにするため。Issue #379の「接続結果は`/admin`に表示せず
ターミナルのログのみで確認する」という決め事を、この項目に限って覆したもの
(ユーザーの要望)。`/admin`は入力途中のフォームを差し替えないよう全体の自動更新を
しないため、この表示だけを`/api/virtual-camera-status`のポーリングで書き換える。

Issue #485: `/admin`の左カラム(ウィジェット一覧の下)からシステムを終了できる。
誤操作を避けるため設定フォーム(Issue #410)とは別にし、ボタンを押すとまず警告画面
(`GET /admin/shutdown`)を挟み、そこで「終了する」を押した場合だけ`POST /admin/shutdown`で
終了を要求する。Webサーバーは別スレッドで動いているため、ハンドラは
`shutdown_request.request_shutdown()`で検知ループ(main.py)へ伝えるだけでプロセスを
直接落とさない。後始末はCtrl+Cのときと同じ経路でmain.pyが行う。終了後はWebサーバーも
止まるため、POSTへの応答はリダイレクトせず「終了しました」のページをその場で返す。
"""

import colorsys
import logging
import math
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from nss_tracker.arena.core import ArenaInputError
from nss_tracker.database import arena_rooms as arena_room_db
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.tournaments import core as tournament_core
from nss_tracker.tournaments import registry as tournament_registry
from nss_tracker.database import participants as participant_db
from nss_tracker.database import room_members as room_member_db
from nss_tracker.participants import match_key as participant_match_key
from nss_tracker.players import PlayerInputError
from nss_tracker.web import arena_pages, player_pages, room_lineup_pages, room_link_pages, room_setup_pages, tournament_pages

from nss_tracker import (
    detection_pause,
    manual_match,
    match_activity,
    match_transition,
    match_warnings,
    private_room,
    rank_warnings,
    shutdown_request,
    startup_gate,
    virtual_camera_status,
    vs_screenshots,
    youtube_chat,
)
from nss_tracker.config import (
    ConfigError,
    get_allowed_players,
    get_editable_settings,
    get_log_level,
    get_rank_delta_distribution_scope,
    get_rank_graph_match_limit,
    get_room_type,
    is_allowed_player,
    set_room_type,
    update_editable_settings,
)
from nss_tracker.database.db import (
    backup_database,
    insert_manual_match,
    plan_manual_match_insert,
    connect as _connect_and_migrate,
    delete_match,
    merge_private_rooms,
    set_match_excluded,
    split_private_room,
    set_private_room_mine_color,
    set_private_room_tournament,
    update_private_room,
    delete_rank_warning_ack,
    fetch_all_matches,
    fetch_all_sessions,
    fetch_confirmed_rank_matches,
    fetch_current_session_id,
    fetch_goals_for_session,
    fetch_latest_rank_after,
    fetch_latest_vs_rank_snapshot,
    fetch_match,
    fetch_matches_for_session,
    fetch_max_rank_after,
    fetch_next_match,
    fetch_oldest_pending_manual_rank_match,
    fetch_pending_manual_rank_match_count,
    fetch_adjacent_private_rooms,
    fetch_private_room,
    fetch_private_room_matches,
    fetch_private_rooms,
    fetch_rank_warning_acks,
    fetch_recent_matches,
    fetch_vs_rank_snapshot_slots,
    fetch_vs_slot_ranks,
    save_manual_rank_after,
    save_rank_warning_ack,
    update_match_fields,
)
from nss_tracker.rank_entry_clips import DEFAULT_CLIPS_DIR, GAUGE_CLIPS_DIR
from nss_tracker.rank_estimate import convert_rank_tier_to_unified_scale
from nss_tracker.timeutil import JST, now_jst

_WEB_DIR = Path(__file__).parent
_TEMPLATES = Jinja2Templates(directory=_WEB_DIR / "templates")
_logger = logging.getLogger("nss_tracker.web")

# Issue #104: 全overlay系ページ共通の自動更新間隔(ミリ秒)。static/overlay-refresh.js
# のdata-interval-ms属性に渡す。対戦相手ランク比較([#100](../issues/100))のみ、
# VS画面確定後できるだけ早く新しい試合の値に切り替わってほしいというユーザーの
# 要望から、他より短い間隔にしている(検知ループ→Webサーバーへの直接イベント
# 通知は行わずDB経由のポーリングのみで実現するため、間隔を短くすることで
# 「ほぼ即時」に近づける方針。#104のモジュールdocstring・issue参照)
_OVERLAY_REFRESH_INTERVAL_MS = 5000
_VS_RANK_COMPARISON_REFRESH_INTERVAL_MS = 1000
# Issue #361: ランク推移グラフの登場アニメーション(match_transition参照)は、実際の
# OBSシーン切り替わりとポーリングでそれに気づくタイミングの間にどうしてもずれが生じる
# (OBSの実ブラウザソースにwindow.obsstudioが注入されるか実機で確認したが、
# `undefined`で利用できなかった)。人間の目に気にならない程度までずれを縮めるため、
# 他ウィジェットの既定5秒より短い500msにする(ローカル1クライアントのみが見る用途の
# ため、ポーリング頻度を上げること自体のコストは無視できる)
_RANK_GRAPH_REFRESH_INTERVAL_MS = 500

# Issue #419: 「次に潜る時間」だけ他ウィジェット(既定5秒)より短くする。
# YouTube Data APIのクォータ対策でチャットのポーリング間隔を10秒へ広げた分
# (youtube_chat._MIN_POLL_INTERVAL_SECONDS)、画面反映までの体感が遅くなる。
# こちらはローカルの自分のサーバーへのポーリングでクォータを消費しないため、
# 短くして遅くなった分を取り戻す(ランク推移グラフの0.5秒と同じ考え方)
_DIVE_TIME_REFRESH_INTERVAL_MS = 1000


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _fetch_matches_count(db_path: Path, session_id: Optional[int] = None) -> dict:
    """試合数・勝ち数・負け数・引き分け数を集計する。

    session_idを指定すると、そのmatches.session_idに絞り込んだ集計になる
    (Issue #94の「配信セッション単位」の勝率表示用)。専用部屋で配信するときも
    その場の結果を見たいため、野良・専用部屋を問わずそのまま含める。

    session_idを省略した場合は累計(全件)集計になるが、Issue #358により
    room_type = 'random'(野良)の試合のみを対象にする(専用部屋の試合を累計
    勝率に混ぜたくないため)。
    """
    conn = _connect(db_path)
    try:
        query = (
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN result = 'win' THEN 1 ELSE 0 END) AS win, "
            "SUM(CASE WHEN result = 'lose' THEN 1 ELSE 0 END) AS lose, "
            "SUM(CASE WHEN result = 'draw' THEN 1 ELSE 0 END) AS draw "
            "FROM matches"
        )
        # Issue #479: 記録対象外の試合は試合そのものが無かったものとして数えない
        query += " WHERE excluded = 0"
        params: tuple = ()
        if session_id is not None:
            query += " AND session_id = ?"
            params = (session_id,)
        else:
            query += " AND room_type = 'random'"
        row = conn.execute(query, params).fetchone()
    finally:
        conn.close()
    return {
        "total": row["total"] or 0,
        "win": row["win"] or 0,
        "lose": row["lose"] or 0,
        "draw": row["draw"] or 0,
    }


_EMPTY_COUNTS = {"total": 0, "win": 0, "lose": 0, "draw": 0}


def _fetch_winrate(db_path: Path) -> dict:
    """配信セッション単位・累計それぞれの試合数・勝ち数・負け数・引き分け数を返す。

    「現在の配信セッション」はsessionsテーブルの最新行(db.fetch_current_session_id、
    main.pyのプロセス起動ごとに1行作られる前提)。セッションが1件も無い場合
    (main.py未起動でDBのみ閲覧している場合等)はsessionを空の集計として返す。
    """
    conn = _connect(db_path)
    try:
        current_session_id = fetch_current_session_id(conn)
    finally:
        conn.close()

    session_counts = (
        _fetch_matches_count(db_path, session_id=current_session_id)
        if current_session_id is not None
        else dict(_EMPTY_COUNTS)
    )
    cumulative_counts = _fetch_matches_count(db_path)
    return {"session": session_counts, "cumulative": cumulative_counts}


def _win_rate_percent(counts: dict) -> Optional[float]:
    """勝率(%)を計算する。試合数0の場合はNoneを返す(表示側で「-」等にする)。"""
    if counts["total"] == 0:
        return None
    return round(counts["win"] / counts["total"] * 100, 1)


def _format_win_rate_text(counts: dict) -> str:
    win_rate = _win_rate_percent(counts)
    return f"{win_rate}%" if win_rate is not None else "-"


def _diverging_bar_fill_percents(counts: dict) -> dict:
    """Issue #339: 得点/アシスト・勝率ウィジェットのダイバージングバー(中心線から
    左=勝ち・右=負けに伸びる)の塗り幅(%)を返す。片側最大50%(全勝/全敗で
    ちょうど半分まで伸びる)とし、「その結果の試合数 / 総試合数 * 50」で計算する。
    引き分けはバー上には描かない(下のW/D/Lテキストのみで示す、Artifactでの
    見た目確認時にユーザーと確定した仕様)。試合数0の場合は両方0%を返す。
    """
    total = counts["total"]
    if total == 0:
        return {"win": 0.0, "lose": 0.0}
    return {
        "win": round(counts["win"] / total * 50, 1),
        "lose": round(counts["lose"] / total * 50, 1),
    }


# Issue #95: ランク推移グラフの対象範囲は「直近N試合」(配信セッションをまたぐ)。
# #94(勝率)・#96/#98(ゴール/アシスト・連勝連敗)は配信セッション単位に絞ったが、
# ランクは長期的な推移を見たい用途のため別の集計単位にした(ユーザーとの相談で決定)。
# 具体的な件数は.envのRANK_GRAPH_MATCH_LIMITで指定する(allなら全期間)。
# Issue #436で、件数はランクが確定した試合だけで数えるようにした(_fetch_rank_history参照)


def _fetch_rank_history(db_path: Path) -> list[dict]:
    """ランク推移グラフ描画に必要な値だけを古い順で返す。

    対象範囲はconfig.get_rank_graph_match_limit()に従う(Noneなら全期間、
    数値ならその件数分の直近の試合のみ)。

    Issue #436: 「直近N試合」はランクが確定した試合(rank_afterが非NULLの野良の試合)
    だけで数える。以前は専用部屋・ランクを賭けない試合も含めた直近N試合を取ってから
    rank_afterがNULLの試合を除いていたため、実際に描く点がNより少なくなっていた。
    各点のmatch_numberは、ランク確定済みの試合を最初の試合から通算で数えた番号
    (1始まり)で、横軸の目盛りにそのまま使う(Nを超えても左端が「1」に戻らない)。

    Issue #464: 各点に`is_current_session`(今回の配信セッションの試合か)を持たせる。
    グラフ上で今回の配信ぶんだけ色を変えるために使う(_render_rank_graph_svg参照)。
    判定の基準は統計タイルの「配信開始時」(_fetch_rank_graph_summary)と同じ
    `fetch_current_session_id()`で、両者が指す境界が必ず一致するようにしている。
    今回の配信でまだランクが確定した試合が無ければ、全点がFalseになり目印も出ない。
    """
    limit = get_rank_graph_match_limit()
    conn = _connect(db_path)
    try:
        rows = fetch_confirmed_rank_matches(conn)
        current_session_id = fetch_current_session_id(conn)
    finally:
        conn.close()
    history = [
        {
            "match_number": number,
            "rank_after": row["rank_after"],
            "league_changed": row["league_changed"],
            "is_current_session": current_session_id is not None and row["session_id"] == current_session_id,
        }
        for number, row in enumerate(rows, start=1)
    ]
    return history if limit is None else history[-limit:]


def _fetch_rank_graph_summary(db_path: Path) -> Optional[dict]:
    """ランク推移グラフの統計欄(現在のランク・最高ランク・配信開始比)に必要な値を返す(Issue #313)。

    グラフ本体(_fetch_rank_history)と異なりRANK_GRAPH_MATCH_LIMITの影響は受けず、
    「現在のランク」「最高ランク」ともDB全体から集計する(ユーザー確認済み)。
    確定済みrank_afterが1件も無ければ、グラフ自体の「データがありません」表示と
    揃えてNoneを返す(呼び出し側は統計欄も出さない)。

    「配信開始時のランク」は、現在の配信セッションで最初にランクを賭けた試合の
    rank_before(Issue #308のチェーン設計により、配信開始前の最後に確定した
    rank_afterと一致する)。今のセッションでまだランクを賭けた試合が無い場合は、
    現在のランクをそのまま配信開始時のランクとみなし、増減を0として扱う
    (ユーザー確認済み)。
    """
    conn = _connect(db_path)
    try:
        current_rank = fetch_latest_rank_after(conn)
        if current_rank is None:
            return None
        max_rank = fetch_max_rank_after(conn)
        session_start_rank = current_rank
        session_id = fetch_current_session_id(conn)
        if session_id is not None:
            for row in fetch_matches_for_session(conn, session_id):
                if row["rank_before"] is not None:
                    session_start_rank = row["rank_before"]
                    break
    finally:
        conn.close()
    return {
        "current_rank": current_rank,
        "max_rank": max_rank,
        "session_start_rank": session_start_rank,
        "delta": current_rank - session_start_rank,
    }


# ランク推移グラフのSVG座標系(viewBox内の論理サイズ)。width/height="100%"で
# 実際の表示サイズ(OBSブラウザソースの矩形)まで引き伸ばす。左右上下でマージンを
# 分けているのは、左に縦軸のラベル・下に横軸のラベル分の余白が必要なため
_RANK_GRAPH_VIEWBOX_WIDTH = 786
# Issue #281で、縦軸の範囲(axis_range)が広いとき目盛り間隔をいきなり広げるより先に
# グラフ自体の縦幅を220px(通常運用)〜350pxの範囲で動的に伸ばす仕組みを追加したが、
# Issue #336で「配信画面で見たときにグラフの大きさが試合ごとに変わって落ち着かない」
# というフィードバックを受け撤廃し、常に350px固定に戻した(範囲が広い場合は従来通り
# 目盛り間隔(_rank_graph_y_tick_step)を広げて対応する、Issue #123の挙動を維持)
_RANK_GRAPH_VIEWBOX_HEIGHT = 350
_RANK_GRAPH_MARGIN_LEFT = 50
_RANK_GRAPH_MARGIN_RIGHT = 20
# タイトル分の余白を含む(_RANK_GRAPH_TITLE参照)。Issue #336でタイトルの文字サイズを
# 拡大したことに合わせて54→58に広げた
_RANK_GRAPH_MARGIN_TOP = 58
_RANK_GRAPH_MARGIN_BOTTOM = 30
_RANK_GRAPH_TITLE = "ランク推移"
# Issue #313: 統計タイル(現在のランク・最高ランク・配信開始比)を表示する場合に
# 追加で確保する高さ。グラフ本体の縦幅(_RANK_GRAPH_VIEWBOX_HEIGHT)とは別枠で
# 上乗せする(目盛り密度の計算に影響させないため)。Issue #336でタイトル・統計タイルの
# 間の余白とラベル文字サイズを拡大したことに合わせて56→66に広げ、さらに実配信画面での
# 確認を経てタイトルと統計タイルの間の余白をもう一段広げたい(隙間36→56)という要望を
# 受けて66→86に広げた
_RANK_GRAPH_SUMMARY_HEIGHT = 86
# 一番左の点がプロット領域の左端(枠)に接しないための余白(px)。右側は
# _rank_graph_x_axis_maxで軸自体の右端(試合番号の上限)を実際の試合数より
# 広げることで余白を作る(縦軸の_rank_graph_y_boundsと同じ考え方)ため、
# 左側だけピクセル単位の余白が別途必要になる(軸の下限を1より前には拡張できないため)
_RANK_GRAPH_LEFT_PADDING = 24
# 横軸(試合番号)の目盛りは、この値の倍数(5, 10, 15, ...)の位置に置く
# (均等に割った本数で置く方式だと間隔が5,5,4,5のようにガタつくため、固定間隔にした。
# ユーザーとの相談で決定)
_RANK_GRAPH_X_TICK_STEP = 5
# Issue #330: 試合数が多い(RANK_GRAPH_MATCH_LIMITを大きく/allにした)場合、5刻みのままだと
# 目盛りの本数が増えすぎて見づらくなるため、試合数がこの件数以上になったら目盛り間隔を
# 10刻みに広げる(ユーザーとの相談で決定)
_RANK_GRAPH_X_TICK_STEP_WIDE = 10
_RANK_GRAPH_X_TICK_STEP_WIDE_THRESHOLD = 70

# Issue #123: 縦軸(ランク値)の目盛り間隔は横軸と異なり固定値にできない。OCR誤読等の
# 外れ値がrank_afterに混ざると縦軸の範囲(_rank_graph_y_bounds)が数百に広がることがあり、
# 間隔1のままだと目盛り線・ラベルが密集して描画自体が崩れる(実データで確認済み、
# 縦軸が1〜412に広がり417本の目盛りが220の高さに詰め込まれた)。目盛りの本数が
# この値を超えないよう、1・2・5・10・20...の「きりの良い」間隔から動的に選ぶ
# (_rank_graph_y_tick_step参照)。通常運用の狭い範囲(数〜十数)では引き続き間隔1のまま。
# _RANK_GRAPH_Y_TICK_MAX_COUNTは_rank_graph_y_tick_stepのデフォルト値としても使うが、
# _render_rank_graph_svg内では実際の高さ(_RANK_GRAPH_VIEWBOX_HEIGHT)から計算した
# 本数を明示的に渡す
_RANK_GRAPH_Y_TICK_MAX_COUNT = 20
_RANK_GRAPH_Y_TICK_STEPS = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000)
# Issue #281で導入した「縦軸の目盛り本数(間隔1のまま)が10本に達したところでグラフの
# 縦幅が上限の350pxになる」密度をそのまま踏襲している(Issue #336で高さ自体は常に
# 350px固定になったため「上限」という位置づけではなくなったが、密度の基準値としては
# 変更する理由が無いため残す)。本数が増えるほど間隔1を保つための必要な高さも増えるため、
# 350px÷(10本-1間隔)を1目盛りあたりのpx数として使う
_RANK_GRAPH_Y_TICK_COUNT_AT_MAX_HEIGHT = 10
_RANK_GRAPH_Y_PX_PER_UNIT = (
    _RANK_GRAPH_VIEWBOX_HEIGHT - _RANK_GRAPH_MARGIN_TOP - _RANK_GRAPH_MARGIN_BOTTOM
) / (_RANK_GRAPH_Y_TICK_COUNT_AT_MAX_HEIGHT - 1)
# Issue #336: 縦軸の範囲(axis_range)が狭いとき、0.5刻みの補助線(rank-graph-gridline-minor、
# ラベル無し)だけでは見栄えが物足りないというフィードバックを受け、範囲がこの値以下のときは
# 0.5刻みも通常の目盛り(ラベル・短い目盛り線付き)として表示するようにした
# (_render_rank_graph_svg参照)。値が大きいほど0.5刻みラベル同士の間隔が狭まり窮屈になる
# ため(axis_range=6で約22px、7で約19pxとプレビューで確認し、7は詰まって見えると
# ユーザーが判断)、余裕を持って読める範囲としてユーザーと相談の上3に決定した
_RANK_GRAPH_Y_HALF_STEP_LABEL_MAX_RANGE = 3

# Issue #361: 試合間シーンへの登場アニメーション(overlay-refresh.jsのsignalモード、
# static/rank_graph.cssのrank-graph-entrance-draw)で折れ線が左から伸びる所要時間(ms)。
# 各点のポップイン(circle要素)のanimation-delayをこの時間内に均等分散させることで、
# 線が実際にその点を通過するタイミングに合わせてポップさせる。CSS側のanimation-duration
# と値を一致させる必要があるため、変更する場合は両方揃えること
_RANK_GRAPH_ENTRANCE_LINE_DRAW_MS = 900


def _rank_graph_y_tick_step(axis_range: int, max_tick_count: float = _RANK_GRAPH_Y_TICK_MAX_COUNT) -> int:
    """縦軸の目盛り間隔を、本数がmax_tick_countを超えないよう動的に決める。"""
    if axis_range <= 0:
        return 1
    raw_step = axis_range / max_tick_count
    for step in _RANK_GRAPH_Y_TICK_STEPS:
        if step >= raw_step:
            return step
    return _RANK_GRAPH_Y_TICK_STEPS[-1]


def _rank_graph_y_bounds(min_value: float, max_value: float) -> tuple[int, int]:
    """縦軸の下限・上限を整数で返す(ユーザーとの相談で決定)。

    一番上・一番下の点が軸の端に接しないよう、実際のデータの最小値より下限を
    必ず小さく、最大値より上限を必ず大きくする(例: 実データが30.3〜32.6なら
    下限30・上限33)。実データがちょうど整数と一致する場合(端に接してしまう)は
    その整数から1つ広げる。
    """
    lower = math.floor(min_value)
    if lower == min_value:
        lower -= 1
    upper = math.ceil(max_value)
    if upper == max_value:
        upper += 1
    return lower, upper


def _rank_graph_x_tick_step(point_count: int) -> int:
    """横軸(試合番号)の目盛り間隔を、試合数に応じて決める(Issue #330)。

    試合数がRANK_GRAPH_X_TICK_STEP_WIDE_THRESHOLD(70)以上になったら10刻みに
    広げ、それ未満は従来通り5刻みのまま。
    """
    if point_count >= _RANK_GRAPH_X_TICK_STEP_WIDE_THRESHOLD:
        return _RANK_GRAPH_X_TICK_STEP_WIDE
    return _RANK_GRAPH_X_TICK_STEP


def _rank_graph_x_axis_max(last_match_number: int, tick_step: int) -> int:
    """横軸(試合番号)の右端の値を返す(ユーザーとの相談で決定、縦軸のbounds拡張と同じ考え方)。

    最新の試合番号(last_match_number)を上回る、tick_stepの倍数に切り上げる
    (例: tick_step=5で23試合なら25)。Issue #436で試合番号が通算になったため、
    表示している点の数ではなく最新の試合番号を渡す(例: 通算114試合目なら120)。

    Issue #331: 以前はちょうど倍数の試合数(例: tick_step=5で20試合)でも
    一番右の点が軸の端に接してしまうことを避けるため、その場合さらに1段
    広げていたが、右側に丸々1目盛り分の空白ができて気になるというフィードバックを
    受けて撤廃した(ユーザー確認済み)。ちょうど倍数の試合数では一番右の点が
    枠の右端に接することを許容する。倍数でない試合数(例: 22試合)は、
    ceil()により従来通り次の倍数まで拡張されるため挙動は変わらない。
    """
    return math.ceil(last_match_number / tick_step) * tick_step


def _rank_graph_x_tick_values(axis_min: int, axis_max: int, tick_step: int) -> list[int]:
    """横軸(試合番号)の目盛りとして表示する試合番号を返す。

    表示している最初の試合(axis_min)を必ず含み(ユーザーとの相談で決定。Issue #436
    以前は常に1だった)、そこにtick_step刻みの値をaxis_max(_rank_graph_x_axis_max
    参照)まで加える。

    Issue #436: axis_minは通算の試合番号のため、tick_stepの倍数のすぐ手前になることが
    ある(例: 17)。そのまま次の倍数(20)も並べるとラベル同士が重なるため、axis_minから
    半目盛り未満しか離れていない倍数は省く(例: 17, 30, 40, ...)。
    """
    first_multiple = (axis_min // tick_step + 1) * tick_step
    if first_multiple - axis_min < tick_step / 2:
        first_multiple += tick_step
    return [axis_min, *range(first_multiple, axis_max + 1, tick_step)]


def _rank_graph_summary_svg(summary: dict, width: int) -> str:
    """統計タイル(現在のランク・最高ランク・配信開始時のランク)3つを横並びで描画する(Issue #313)。

    タイトルとグラフ本体の間、_RANK_GRAPH_SUMMARY_HEIGHT分の帯に収める。
    数値は常に小数第2位まで0埋めで表示する(例: 41.0 -> "41.00"、41.3 -> "41.30")。
    以前は`:g`で末尾の0を落としていたが、整数ぴったりの値が44のように桁数の
    異なる表示になり読みにくいというフィードバックを受けて統一した(ユーザー確認済み)。

    3つ目のタイルは、増減値(delta)だけを大きく出す案だと配信開始時点の
    ランク自体がどこにも残らず分かりにくいというフィードバックを受け、
    配信開始時のランクを他の2タイルと同じ大きさで常に表示し、その右に
    小さく増減値を添える形にした(同じ<text>内のtspanで連結し、text-anchor
    ="middle"がテキスト全体を1つの塊としてセンタリングする性質を利用して
    数値+増減値をまとめて中央寄せしている)。
    """
    current_text = f'{summary["current_rank"]:.2f}'
    max_rank = summary["max_rank"]
    max_text = f"{max_rank:.2f}" if max_rank is not None else "-"
    session_start_text = f'{summary["session_start_rank"]:.2f}'
    delta = summary["delta"]
    delta_text = f"+{delta:.2f}" if delta >= 0 else f"{delta:.2f}"
    if delta > 0:
        delta_class = "rank-graph-stat-delta-up"
    elif delta < 0:
        delta_class = "rank-graph-stat-delta-down"
    else:
        delta_class = "rank-graph-stat-delta-neutral"

    labels = ("現在のランク", "最高ランク", "配信開始時")
    values_svg = (
        f'<tspan class="rank-graph-stat-value">{current_text}</tspan>',
        f'<tspan class="rank-graph-stat-value">{max_text}</tspan>',
        f'<tspan class="rank-graph-stat-value">{session_start_text}</tspan>'
        f'<tspan class="rank-graph-stat-delta {delta_class}" dx="6">{delta_text}</tspan>',
    )
    tile_centers = (width / 6, width / 2, width * 5 / 6)
    parts = []
    for label, value_svg, cx in zip(labels, values_svg, tile_centers):
        parts.append(f'<text x="{cx:.1f}" y="94" text-anchor="middle" class="rank-graph-stat-label">{label}</text>')
        parts.append(f'<text x="{cx:.1f}" y="126" text-anchor="middle">{value_svg}</text>')
    for x in (width / 3, width * 2 / 3):
        parts.append(f'<line x1="{x:.1f}" y1="82" x2="{x:.1f}" y2="124" class="rank-graph-stat-divider" />')
    return "".join(parts)


def _render_rank_graph_svg(history: list[dict], summary: Optional[dict] = None, epoch: int = 0) -> str:
    """ランク推移を、枠・縦横の目盛り付きの折れ線グラフとしてSVG文字列で描画する。

    JS・外部チャートライブラリは使わずサーバー側でSVGを組み立てる(配信環境の
    ネット接続が不安定でも表示が壊れないようにするための方針、ユーザーとの
    相談で決定)。昇格/降格(league_changed)による点の色分けはしない(全て白、
    ユーザーとの相談で決定)。

    Issue #180で「隣り合う試合同士が連続しているとみなせない箇所は点線でつなぐ」
    仕組みを一度導入したが、ユーザーとの相談で常に実線表示に戻した(2026-08-04)。

    Issue #313: summaryを渡すと、タイトルとグラフの間に統計タイル3つ(現在の
    ランク・最高ランク・配信開始比)を描画する(_rank_graph_summary_svg参照)。
    summaryがNone(_fetch_rank_graph_summaryが「データ無し」を返した)の場合は
    従来通り統計欄無しで描画する。データが無い(historyが空)場合でも、summary
    自体は別集計(DB全体からの現在/最高ランク)のため独立して出せることがあり、
    その場合は統計欄だけ表示し「データがありません」は据え置く。

    Issue #361: epochはmatch_transition.get_between_matches_epoch()の値(試合間シーンへ
    切り替わるたびに1ずつ増える、値自体に意味の無い通し番号)。svg要素のdata-epoch属性に
    そのまま埋め込み、overlay-refresh.jsのsignalモード(data-animate-on-change="signal")が
    ポーリング前後でこの値を比較し、変化していれば登場アニメーション用クラスを付与する
    (static/rank_graph.css参照)。呼び出し元(/overlay/rank-graphルート)が省略した場合は
    0のまま(常に変化なしとみなされ、アニメーションは再生されない)。
    """
    width = _RANK_GRAPH_VIEWBOX_WIDTH
    summary_offset = _RANK_GRAPH_SUMMARY_HEIGHT if summary is not None else 0
    summary_svg = _rank_graph_summary_svg(summary, width) if summary is not None else ""
    svg_attrs = f'id="rank-graph-svg" data-animate-on-change="signal" data-epoch="{epoch}"'

    if not history:
        height = _RANK_GRAPH_VIEWBOX_HEIGHT + summary_offset
        svg_open = (
            f'<svg {svg_attrs} viewBox="0 0 {width} {height}" width="100%" height="100%" '
            'xmlns="http://www.w3.org/2000/svg">'
        )
        panel_svg = f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" class="rank-graph-panel" />'
        title_svg = (
            f'<text x="{width / 2}" y="38" text-anchor="middle" class="rank-graph-title">{_RANK_GRAPH_TITLE}</text>'
        )
        empty_y = summary_offset + _RANK_GRAPH_VIEWBOX_HEIGHT / 2
        return (
            f"{svg_open}{panel_svg}{title_svg}{summary_svg}"
            f'<text x="{width / 2}" y="{empty_y:.1f}" text-anchor="middle" class="rank-graph-empty">'
            "データがありません</text></svg>"
        )

    values = [point["rank_after"] for point in history]
    axis_min, axis_max = _rank_graph_y_bounds(min(values), max(values))
    axis_range = axis_max - axis_min

    # Issue #336: 縦幅は常に_RANK_GRAPH_VIEWBOX_HEIGHT固定(以前はaxis_rangeに応じて
    # 220px〜350pxの範囲で動的に決めていたが撤廃した、_RANK_GRAPH_VIEWBOX_HEIGHT参照)。
    # Issue #313: 統計タイル分(summary_offset)はこれとは別枠で上乗せする
    height = _RANK_GRAPH_VIEWBOX_HEIGHT + summary_offset
    svg_open = (
        f'<svg {svg_attrs} viewBox="0 0 {width} {height}" width="100%" height="100%" '
        'xmlns="http://www.w3.org/2000/svg">'
    )
    # 配信画面に重ねたときの視認性対策(Issue #113)。他の要素より先に描画することで
    # 一番背面に来るようにする
    panel_svg = f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" class="rank-graph-panel" />'
    title_svg = f'<text x="{width / 2}" y="38" text-anchor="middle" class="rank-graph-title">{_RANK_GRAPH_TITLE}</text>'

    plot_left, plot_right = _RANK_GRAPH_MARGIN_LEFT, width - _RANK_GRAPH_MARGIN_RIGHT
    plot_top, plot_bottom = _RANK_GRAPH_MARGIN_TOP + summary_offset, height - _RANK_GRAPH_MARGIN_BOTTOM
    plot_width = plot_right - plot_left
    plot_height = plot_bottom - plot_top
    # 一番左の点がプロット領域の左端に接しないよう、内側に寄せた左端を使う
    # (枠・グリッド線自体はplot_leftのまま、軸自体の見た目は変えない)
    points_left = plot_left + _RANK_GRAPH_LEFT_PADDING

    # Issue #436: 横軸は通算の試合番号。左端は表示している最初の試合、右端は最新の
    # 試合番号を目盛り間隔の倍数に切り上げた値(例: 15〜114試合目を表示中なら15〜120)
    x_tick_step = _rank_graph_x_tick_step(len(history))
    x_axis_min = history[0]["match_number"]
    x_axis_max = _rank_graph_x_axis_max(history[-1]["match_number"], x_tick_step)
    # 点が1つだけで、その試合番号がちょうど目盛り間隔の倍数のときは幅が0になるため
    x_axis_span = max(x_axis_max - x_axis_min, 1)

    def x_at(match_number: int) -> float:
        return points_left + (plot_right - points_left) * (match_number - x_axis_min) / x_axis_span

    def y_at(value: float) -> float:
        return plot_top + plot_height * (1 - (value - axis_min) / axis_range)

    # 縦軸目盛り: 横向きのグリッド線+左側にランク値のラベル+横軸と同様の短い目盛り線。
    # ラベル・目盛り自体は整数のみ・間隔は_rank_graph_y_tick_stepで動的に決める
    # (Issue #123、通常運用の狭い範囲では間隔1のまま)。軸の下限・上限自体を実データより
    # 広げてあるため(_rank_graph_y_bounds参照)、一番上・一番下の点は自然に軸の端から離れる。
    # デフォルトの_RANK_GRAPH_Y_TICK_MAX_COUNTではなく、実際のplot_heightから逆算した
    # 本数上限を渡す(Issue #281、summary_offsetの有無でplot_heightが変わるため)
    y_tick_step = _rank_graph_y_tick_step(axis_range, plot_height / _RANK_GRAPH_Y_PX_PER_UNIT)
    y_axis_svg = []
    for tick_value in range(axis_min, axis_max + 1, y_tick_step):
        y = y_at(tick_value)
        y_axis_svg.append(
            f'<line x1="{plot_left}" y1="{y:.1f}" x2="{plot_right}" y2="{y:.1f}" class="rank-graph-gridline" />'
        )
        y_axis_svg.append(
            f'<line x1="{plot_left - 5}" y1="{y:.1f}" x2="{plot_left}" y2="{y:.1f}" class="rank-graph-tick" />'
        )
        y_axis_svg.append(
            f'<text x="{plot_left - 8}" y="{y:.1f}" text-anchor="end" dominant-baseline="middle" '
            f'class="rank-graph-tick-label">{tick_value}</text>'
        )

    # Issue #146: 整数目盛りの間に0.5刻みの補助グリッド線を追加する(ラベル・目盛り線は
    # 増やさない)。目盛り間隔が1のとき(通常運用)だけ追加し、外れ値で間隔が2以上に
    # 広がった場合(_rank_graph_y_tick_step参照)は追加しない(ユーザーとの相談で決定。
    # #136対応後はこの手の外れ値自体が起こりにくくなる見込みのため、実運用上は
    # ほぼ常にこの分岐に入る)
    # Issue #336: さらに、縦軸の範囲が_RANK_GRAPH_Y_HALF_STEP_LABEL_MAX_RANGE以下と
    # 狭いときは、0.5刻みもラベル・短い目盛り線付きの通常の目盛りとして表示する
    # (見た目が物足りないというフィードバックを受けた対応。範囲が広いとラベル同士が
    # 詰まって見えるため、狭い範囲のみに限定している)
    if y_tick_step == 1:
        show_half_step_labels = axis_range <= _RANK_GRAPH_Y_HALF_STEP_LABEL_MAX_RANGE
        for major_value in range(axis_min, axis_max):
            half_value = major_value + 0.5
            y = y_at(half_value)
            if show_half_step_labels:
                y_axis_svg.append(
                    f'<line x1="{plot_left}" y1="{y:.1f}" x2="{plot_right}" y2="{y:.1f}" class="rank-graph-gridline" />'
                )
                y_axis_svg.append(
                    f'<line x1="{plot_left - 5}" y1="{y:.1f}" x2="{plot_left}" y2="{y:.1f}" class="rank-graph-tick" />'
                )
                y_axis_svg.append(
                    f'<text x="{plot_left - 8}" y="{y:.1f}" text-anchor="end" dominant-baseline="middle" '
                    f'class="rank-graph-tick-label">{half_value:g}</text>'
                )
            else:
                y_axis_svg.append(
                    f'<line x1="{plot_left}" y1="{y:.1f}" x2="{plot_right}" y2="{y:.1f}" '
                    'class="rank-graph-gridline-minor" />'
                )

    # 枠(プロット領域を囲む矩形)
    frame_svg = (
        f'<rect x="{plot_left}" y="{plot_top}" width="{plot_width}" height="{plot_height}" '
        'class="rank-graph-frame" />'
    )

    # 横軸目盛り: 縦向きの薄いグリッド線(縦軸のグリッド線と同様)+下側に短い目盛り線+
    # 試合番号のラベル。1試合目を必ず含み、実際の試合数を上回る位置(x_axis_max)まで
    # x_tick_step(通常5、試合数が多い場合は10、Issue #330)刻みで表示する
    x_axis_svg = []
    for match_number in _rank_graph_x_tick_values(x_axis_min, x_axis_max, x_tick_step):
        x = x_at(match_number)
        x_axis_svg.append(
            f'<line x1="{x:.1f}" y1="{plot_top}" x2="{x:.1f}" y2="{plot_bottom}" class="rank-graph-gridline" />'
        )
        x_axis_svg.append(
            f'<line x1="{x:.1f}" y1="{plot_bottom}" x2="{x:.1f}" y2="{plot_bottom + 5}" class="rank-graph-tick" />'
        )
        x_axis_svg.append(
            f'<text x="{x:.1f}" y="{plot_bottom + 18}" text-anchor="middle" class="rank-graph-tick-label">'
            f"{match_number}</text>"
        )

    coords = [(x_at(point["match_number"]), y_at(point["rank_after"])) for point in history]
    point_count = len(coords)

    polyline_points = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    # Issue #313: エリアチャート化。折れ線と同じ座標列を使い、右端・左端からプロット
    # 領域の底辺まで下ろして閉じた多角形にする(線・点より先に描画し背面に敷く)
    area_points = f"{polyline_points} {coords[-1][0]:.1f},{plot_bottom:.1f} {coords[0][0]:.1f},{plot_bottom:.1f}"
    area_svg = [f'<polygon points="{area_points}" class="rank-graph-area" />']
    # Issue #361: pathLength="1000"で実際の座標・長さに関わらずstroke-dasharray/
    # stroke-dashoffsetの基準を1000に正規化する(rank_graph.cssのrank-graph-entrance-draw
    # 参照)。通常表示時(nss-animate-entranceクラス無し)はdasharray/dashoffsetとも
    # CSSで指定していないためこの属性自体は何も見た目に影響しない
    # Issue #464: 今回の配信の試合だけ折れ線・点の色を変える(どこからが今回の配信か
    # 一目で分かるようにするため。複数案をArtifactで比較して決定)。境界をまたぐ線分
    # (直前の試合から1試合目へ繋がる区間)も今回側の色にする。
    #
    # 登場アニメーション(#361)は「折れ線を左から_RANK_GRAPH_ENTRANCE_LINE_DRAW_MSかけて
    # 描く」演出のため、2本に分けたあともその見え方を保つ必要がある。CSS側は両方に
    # 同じアニメーションが当たるので、各区間の長さの割合でanimation-duration/delayを
    # インラインstyleで割り振る(割合の基準は点のstaggerと同じ添字)。分けない場合は
    # インラインstyle自体を付けず、従来と同じ出力にする
    session_start_index = next((i for i, point in enumerate(history) if point.get("is_current_session")), None)
    if session_start_index is None or point_count < 2:
        line_svg = [f'<polyline points="{polyline_points}" class="rank-graph-line" pathLength="1000" />']
    else:
        split = max(session_start_index - 1, 0)
        head_ratio = split / (point_count - 1)
        head_ms = round(head_ratio * _RANK_GRAPH_ENTRANCE_LINE_DRAW_MS)
        line_svg = []
        if split > 0:
            head_points = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords[: split + 1])
            line_svg.append(
                f'<polyline points="{head_points}" class="rank-graph-line" pathLength="1000" '
                f'style="animation-duration:{head_ms}ms" />'
            )
        tail_points = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords[split:])
        line_svg.append(
            f'<polyline points="{tail_points}" class="rank-graph-line rank-graph-line-session" '
            f'pathLength="1000" style="animation-duration:'
            f'{_RANK_GRAPH_ENTRANCE_LINE_DRAW_MS - head_ms}ms;animation-delay:{head_ms}ms" />'
        )

    # Issue #361: 登場アニメーション再生時、折れ線が実際にその点を通過するタイミングに
    # 合わせて各点をポップさせるため、点ごとにanimation-delayを均等分散させる
    # (_RANK_GRAPH_ENTRANCE_LINE_DRAW_MS参照)。通常表示時はanimation自体が発火しない
    # (rank_graph.css参照)ためこの属性も見た目に影響しない
    markers = [
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" '
        f'class="rank-graph-point{" rank-graph-point-session" if history[i].get("is_current_session") else ""}" '
        f'style="animation-delay:{round(i / (point_count - 1) * _RANK_GRAPH_ENTRANCE_LINE_DRAW_MS) if point_count > 1 else 0}ms" />'
        for i, (x, y) in enumerate(coords)
    ]

    return (
        f"{svg_open}{panel_svg}{title_svg}{summary_svg}"
        f"{''.join(y_axis_svg)}"
        f"{frame_svg}"
        f"{''.join(x_axis_svg)}"
        f"{''.join(area_svg)}"
        f"{''.join(line_svg)}"
        f"{''.join(markers)}"
        "</svg>"
    )


def _aggregate_goal_stats(rows: list[sqlite3.Row]) -> list[dict]:
    """ゴールの生データ(scorer_name/assist_name)から、許可リストプレイヤー別の
    得点数・アシスト数・関与数(得点+アシスト)を集計する(Issue #96)。

    許可リスト外の名前(GOAL_RECORD_MODE=all/allowlistで相手チームの名前等が
    そのまま保存されている場合がある)は集計対象から除外する(ユーザーとの
    相談で決定)。関与数の多い順(同数の場合は得点数の多い順、それも同じなら
    名前順)に並べて返す。

    Issue #271: 許可リストプレイヤーは`rows`に1件もゴールが無くても常に
    0件(得点0・アシスト0)として結果に含める。ゴールがまだ無い状態と
    「表示すべきデータが無い」状態(許可リストが未設定)を区別するため。
    """
    counts: dict[str, dict[str, int]] = {name: {"goals": 0, "assists": 0} for name in get_allowed_players()}
    for row in rows:
        scorer_name = row["scorer_name"]
        if scorer_name and is_allowed_player(scorer_name):
            counts[scorer_name]["goals"] += 1
        assist_name = row["assist_name"]
        if assist_name and is_allowed_player(assist_name):
            counts[assist_name]["assists"] += 1

    players = [
        {"name": name, "goals": c["goals"], "assists": c["assists"], "involvement": c["goals"] + c["assists"]}
        for name, c in counts.items()
    ]
    players.sort(key=lambda p: (-p["involvement"], -p["goals"], p["name"]))
    return players


def _fetch_goal_stats(db_path: Path) -> list[dict]:
    """現在の配信セッションのゴール/アシスト統計を、プレイヤー別に集計して返す。

    配信セッションが1件も無い場合(main.py未起動でDBのみ閲覧している場合等)も
    ゴール0件として扱い、許可リストプレイヤーを0件で返す(Issue #271、
    `_aggregate_goal_stats`参照)。許可リスト自体が空の場合のみ空リストになる。
    """
    conn = _connect(db_path)
    try:
        session_id = fetch_current_session_id(conn)
        rows = fetch_goals_for_session(conn, session_id) if session_id is not None else []
    finally:
        conn.close()
    return _aggregate_goal_stats(rows)


def _summarize_vs_slot_ranks(rows: list[sqlite3.Row]) -> dict:
    """1チーム分のvs_slot_ranks(最大4スロット)を、統一スケールでの合計値に集計する。

    合計に含められた人数(known_count)・含められなかった人数(unknown_count、
    B~E帯・読み取り失敗)も合わせて返す。全スロットが不明な場合、totalはNone。
    """
    converted_values = []
    unknown_count = 0
    for row in rows:
        value = convert_rank_tier_to_unified_scale(row["rank_tier_label"], row["rank_tier"])
        if value is None:
            unknown_count += 1
        else:
            converted_values.append(value)
    return {
        "total": sum(converted_values) if converted_values else None,
        "known_count": len(converted_values),
        "unknown_count": unknown_count,
    }


_DEFAULT_TEAM_COLOR = "#666666"  # チームカラーが未検知・分類できない場合のフォールバック(ニュートラルな灰色)

# Issue #424: detection/team_color.pyがVS画面から実測した色をそのまま表示するのではなく、
# 「青系」「ピンク系」の2つの固定色に分類してから表示する。実測値をそのまま使う方式
# (Issue #113)は、ROIが名前タグから外れた瞬間に芝生の緑がそのまま配信画面に出てしまう
# 弱点があった(ランクバッジの有無で名前タグの位置が42pxずれ、バッジの無い試合では
# ROIが完全に芝生へ落ちる。detection/team_color.py参照)。
#
# 表示に使う固定色は、正しくサンプリングできている試合でDBに最も多く入っている値
# (青系22件・ピンク系25件)をそのまま採用しているため、正常な試合では見た目が変わらない。
_TEAM_COLOR_BLUE = "#20d0f6"
_TEAM_COLOR_PINK = "#f059cb"

# (色相の下限, 色相の上限, 表示に使う固定色)。色相は度(0〜360)。
# fixture 5枚と専用部屋配信の実フレーム8枚から、名前タグバーを正しく捉えた位置の色を
# 採取した実測は以下のとおり(OpenCVの0〜179スケール。度に直すと2倍):
#   青系  : 色相 94〜101(=188〜202度)、彩度 194〜255、明度 247〜253
#   ピンク系: 色相 156〜167(=312〜334度)、彩度 142〜173、明度 242〜254
#   芝生(誤検知): 色相 31〜67(=62〜134度)、彩度 78〜121、明度 145〜220
# 青とピンクの間は色相で55(=110度)空いており、芝生も最も近い青の下端から27(=54度)
# 離れている。上下に約9〜11(=18〜22度)のマージンを取ってこの帯にした。
_TEAM_COLOR_HUE_BANDS = (
    (170.0, 220.0, _TEAM_COLOR_BLUE),
    (290.0, 350.0, _TEAM_COLOR_PINK),
)
# 色相が意味を持たないほぼ無彩色の値を弾くための下限(OpenCVスケールの60/255・100/255)。
# 芝生は色相だけで弾けるため、この下限自体は緩くてよい。逆に、ROIが名前タグの端に
# 半分だけかかって色が混ざった値(実データではid=3/15/16の#a66a97、彩度92)は、
# 色相がピンクの帯に十分入っているため、この下限で落とさず救えるようにしてある
_TEAM_COLOR_MIN_SATURATION = 60 / 255
_TEAM_COLOR_MIN_VALUE = 100 / 255


def _parse_hex_color(value: str) -> Optional[tuple[int, int, int]]:
    """hex文字列("#rrggbb"形式)を(R, G, B)に変換する。解釈できなければNoneを返す。"""
    text = value.strip()
    if len(text) != 7 or not text.startswith("#"):
        return None
    try:
        return int(text[1:3], 16), int(text[3:5], 16), int(text[5:7], 16)
    except ValueError:
        return None


def _normalize_team_color(sampled: Optional[str]) -> str:
    """VS画面から実測したチームカラーを、表示に使う固定色に分類する(Issue #424)。

    色相が_TEAM_COLOR_HUE_BANDSのいずれかに入っていればその固定色を、入っていない
    (芝生等を拾った)場合や彩度・明度が低すぎて色相が意味を持たない場合、そもそも
    実測値が無い場合は_DEFAULT_TEAM_COLOR(灰色)を返す。

    ROIが名前タグの端に半分だけかかった場合でも、バーの色が半分以上乗っていれば
    色相は保たれて正しく分類され、それ未満なら彩度・色相が崩れて灰色側に落ちる。
    青とピンクを取り違える混合比が存在しないことは実測色での検証で確認済み
    (Issue #424のコメント参照)。そのためROIの位置ずれは「たまに灰色になる」という
    劣化にしかならず、配信画面に誤った色が出ることはない。
    """
    rgb = _parse_hex_color(sampled) if sampled else None
    if rgb is None:
        return _DEFAULT_TEAM_COLOR
    hue, saturation, value = colorsys.rgb_to_hsv(*(channel / 255 for channel in rgb))
    if saturation < _TEAM_COLOR_MIN_SATURATION or value < _TEAM_COLOR_MIN_VALUE:
        return _DEFAULT_TEAM_COLOR
    degrees = hue * 360
    for lower, upper, color in _TEAM_COLOR_HUE_BANDS:
        if lower <= degrees <= upper:
            return color
    return _DEFAULT_TEAM_COLOR


def _fetch_vs_rank_comparison(db_path: Path) -> Optional[dict]:
    """直近VS画面スナップショットから、自チーム・相手チームそれぞれの統一スケール合計を算出する。

    Issue #145: 試合結果確定(matches/vs_slot_ranks)を待たず、VS画面確定を検知した
    瞬間に書き込まれるvs_rank_snapshots/vs_rank_snapshot_slots(state.match_state.
    MatchStateMachine.pop_vs_screen_event、main.py._record_vs_screen_event参照)を
    見る。スナップショットが1件も無い、またはスロット行が無い場合(直近の試合で
    VS画面を見逃した場合等、main.py._record_match_resultが空スナップショットを
    書き込む)はNoneを返す。チームカラー(Issue #113)もスナップショットに含まれる
    ため、あわせてここで返す。ただし実測値をそのまま返すのではなく、
    _normalize_team_color()で青系/ピンク系の固定色に分類してから返す(Issue #424)。

    Issue #359: 現在の配信セッション(db.fetch_current_session_id、_fetch_winrateと
    同じパターン)のスナップショットのみを対象にする。配信セッション開始直後、
    まだ今回のセッションでVS画面を検知していない間は、前回配信の値を初期表示として
    引きずらずNoneを返す(呼び出し元は既存の「スナップショットが1件も無い」場合と
    同じ"-"表示フォールバックに乗る)。
    """
    conn = _connect(db_path)
    try:
        current_session_id = fetch_current_session_id(conn)
        snapshot = fetch_latest_vs_rank_snapshot(conn, session_id=current_session_id)
        if snapshot is None:
            return None
        rows = fetch_vs_rank_snapshot_slots(conn, snapshot["id"])
    finally:
        conn.close()
    if not rows:
        return None
    mine_rows = [row for row in rows if row["side"] == "mine"]
    opponent_rows = [row for row in rows if row["side"] == "opponent"]
    return {
        "mine": _summarize_vs_slot_ranks(mine_rows),
        "opponent": _summarize_vs_slot_ranks(opponent_rows),
        "mine_team_color": _normalize_team_color(snapshot["mine_team_color"]),
        "opponent_team_color": _normalize_team_color(snapshot["opponent_team_color"]),
    }


def _format_vs_rank_value(summary: dict) -> str:
    """統一スケール合計を、数値のみの短いテキストに整形する(不明人数等は含めない)。

    このウィジェットは試合中(ゲーム画面が全画面の間)ゲーム映像に重ねて常時表示する
    想定のため、他のウィジェットと異なり文字数を極力減らす(ユーザーとの相談で決定、
    Issue #100)。値が無い場合(不明人数のみ等)は、直近スナップショット自体が無い
    場合の表示("-" VS "-")と表記を揃えるため"-"を返す(Issue #113、Issue #276で
    "none"から変更)。
    """
    return str(summary["total"]) if summary["total"] is not None else "-"


# Issue #99: 直近試合結果ログの対象範囲は#95(ランク推移グラフ)と同じく
# 「配信セッションをまたいだ直近N試合」。表示件数は固定値(ユーザーとの相談で決定、
# #95のRANK_GRAPH_MATCH_LIMITと異なり.env化はしない)
MATCH_LOG_LIMIT = 10
_MATCH_RESULT_LETTERS = {"win": "W", "lose": "L", "draw": "D"}
# Issue #262: 実際のサッカーの勝敗表示で見るような色分けバッジにする。dataviz skillの
# status palette(good/critical、`references/palette.md`参照)を流用し、win=good・
# lose=criticalに割り当てる。draw(引き分け)はstatus paletteに該当する状態が無いため、
# 同skillの「Muted (axis/labels)」トーン(勝敗どちらでもない中間色、ライト/ダーク共通)を使う
_MATCH_RESULT_BADGE_COLORS = {"win": "#0ca30c", "lose": "#d03b3b", "draw": "#898781"}
# Issue #262: 一番古い試合のバッジをこの不透明度から始め、新しい方の半分は
# フェードさせず常にopacity 1.0で表示する(古い方の半分だけ徐々に暗くする、
# ユーザーとの相談で決定。2026-08-07)。
_MATCH_LOG_OLDEST_OPACITY = 0.5


# Issue #422: 現在の野良/専用部屋設定(config.get_room_type)が未選択(None)の場合に
# 野良として扱うための既定値。起動確認ゲート(Issue #379)を通る前や、
# scripts/run_web_dashboard.pyでWebだけ起動した場合に該当する。検知ループは
# ゲートを通るまで始まらないため、実際に試合が記録される時点では必ず選択済みになる
_DEFAULT_MATCH_LOG_ROOM_TYPE = "random"
_PRIVATE_ROOM_TYPE = "private"


def _fetch_match_log(db_path: Path, limit: int = MATCH_LOG_LIMIT) -> list[str]:
    """直近limit件の試合結果('win'/'lose'/'draw')を古い順で返す。

    Issue #422: 現在の野良/専用部屋設定(config.get_room_type)と同じroom_typeの試合
    だけを対象にする。以前は絞り込みを一切しておらず、専用部屋で配信した翌回に野良へ
    切り替えると前回の専用部屋の勝敗バッジが残ったまま表示されていた(Issue #358では
    「その場の結果を見たい」という理由でこのウィジェットを対象外にしていたが、
    配信をまたいだ混入までは想定できていなかった)。

    野良と専用部屋で対象期間が異なる(ユーザーとの相談で決定):

    - 野良('random')・未選択(None): 配信セッションをまたいだ直近limit件
      (Issue #99の当初方針をそのまま維持する)
    - 専用部屋('private'): 今回の配信セッションの試合のみ。「その場の結果を見たい」のが
      目的のため、前回以前の専用部屋配信の結果まで混ざると意味が薄れる

    専用部屋で、今回の配信セッションがまだ無い(sessionsテーブルが空)場合は空リストを
    返す。呼び出し元(/overlay/match-log)はバッジ0件のときパネルごと描画しないため、
    専用部屋配信の開始直後は何も表示されない状態から始まる。
    """
    room_type = get_room_type() or _DEFAULT_MATCH_LOG_ROOM_TYPE
    conn = _connect(db_path)
    try:
        session_id = None
        if room_type == _PRIVATE_ROOM_TYPE:
            session_id = fetch_current_session_id(conn)
            if session_id is None:
                return []
        rows = fetch_recent_matches(conn, limit, room_type=room_type, session_id=session_id)
    finally:
        conn.close()
    return [row["result"] for row in rows]


def _build_match_log_badges(results: list[str]) -> list[dict]:
    """試合結果のリストを、テンプレートで色分けバッジとして描画するための一覧に変換する。

    各要素は{"letter": "W", "color": "#0ca30c", "opacity": 1.0}のように、文字
    (_MATCH_RESULT_LETTERS)・背景色(_MATCH_RESULT_BADGE_COLORS)・不透明度をまとめたもの。
    色・不透明度とも固定のロジックからしか選ばれないため(任意の文字列をHTML/CSSに
    そのまま埋め込むインジェクションの心配はない)。

    不透明度は前半(古い方)と後半(新しい方)で扱いが異なる。件数(count)の
    前半count // 2件(fade_count)だけが対象で、一番古い(先頭)を
    _MATCH_LOG_OLDEST_OPACITYから始め、fade_countの終端(=後半の境界)で
    ちょうど1.0に達するよう線形に濃くする。後半(fade_count件目以降、最新側)は
    フェードさせず常にopacity 1.0で表示する(ユーザーとの相談で決定。
    「新しい方はくっきり、古い方だけ徐々に薄く」という要望から)。
    fade_countが1件のみの場合(全体が2〜3件程度の少数時)は線形補間のための
    2点目が無いため、その1件はそのまま_MATCH_LOG_OLDEST_OPACITYにする。
    """
    count = len(results)
    fade_count = count // 2
    badges = []
    for index, result in enumerate(results):
        if index >= fade_count:
            opacity = 1.0
        elif fade_count == 1:
            opacity = _MATCH_LOG_OLDEST_OPACITY
        else:
            opacity = _MATCH_LOG_OLDEST_OPACITY + (1.0 - _MATCH_LOG_OLDEST_OPACITY) * index / (fade_count - 1)
        badges.append(
            {
                "letter": _MATCH_RESULT_LETTERS[result],
                "color": _MATCH_RESULT_BADGE_COLORS[result],
                "opacity": round(opacity, 2),
            }
        )
    return badges


def _fetch_rank_delta_distribution(db_path: Path) -> dict:
    """勝ち試合のランク増加量・負け試合のランク減少量を集計する。

    集計対象は.envのRANK_DELTA_DISTRIBUTION_SCOPEで切り替える(Issue #101):
    "session"なら現在の配信セッションのみ、"all"なら累計(全期間)。
    Issue #101: 「勝ったのにあまり増えていない」「負けた時は勝った時より明らかに
    多く減っている」という非対称性を絶対値ベースで直接比較できるようにするため、
    負け試合の変化量は絶対値にして返す(ユーザーとの相談で決定。符号を揃えず
    そのまま返すと、勝ちが正・負けが負の値になり単純な大小比較がしづらいため)。
    draw(引き分け)、rank_before/rank_afterのいずれかがNULLの試合は対象外。
    "session"指定時に配信セッションが1件も無い場合は両方とも空リストを返す。

    Issue #463: **味方が抜けて人数差があった試合(matches.player_shortage、#462)は
    集計から除外する。** ゲーム内容とは別の理由でゲージが動かなかった試合であり、
    増減の分布に混ぜる意味が無いため(ユーザーとの相談で決定)。一方、合計ランク差が
    大きかったことによるΔ=0は正当な試合結果なので含めたままにし、外れ値かどうかは
    1.5×IQRの判定に任せる。
    """
    scope = get_rank_delta_distribution_scope()
    conn = _connect(db_path)
    try:
        if scope == "all":
            rows = fetch_all_matches(conn)
        else:
            session_id = fetch_current_session_id(conn)
            if session_id is None:
                return {"win": [], "lose": []}
            rows = fetch_matches_for_session(conn, session_id)
    finally:
        conn.close()

    win_deltas: list[float] = []
    lose_deltas: list[float] = []
    for row in rows:
        if row["rank_before"] is None or row["rank_after"] is None:
            continue
        if row["player_shortage"] or row["excluded"]:
            continue
        delta = row["rank_after"] - row["rank_before"]
        if row["result"] == "win":
            win_deltas.append(delta)
        elif row["result"] == "lose":
            lose_deltas.append(abs(delta))
    return {"win": win_deltas, "lose": lose_deltas}


def _percentile(sorted_values: list[float], pct: float) -> float:
    """線形補間によるパーセンタイル値を返す(numpyのデフォルト'linear'法相当)。

    sorted_valuesは昇順ソート済み・1件以上であること。
    """
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * (pct / 100)
    lower_index, upper_index = math.floor(rank), math.ceil(rank)
    if lower_index == upper_index:
        return sorted_values[int(rank)]
    fraction = rank - lower_index
    return sorted_values[lower_index] + (sorted_values[upper_index] - sorted_values[lower_index]) * fraction


def _compute_box_stats(values: list[float]) -> Optional[dict]:
    """箱ひげ図に必要な統計値(最小・第1四分位・中央値・第3四分位・最大・平均)を返す。

    値が1件も無い場合はNoneを返す。

    Issue #463: あわせて外れ値を考慮した表示に必要な値も返す。外れ値の判定は
    **Tukeyの1.5×IQR**(`Q1 - 1.5×IQR`より下、`Q3 + 1.5×IQR`より上)で、箱ひげ図の
    世界標準かつ試合数が増えても自動で追従するという理由で採用した(パーセンタイル
    (5%〜95%)は常に一定割合が外れ値になってしまうため、固定閾値は帯が変わると
    再調整が必要になるためいずれも不採用、ユーザーとの相談で決定):

    - `whisker_min`/`whisker_max`: フェンスの内側に収まる実測値の最小・最大
      (外れ値を除いたヒゲの両端)
    - `outliers`: フェンスの外側にある実測値(昇順、重複はそのまま残す)

    箱(Q1〜Q3)・中央値は両方の表示で共通のため、切り替えても動かない。
    """
    if not values:
        return None
    sorted_values = sorted(values)
    q1 = _percentile(sorted_values, 25)
    q3 = _percentile(sorted_values, 75)
    iqr = q3 - q1
    lower_fence, upper_fence = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    inliers = [v for v in sorted_values if lower_fence <= v <= upper_fence]
    outliers = [v for v in sorted_values if v < lower_fence or v > upper_fence]
    # 全件が外れ値になることは1.5×IQRの定義上ありえない(Q1〜Q3は必ずフェンスの
    # 内側にあるため)が、念のためinliersが空の場合は全データ側にフォールバックする
    if not inliers:
        inliers, outliers = sorted_values, []
    return {
        "min": sorted_values[0],
        "q1": q1,
        "median": _percentile(sorted_values, 50),
        "q3": q3,
        "max": sorted_values[-1],
        "mean": sum(values) / len(values),
        "whisker_min": inliers[0],
        "whisker_max": inliers[-1],
        "outliers": outliers,
    }


# 勝敗別ランク増減分布グラフのSVG座標系。数直線(横軸)を下側に描き、その上に
# 「勝ち」「負け」2段の横向き箱ひげ図を積む(縦に2段並べる)構成にする
# (ユーザーとの相談で決定)。原点は常に0で、正の方向(右)にのみ伸ばす
# (負け側もabsで正の値にしてあるため、軸は0〜最大値のみで足りる)
_BOX_PLOT_VIEWBOX_WIDTH = 779
_BOX_PLOT_VIEWBOX_HEIGHT = 160
# Issue #336: 「増加」「減少」ラベル(24px)とプロット領域の間が窮屈に見えるという
# フィードバックを受け、ラベルの右端からプロット領域左端までの間隔を8px→18pxに広げた
# (_BOX_PLOT_ROW_LABEL_GAP参照)。ラベル文字自体が左にはみ出さないよう、
# MARGIN_LEFTも60→70に広げている。さらに実配信画面での確認を経て、パネル背景の
# 左端からラベルまでの余白も窮屈というフィードバックを受け70→90に広げた
_BOX_PLOT_MARGIN_LEFT = 90
_BOX_PLOT_MARGIN_RIGHT = 30
# タイトル分の余白を含む(_BOX_PLOT_TITLE参照)。Issue #336でタイトルの文字サイズを
# 拡大したことに合わせて49→53に広げた
_BOX_PLOT_MARGIN_TOP = 53
_BOX_PLOT_MARGIN_BOTTOM = 30
_BOX_PLOT_TITLE = "ランク増減分布"
_BOX_PLOT_ROW_HEIGHT_RATIO = 0.5  # 各段の高さのうち箱ひげ図本体が占める割合
# Issue #278: 「増加」「減少」ラベルの文字サイズを上げたのに合わせ、win/lose
# 2段が詰まって見えないよう段の間に明示的な余白を設ける(ユーザーとの相談で決定)
_BOX_PLOT_ROW_GAP = 10
# Issue #336: 「増加」「減少」ラベルの右端からプロット領域左端(plot_left)までの間隔。
# 以前はY軸目盛りラベルと同じ8pxを流用していたが、ラベル文字が24pxと大きいため
# 窮屈に見えるというフィードバックを受け広げた
_BOX_PLOT_ROW_LABEL_GAP = 18
# 横軸(数直線)の目盛りは、この値の倍数(0.1, 0.2, 0.3, ...)の位置に固定間隔で置く
# (#99の横軸と同じ考え方。ユーザーとの相談で決定)
_BOX_PLOT_X_TICK_STEP = 0.1
_BOX_PLOT_ROWS = (("win", "増加"), ("lose", "減少"))


def _rank_delta_axis_max(stats_by_category: dict) -> float:
    """横軸(数直線)の右端の値を返す。

    実データの最大値を必ず上回る、_BOX_PLOT_X_TICK_STEPの倍数にする(一番右の
    値が軸の端に接しないようにするため、#95のランク推移グラフの軸拡張と同じ
    考え方)。データが1件も無い場合は_BOX_PLOT_X_TICK_STEPを返す(空のグラフ
    でも軸自体は描画できるようにする)。
    """
    max_values = [stats["max"] for stats in stats_by_category.values() if stats is not None]
    if not max_values:
        return _BOX_PLOT_X_TICK_STEP
    # 浮動小数点誤差を避けるため、目盛り単位の整数(何個分の0.1か)で計算してから戻す
    raw_max = max(max_values)
    steps = math.floor(raw_max / _BOX_PLOT_X_TICK_STEP + 1e-9)
    return round((steps + 1) * _BOX_PLOT_X_TICK_STEP, 10)


def _render_rank_delta_box_plot_svg(win_values: list[float], lose_values: list[float]) -> str:
    """勝ち試合の増加量・負け試合の減少量(絶対値)を、横向きの箱ひげ図2段でSVG描画する。

    JS・外部チャートライブラリは使わずサーバー側でSVGを組み立てる(#95と同じ方針)。

    Issue #463: ヒゲは**1.5×IQRのフェンスの内側**までにし、フェンスの外側の実測値は
    中抜きの丸で描く(Tukeyの箱ひげ図の標準的な作法)。**横軸はフェンスではなく
    実データの最大値から決める**ため、外れ値の丸も必ず軸の内側に収まる。

    平均マーカーは**外れ値を含めた全体の平均**を使う。外れ値を丸で表示していて
    隠していない以上、「1試合あたり平均どれくらい動くか」は外れ値の試合も含めた値に
    すべきという判断による(ユーザーとの相談で決定)。
    """
    width, height = _BOX_PLOT_VIEWBOX_WIDTH, _BOX_PLOT_VIEWBOX_HEIGHT
    stats_by_category = {"win": _compute_box_stats(win_values), "lose": _compute_box_stats(lose_values)}
    svg_open = f'<svg viewBox="0 0 {width} {height}" width="100%" height="100%" xmlns="http://www.w3.org/2000/svg">'
    # 配信画面に重ねたときの視認性対策(Issue #113)。他の要素より先に描画することで
    # 一番背面に来るようにする
    panel_svg = f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" class="rank-delta-panel" />'
    title_svg = f'<text x="{width / 2}" y="36" text-anchor="middle" class="rank-delta-title">{_BOX_PLOT_TITLE}</text>'

    if stats_by_category["win"] is None and stats_by_category["lose"] is None:
        return (
            f"{svg_open}{panel_svg}{title_svg}"
            f'<text x="{width / 2}" y="{height / 2}" text-anchor="middle" class="rank-delta-empty">'
            "データがありません</text></svg>"
        )

    plot_left, plot_right = _BOX_PLOT_MARGIN_LEFT, width - _BOX_PLOT_MARGIN_RIGHT
    plot_top, plot_bottom = _BOX_PLOT_MARGIN_TOP, height - _BOX_PLOT_MARGIN_BOTTOM
    axis_max = _rank_delta_axis_max(stats_by_category)

    def x_at(value: float) -> float:
        return plot_left + (plot_right - plot_left) * value / axis_max

    # 横軸目盛り: 縦向きの薄いグリッド線+下側に短い目盛り線+数値ラベル。
    # axis_maxは_BOX_PLOT_X_TICK_STEPの倍数になるよう構成済みなので、0から
    # axis_maxまで単純に刻んでいけば必ず右端がちょうど目盛りに乗る
    axis_svg = []
    tick_count = round(axis_max / _BOX_PLOT_X_TICK_STEP) + 1
    for i in range(tick_count):
        tick_value = round(i * _BOX_PLOT_X_TICK_STEP, 10)
        x = x_at(tick_value)
        axis_svg.append(
            f'<line x1="{x:.1f}" y1="{plot_top}" x2="{x:.1f}" y2="{plot_bottom}" class="rank-delta-gridline" />'
        )
        axis_svg.append(
            f'<line x1="{x:.1f}" y1="{plot_bottom}" x2="{x:.1f}" y2="{plot_bottom + 5}" class="rank-delta-tick" />'
        )
        axis_svg.append(
            f'<text x="{x:.1f}" y="{plot_bottom + 18}" text-anchor="middle" class="rank-delta-tick-label">'
            f"{tick_value:.1f}</text>"
        )

    total_row_gap = _BOX_PLOT_ROW_GAP * (len(_BOX_PLOT_ROWS) - 1)
    row_height = (plot_bottom - plot_top - total_row_gap) / len(_BOX_PLOT_ROWS)
    box_height = row_height * _BOX_PLOT_ROW_HEIGHT_RATIO

    rows_svg = []
    for index, (category, category_label) in enumerate(_BOX_PLOT_ROWS):
        row_top = plot_top + index * (row_height + _BOX_PLOT_ROW_GAP)
        row_center_y = row_top + row_height / 2
        rows_svg.append(
            f'<text x="{plot_left - _BOX_PLOT_ROW_LABEL_GAP}" y="{row_center_y:.1f}" text-anchor="end" '
            f'dominant-baseline="middle" class="rank-delta-row-label">{category_label}</text>'
        )
        stats = stats_by_category[category]
        if stats is None:
            continue
        box_top, box_bottom = row_center_y - box_height / 2, row_center_y + box_height / 2
        # Issue #463: ヒゲはフェンスの内側の実測値まで(外れ値は別途丸で描く)。
        # 平均は外れ値を含めた全体の平均を使う
        min_x, q1_x, median_x, q3_x, max_x, mean_x = (
            x_at(stats["whisker_min"]),
            x_at(stats["q1"]),
            x_at(stats["median"]),
            x_at(stats["q3"]),
            x_at(stats["whisker_max"]),
            x_at(stats["mean"]),
        )
        css_class = f"rank-delta-{category}"
        # ひげ(最小〜第1四分位、第3四分位〜最大)+ 両端のキャップ
        rows_svg.append(
            f'<line x1="{min_x:.1f}" y1="{row_center_y:.1f}" x2="{q1_x:.1f}" y2="{row_center_y:.1f}" '
            f'class="rank-delta-whisker {css_class}" />'
        )
        rows_svg.append(
            f'<line x1="{q3_x:.1f}" y1="{row_center_y:.1f}" x2="{max_x:.1f}" y2="{row_center_y:.1f}" '
            f'class="rank-delta-whisker {css_class}" />'
        )
        rows_svg.append(
            f'<line x1="{min_x:.1f}" y1="{box_top:.1f}" x2="{min_x:.1f}" y2="{box_bottom:.1f}" '
            f'class="rank-delta-cap {css_class}" />'
        )
        rows_svg.append(
            f'<line x1="{max_x:.1f}" y1="{box_top:.1f}" x2="{max_x:.1f}" y2="{box_bottom:.1f}" '
            f'class="rank-delta-cap {css_class}" />'
        )
        # 箱(第1四分位〜第3四分位)
        rows_svg.append(
            f'<rect x="{min(q1_x, q3_x):.1f}" y="{box_top:.1f}" width="{abs(q3_x - q1_x):.1f}" '
            f'height="{box_height:.1f}" class="rank-delta-box {css_class}" />'
        )
        # 中央値(箱の中の縦線)
        rows_svg.append(
            f'<line x1="{median_x:.1f}" y1="{box_top:.1f}" x2="{median_x:.1f}" y2="{box_bottom:.1f}" '
            'class="rank-delta-median" />'
        )
        # 平均(丸マーカー)
        rows_svg.append(
            f'<circle cx="{mean_x:.1f}" cy="{row_center_y:.1f}" r="4" '
            'class="rank-delta-mean" />'
        )
        # Issue #463: 外れ値(フェンスの外側の実測値)を中抜きの丸で描く
        for outlier in stats["outliers"]:
            rows_svg.append(
                f'<circle cx="{x_at(outlier):.1f}" cy="{row_center_y:.1f}" r="5" '
                f'class="rank-delta-outlier {css_class}" />'
            )

    return f"{svg_open}{panel_svg}{title_svg}{''.join(axis_svg)}{''.join(rows_svg)}</svg>"


# Issue #257: /adminページに表示する各overlayウィジェットへのリンク一覧の表示ラベル。
# キーは実際に登録されているoverlayルートのパス。リンク自体は_overlay_widget_links()が
# create_app()に実際に登録されたルート(app.routes)から機械的に集めるため、パスを
# ここやテンプレート側に別途書き写す必要は無い。表示ラベルのみここで個別に管理し、
# 新しいoverlayルートを追加した際にこの辞書への追記を忘れると、_overlay_widget_links()が
# 起動時(create_app呼び出し時)にRuntimeErrorで気づける設計にした
_OVERLAY_WIDGET_LABELS = {
    "/overlay/goal-stats-winrate": "ゴール/アシスト統計・勝率",
    "/overlay/rank-graph": "ランク推移グラフ",
    "/overlay/match-log": "直近試合結果ログ",
    "/overlay/vs-rank-comparison": "対戦相手ランク比較",
    "/overlay/rank-delta-distribution": "ランク増減分布",
    "/overlay/dive-time": "次に潜る時間",
    "/overlay/clock": "時計",
    "/overlay/arena": "アリーナ 配信の枠",
}


def _overlay_widget_links(app: FastAPI) -> list[dict]:
    """登録済みの/overlay/xxxルートから、/adminページ用のリンク一覧を組み立てる。

    パスはapp.routesから実際に登録されたものを集めるため、新しいoverlayルートを
    追加すれば自動的にリンク集に反映される(テンプレート側の追記は不要)。
    表示ラベルが_OVERLAY_WIDGET_LABELSに無い場合はRuntimeErrorで即座に失敗させ、
    ラベルの追記漏れに気づけるようにする(Issue #257)。
    """
    labels = dict(_OVERLAY_WIDGET_LABELS)
    # Issue #522: 大会固有のウィジェットの表示名は、その大会のコードが持つ
    for module in tournament_registry.MODULES:
        labels.update(module.OVERLAY_LABELS)
    links = []
    for route in app.routes:
        path = getattr(route, "path", None)
        if path is None or not path.startswith("/overlay/"):
            continue
        if path not in labels:
            raise RuntimeError(
                f"overlayルート{path}の表示ラベルが_OVERLAY_WIDGET_LABELSに登録されていません"
            )
        links.append({"path": path, "label": labels[path]})
    return links


# Issue #505: /adminの左カラムに並べる、ブラウザで使うページ(配信ウィジェット以外)のグループ。
# 上から順に、よく開くものを並べる。配信ウィジェット(/overlay/xxx)は_overlay_widget_links()が
# 登録ルートから自動で集め、既定で折りたたむ別グループにする(あまり開かないため)
_ADMIN_PAGE_LINK_GROUPS = (
    (
        "記録の入力・修正",
        (
            ("/rank-entry", "ランク手動入力"),
            ("/health-check", "ランク記録の健全性チェック"),
            ("/match-entry", "記録漏れ試合の追加"),
            ("/players", "プレイヤー"),
            ("/arena", "アリーナ集計"),
        ),
    ),
    ("記録を見る", (("/private-rooms", "専用部屋一覧"), ("/tournaments", "大会"))),
)


def _admin_page_link_groups(app: FastAPI) -> list[dict]:
    """/adminの左カラムのページリンクのグループ(Issue #505)。

    リンク先が実際に登録されたルートかを確かめ、無ければRuntimeErrorで即座に失敗させる
    (ページのパスを変えたときに、/adminのリンクが切れたままになるのを防ぐため)。
    """
    registered = {getattr(route, "path", None) for route in app.routes}
    groups = []
    # Issue #522: 大会固有のページは、その大会のコードが持つ
    tournament_links = tuple(link for module in tournament_registry.MODULES for link in module.ADMIN_LINKS)
    all_groups = _ADMIN_PAGE_LINK_GROUPS + ((("大会のルール", tournament_links),) if tournament_links else ())
    for title, links in all_groups:
        for path, _ in links:
            if path not in registered:
                raise RuntimeError(f"/adminのリンク先{path}が登録されたルートにありません")
        groups.append({"title": title, "links": [{"path": path, "label": label} for path, label in links]})
    return groups


# Issue #259: /adminのリンク一覧など、通常のブラウザ(背景白)でoverlayページを開いた際に
# 白文字(static/overlay.cssのcolor: #fff)が読めなくなる問題の暫定策。クエリパラメータの
# 値そのものは受け取らず、有無だけを見て固定色に切り替える(任意の文字列をそのまま
# HTML/CSSに埋め込むインジェクションを避けるため)。OBSのブラウザソースが実際に使う
# URLにはこのパラメータを付けないため、配信時の見た目(透過)には一切影響しない
_OVERLAY_DEBUG_BG_QUERY_PARAM = "debug_bg"
_OVERLAY_DEBUG_BG_STYLE = ' style="background: #000;"'


def _overlay_debug_bg_style(request: Request) -> str:
    """クエリパラメータ(?debug_bg=1等、値は問わない)が付いている場合のみ、
    <body>に埋め込む背景色のinline style文字列を返す(無ければ空文字列)。

    overlay-refresh.js(Issue #104)は<body>のinnerHTMLしか差し替えないため、
    ここで<body>タグ自体に設定したstyle属性は自動更新後も保持される。
    """
    if _OVERLAY_DEBUG_BG_QUERY_PARAM in request.query_params:
        return _OVERLAY_DEBUG_BG_STYLE
    return ""


def _static_asset_version(filename: str) -> str:
    """静的ファイルのURLに付けるキャッシュバスター(Issue #410)。

    `<link rel="stylesheet" href="/static/xxx.css">`はURLが変わらない限り
    ブラウザが古い内容を使い続けるため、CSSを修正しても手動でスーパーリロード
    (Ctrl+F5)するまで反映されない(overlay系でも同じ問題があることをCLAUDE.mdに
    記載済み)。ファイルの更新時刻をクエリに付けることで、内容を変えたときだけ
    URLが変わり、変えていない間は従来どおりキャッシュが効くようにする。

    ファイルが見つからない場合は"0"を返す(URLにクエリが付くだけで実害が無いため、
    ここでアプリを止める理由にはならない)。
    """
    try:
        return str(int((_WEB_DIR / "static" / filename).stat().st_mtime))
    except OSError:
        return "0"


_MATCH_RESULT_LABELS = {"win": "勝ち", "lose": "負け", "draw": "引き分け"}


def _rank_entry_recency_label(index: int) -> str:
    """新しい順に並んだクリップ一覧内での位置から、選択ボタンの見出し文言を作る(Issue #307)。

    ユーザーとの相談で、単なる日時ラベルだけでなく「どれが最新か」を一目で
    分かるようにする要望があったため、「最新」「1つ前」「2つ前」の形にする。
    """
    return "最新" if index == 0 else f"{index}つ前"


def _mine_vs_tier(rows: list[sqlite3.Row]) -> Optional[int]:
    """VSスロットランクから、自チームのスロット0(自分自身)の∞帯の帯番号を返す(Issue #407)。

    ∞帯以外(S/A/B〜E帯・読み取り失敗)は、`rank_before`/`rank_after`の整数部と
    比較できるスケールでないためNoneを返す(呼び出し元がルールIをスキップする)。
    """
    for row in rows:
        if row["side"] == "mine" and row["slot_index"] == 0 and row["rank_tier_label"] == "∞":
            return row["rank_tier"]
    return None


def _build_rank_warnings(
    conn: sqlite3.Connection, row: sqlite3.Row, include_next_badge: bool = False
) -> list[dict]:
    """1試合分の入力値検証の警告を、テンプレートが扱える形(dictのリスト)で返す(Issue #407)。

    判定自体は`rank_warnings.evaluate()`(DBに依存しない純粋関数)が行う。この関数は
    判定に必要な値をDBから集める役割に徹する。

    Issue #408: `include_next_badge`を指定すると、次の試合のバッジ読み取り値
    (`rank_before_ocr`)も渡してルールHを有効にする。健全性チェック一覧ページ専用で、
    `/rank-entry`からはFalseのまま呼ぶ(次の試合が記録されて初めて判定できるため、
    入力直後の警告としては意味を成さない)。
    """
    match_id = row["id"]
    next_match = fetch_next_match(conn, match_id)
    next_match_vs_tier = _mine_vs_tier(fetch_vs_slot_ranks(conn, next_match["id"])) if next_match else None
    next_match_rank_before_ocr = (
        next_match["rank_before_ocr"] if include_next_badge and next_match is not None else None
    )

    slot_rows = fetch_vs_slot_ranks(conn, match_id)
    mine = _summarize_vs_slot_ranks([r for r in slot_rows if r["side"] == "mine"])
    opponent = _summarize_vs_slot_ranks([r for r in slot_rows if r["side"] == "opponent"])
    totals = rank_warnings.TeamRankTotals(
        mine=mine["total"],
        opponent=opponent["total"],
        mine_known_count=mine["known_count"],
        opponent_known_count=opponent["known_count"],
    )

    warnings = rank_warnings.evaluate(
        result=row["result"],
        rank_before=row["rank_before"],
        rank_after=row["rank_after"],
        league_change_label_detected=row["league_change_label_detected"],
        next_match_vs_tier=next_match_vs_tier,
        next_match_rank_before_ocr=next_match_rank_before_ocr,
        team_rank_totals=totals,
        # Issue #462: 人数差ありと確認済みの試合はルールJを出さない
        player_shortage=bool(row["player_shortage"]),
        acknowledged_rule_codes=fetch_rank_warning_acks(conn, match_id),
    )
    return [
        {"rule_code": w.rule_code, "message": w.message, "acknowledged": w.acknowledged} for w in warnings
    ]


def _build_match_warnings(conn: sqlite3.Connection, row: sqlite3.Row) -> list[dict]:
    """1試合分の、ランク以外の異常値警告をテンプレートが扱える形(dictのリスト)で返す(Issue #441)。

    判定自体は`match_warnings.evaluate()`(DBに依存しない純粋関数)が行う。
    `rank_before`/`rank_after`がNoneの試合(ランクを賭けない試合)でも判定できる
    必要があるため(Issue #433自体がそうだった)、`_build_rank_warnings()`とは
    独立に呼ぶ。確認済み(ack)は同じ`match_rank_warning_acks`テーブルを共有する。
    """
    match_id = row["id"]
    slot_rows = fetch_vs_slot_ranks(conn, match_id)
    mine = _summarize_vs_slot_ranks([r for r in slot_rows if r["side"] == "mine"])
    opponent = _summarize_vs_slot_ranks([r for r in slot_rows if r["side"] == "opponent"])
    warnings = match_warnings.evaluate(
        mine_known_count=mine["known_count"],
        opponent_known_count=opponent["known_count"],
        acknowledged_rule_codes=fetch_rank_warning_acks(conn, match_id),
    )
    return [{"rule_code": w.rule_code, "message": w.message, "acknowledged": w.acknowledged} for w in warnings]


def _format_recorded_at(detected_at: str) -> str:
    """試合の記録時刻(matches.detected_at)を秒まで表示用に整形する(Issue #432)。

    OBSのローカル録画(左上に時計を焼き込み)と突き合わせて試合を探すために秒まで出す。
    detected_atは結果をDBに保存した時刻(_finalize()の時点)で、画面に「試合終了」が
    出た時刻より約8〜17秒遅い(ランク確定を暗転まで待つため試合ごとにばらつく)。
    そのため表示ラベルは「試合終了」ではなく「記録時刻」にしている。
    """
    return datetime.fromisoformat(detected_at).strftime("%m/%d %H:%M:%S")


def _build_rank_entry_clip_info(
    row: sqlite3.Row,
    index: int,
    has_clip: bool,
    has_gauge_clip: bool = False,
    warnings: Optional[list[dict]] = None,
) -> dict:
    return {
        "match_id": row["id"],
        "recency_label": _rank_entry_recency_label(index),
        "detected_at_text": _format_recorded_at(row["detected_at"]),
        "result_text": _MATCH_RESULT_LABELS.get(row["result"], row["result"]),
        "rank_before": row["rank_before"],
        "rank_after_ocr": row["rank_after_ocr"],
        # Issue #486: 過去の試合(勝敗・合計ランク差)から推定した値。入力欄の初期値・
        # 「推定値を使う」はこちらを優先し、無ければrank_after_ocrへフォールバックする
        "rank_after_estimate": row["rank_after_estimate"],
        "rank_after": row["rank_after"],
        "has_clip": has_clip,
        # Issue #312: ゲージクローズアップ動画(画面全体クリップとは別ファイル)が
        # 存在するかどうか。画面全体クリップより後から追加した機能のため、
        # 導入前に生成された試合や、まだエンコードが終わっていない試合ではFalseになりうる
        "has_gauge_clip": has_gauge_clip,
        # Issue #446: ランクを賭けた試合か(VS画面で自分のランクバッジを読めたか)。
        # rank_beforeがNULLで入力フォームを出せない理由が「直前の試合がまだ未確定」
        # (rank_stakedが1、待てば解消する)なのか「そもそもランクを賭けていない試合」
        # (rank_stakedが0、待っても解消しない)なのかをテンプレート側で出し分けるために渡す
        "rank_staked": bool(row["rank_staked"]),
        # Issue #462: 味方が抜けて人数差があった試合か(手動フラグ)。
        # 入力フォームのチェックボックスの初期状態に使う
        "player_shortage": bool(row["player_shortage"]),
        # Issue #479: 記録対象外(試合そのものが無かったものとして扱う)にした試合か
        "excluded": bool(row["excluded"]),
        # Issue #407: 入力値の矛盾の警告(rank_afterが未確定の試合では常に空)
        "warnings": warnings or [],
    }


def _build_rank_entry_context(db_path: Path) -> dict:
    """/rank-entryページ用に、ディスク上の動画クリップとそれぞれに対応する
    試合情報を新しい順に返す。

    テンプレート側は先頭(最新)をデフォルト選択として表示し、JS側で選択を
    切り替えるたびに同じ形のデータで左側の試合情報・入力フォームを差し替える
    (動画の切り替えと連動させたいというユーザー要望、Issue #307)。

    通常は直近3件(`rank_entry_clips.DEFAULT_MAX_CLIPS`)だが、Issue #389で
    `RankEntryClipRecorder._apply_retention()`が未確定の試合のクリップを
    削除せず残すようになったため、確定作業が滞っている間はそれ以上の件数が
    ディスクに残ることがある。この関数は`_list_clip_match_ids()`でディレクトリを
    そのまま列挙するだけなので、件数に関わらず全て「最新」「1つ前」「2つ前」…と
    連番のラベルで表示される(`_rank_entry_recency_label`参照、追加の分岐は不要)。

    クリップが1件も無い場合(Issue #307導入前からの未確定分、またはまだ
    エンコードが完了していない直後等)は、Issue #306/#308までの表示に
    フォールバックし、最古の未確定試合を動画無し(has_clip=False)の1件として返す。
    1件も試合が無ければ空リストを返す(テンプレート側で「未確定の試合はありません」
    を表示)。

    他にも未確定の試合が溜まっている場合に気付けるよう件数(pending_count、
    表示中の分を含む全件)もあわせて返す(Issue #308)。
    """
    conn = _connect(db_path)
    try:
        pending_count = fetch_pending_manual_rank_match_count(conn)
        clip_ids = _list_clip_match_ids(DEFAULT_CLIPS_DIR)
        gauge_clip_ids = set(_list_clip_match_ids(GAUGE_CLIPS_DIR))
        clips = []
        for match_id in clip_ids:
            row = fetch_match(conn, match_id)
            if row is None:
                # 通常は起きないはずだが、DBをリセットした場合等の防御的スキップ
                continue
            clips.append(
                _build_rank_entry_clip_info(
                    row,
                    len(clips),
                    has_clip=True,
                    has_gauge_clip=match_id in gauge_clip_ids,
                    # Issue #479: 記録対象外の試合は入力不要なので警告も出さない
                    warnings=[] if row["excluded"] else _build_rank_warnings(conn, row),
                )
            )
        if not clips:
            row = fetch_oldest_pending_manual_rank_match(conn)
            if row is not None:
                clips = [_build_rank_entry_clip_info(row, 0, has_clip=False)]
    finally:
        conn.close()
    return {"clips": clips, "pending_count": pending_count}


def _build_health_check_context(db_path: Path) -> dict:
    """健全性チェック一覧(/health-check)用に、全試合と警告をまとめて返す(Issue #408)。

    `/rank-entry`(#407)がクリップの残っている試合しか開けないのに対し、こちらは
    DB全体を対象にする。2026-09-08に記録済みのランク値を配信映像と突き合わせて
    検証した際、誤りのあった4試合のうち3試合はクリップが既に削除されており
    `/rank-entry`から開けなかった(スクリプトを書いて修正した)ため。

    判定は`/rank-entry`と同じ`_build_rank_warnings()`を使うが、こちらは
    `include_next_badge=True`でルールH(次の試合のバッジ読み取り値との乖離)も有効に
    する(次の試合が記録されて初めて判定できるため、入力直後ではなくこちらに置く)。

    Issue #441: あわせて`_build_match_warnings()`(ランク以外の異常値、ルールK)も
    呼ぶ。Issue #433(テニスの誤検知)への対応で、`rank_before`/`rank_after`が
    Noneの試合(ランクを賭けない試合)でも判定できる必要があるため
    `_build_rank_warnings()`とは独立させている。`/rank-entry`側には追加していない
    (クリップが残っている試合のみが対象のため、DB全体を見る本ページに統合する
    方針、ユーザーとの相談で決定)。

    各試合に`has_clip`(クリップが残っているか)を持たせ、テンプレート側で
    「クリップを見る」リンクを出すか、直接の修正フォームを出すかを分ける。
    """
    conn = _connect(db_path)
    try:
        session_labels = {}
        for session in fetch_all_sessions(conn):
            started_at = datetime.fromisoformat(session["started_at"])
            session_labels[session["id"]] = started_at.strftime("配信 %m/%d %H:%M 開始")
        clip_ids = set(_list_clip_match_ids(DEFAULT_CLIPS_DIR))

        matches = []
        warned_count = 0
        for row in fetch_all_matches(conn):
            # Issue #441: ランクの矛盾(rank_warnings)とは別に、VS画面のランク未読数から
            # サッカー以外の試合を誤って記録した可能性を検出する(match_warnings)。
            # rank_before/rank_afterがNoneの試合(ランクを賭けない試合)でも判定する
            # 必要があるため、_build_rank_warningsの早期returnとは独立して呼ぶ
            # Issue #479: 記録対象外の試合は試合そのものが無かったものとして扱うため判定しない
            if row["excluded"]:
                warnings = []
            else:
                warnings = _build_rank_warnings(conn, row, include_next_badge=True) + _build_match_warnings(conn, row)
            if any(not warning["acknowledged"] for warning in warnings):
                warned_count += 1
            rank_before = row["rank_before"]
            rank_after = row["rank_after"]
            matches.append(
                {
                    "match_id": row["id"],
                    "session_label": session_labels.get(row["session_id"], "配信セッション不明"),
                    "detected_at_text": _format_recorded_at(row["detected_at"]),
                    "result_text": _MATCH_RESULT_LABELS.get(row["result"], row["result"]),
                    # Issue #442: result/room_typeの直接編集フォーム用の生値
                    # (rank_before/afterと異なり、ランクを賭けていない試合も含め常に編集可能)
                    "result": row["result"],
                    "room_type": row["room_type"],
                    # Issue #462: 味方が抜けて人数差があった試合か(手動フラグ)。
                    # result/room_typeと同じく、ランクを賭けていない試合も含め常に編集可能
                    "player_shortage": bool(row["player_shortage"]),
                    # Issue #479: 記録対象外。result/room_typeと同じく常に編集可能
                    "excluded": bool(row["excluded"]),
                    "rank_before": rank_before,
                    "rank_after": rank_after,
                    "delta": (
                        None if rank_before is None or rank_after is None else round(rank_after - rank_before, 2)
                    ),
                    "league_changed": row["league_changed"],
                    # ランクを賭けていない試合(rank_stakedが0)は修正できない
                    # (save_manual_rank_afterがValueErrorを送出する、Issue #446)
                    # Issue #479: 記録対象外の試合もsave_manual_rank_afterが拒否する
                    "editable": bool(row["rank_staked"]) and not row["excluded"] and rank_before is not None,
                    "has_clip": row["id"] in clip_ids,
                    "warnings": warnings,
                }
            )
    finally:
        conn.close()
    # 新しい試合ほど直したくなる可能性が高いため、新しい順で返す
    matches.reverse()
    return {
        "matches": matches,
        "total_count": len(matches),
        "warned_count": warned_count,
        "clip_count": sum(1 for match in matches if match["has_clip"]),
    }


def _list_clip_match_ids(clips_dir: Path) -> list[int]:
    """保存済みの動画クリップファイル名(`{match_id}.mp4`)から、match_idを新しい順に返す。"""
    if not clips_dir.is_dir():
        return []
    return sorted(
        (int(p.stem) for p in clips_dir.glob("*.mp4") if p.stem.isdigit()),
        reverse=True,
    )


# Issue #489: 記録漏れ試合の手動追加(/match-entry)。入力値の検証と挿入位置の判定は
# manual_match.py、DBへの書き込みはdb.insert_manual_match()が担い、ここでは画面に
# 出す値の組み立てと、DBの外にあるもの(クリップファイル・バックアップ)を扱う。

_RESULT_LABELS = {"win": "勝ち", "lose": "負け", "draw": "引き分け"}
_MATCH_ENTRY_VS_LABEL_OPTIONS = (("∞", "∞"), ("S", "S"), ("A", "A"), (manual_match.VS_UNKNOWN_LABEL, "不明"))
# 試合IDをずらす書き込みの直前に取るバックアップの置き場所(DBファイルと同じフォルダの下)
_MATCH_ENTRY_BACKUP_DIR_NAME = "backups"
# 確認画面の表に、試合IDがずれる試合を何件まで個別に並べるか(残りは件数だけ出す)
_MATCH_ENTRY_SHIFTED_ROWS_SHOWN = 3


def _match_entry_vs_teams() -> list[dict]:
    """VS画面のランク入力欄(自チーム・相手チーム各4人)をテンプレート用に並べる。"""
    return [
        {
            "title": title,
            "slots": [
                {
                    "field": manual_match.vs_field_name(side, index),
                    "name": manual_match.vs_slot_name(side, index),
                    "is_self": side == "mine" and index == 0,
                }
                for index in range(manual_match.VS_SLOT_COUNT)
            ],
        }
        for side, title in (("mine", "自チーム"), ("opponent", "相手チーム"))
    ]


def _guess_manual_match_rank_before(conn: sqlite3.Connection) -> Optional[float]:
    """入力欄の初期値に使う、追加する試合の試合前ランクの見込みを返す。

    追加できるのは「配信の1試合目の直前」か「起動後まだ試合が無い配信の末尾」のため、
    どちらの場合も今回の配信の1試合目より前で最後に確定したランクを賭けた試合の
    rank_afterが引き継がれる。実際の値は試合終了時刻から決まる挿入位置しだいのため、
    確認画面で改めて示す。
    """
    session_id = fetch_current_session_id(conn)
    first = (
        conn.execute("SELECT MIN(id) AS id FROM matches WHERE session_id = ?", (session_id,)).fetchone()["id"]
        if session_id is not None
        else None
    )
    query = "SELECT rank_after FROM matches WHERE rank_staked = 1 AND excluded = 0"
    params: tuple = ()
    if first is not None:
        query += " AND id < ?"
        params = (first,)
    row = conn.execute(query + " ORDER BY id DESC LIMIT 1", params).fetchone()
    return row["rank_after"] if row is not None else None


def _match_entry_default_values(db_path: Path) -> dict:
    """入力画面を開いたときの初期値。

    ランクは試合前ランクの見込みをそのまま入れておき(▲▼で増減させる起点にする)、
    VS画面のランクは全員∞・数値は空欄にする。自分の数値だけは試合前ランクの帯番号を
    入れておく(試合前のランクから分かるため、ユーザーとの相談で決定)。
    """
    conn = _connect(db_path)
    try:
        guess = _guess_manual_match_rank_before(conn)
    finally:
        conn.close()
    values: dict = {"date": now_jst().date().isoformat(), "rank_before_guess": guess}
    if guess is not None:
        hundredths = round(guess * 100)
        values["rank_tier"] = str(hundredths // 100)
        values["rank_fraction"] = f"{hundredths % 100:02d}"
    for side in manual_match.VS_SIDES:
        for index in range(manual_match.VS_SLOT_COUNT):
            values[f"{manual_match.vs_field_name(side, index)}_label"] = "∞"
    if guess is not None:
        values[f"{manual_match.vs_field_name('mine', 0)}_value"] = str(int(guess))
    return values


def _match_entry_values_from_form(form) -> dict:
    """送信されたフォームの値を、入力画面に戻すとき・確認画面のhidden項目用にそのまま持つ。"""
    values = {key: value for key, value in form.items() if isinstance(value, str)}
    for checkbox in ("player_shortage", "vs_all_unknown"):
        values[checkbox] = checkbox in form
    # 確認画面の「確認しました」は入力値ではないため持ち回らない
    values.pop("confirmed", None)
    return values


def _count_clips_from(boundary: int) -> int:
    """試合IDがboundary以上のクリップファイルの数(画面全体・ゲージの合計)。"""
    return sum(
        1 for clips_dir in (DEFAULT_CLIPS_DIR, GAUGE_CLIPS_DIR) for i in _list_clip_match_ids(clips_dir) if i >= boundary
    )


def _shift_clip_files(boundary: int):
    """試合IDがboundary以上のクリップ(`{match_id}.mp4`)を、IDを1つ後ろへずらした名前へ付け替える。

    db.insert_manual_match()のbefore_commitとして渡す。番号の大きい方から順に付け替える
    ため、途中で既存のファイルを上書きすることは無い(付け替え先が既にあれば中止する)。
    途中で失敗した場合はそこまでの付け替えを元に戻してから例外を送出し、成功した場合は
    元に戻す関数を返す(DBのコミットに失敗したときに呼ばれる)。
    """
    renamed: list[tuple[Path, Path]] = []

    def undo() -> None:
        for moved_to, moved_from in reversed(renamed):
            moved_to.rename(moved_from)

    try:
        for clips_dir in (DEFAULT_CLIPS_DIR, GAUGE_CLIPS_DIR):
            for match_id in _list_clip_match_ids(clips_dir):  # 新しい順(番号の大きい順)
                if match_id < boundary:
                    continue
                source = clips_dir / f"{match_id}.mp4"
                target = clips_dir / f"{match_id + 1}.mp4"
                if target.exists():
                    raise RuntimeError(f"クリップの付け替え先が既に存在します: {target}")
                source.rename(target)
                renamed.append((target, source))
    except Exception:
        undo()
        raise
    if renamed:
        _logger.info("記録漏れ試合の追加に伴い、クリップ%d件のファイル名を付け替えました(id>=%dを+1)", len(renamed), boundary)
    return undo


def _format_session_started_at(conn: sqlite3.Connection, session_id: Optional[int]) -> str:
    row = (
        conn.execute("SELECT started_at FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if session_id is not None
        else None
    )
    if row is None:
        return "-"
    return datetime.fromisoformat(row["started_at"]).strftime("%m/%d %H:%M 起動")


def _format_past_session_started_at(started_at: datetime) -> str:
    """過去の配信として追加する場合に書き換える開始時刻の表示(Issue #491、推定値であることを明示する)。"""
    return started_at.strftime(
        f"%m/%d %H:%M 開始(推定、試合終了の{int(manual_match.PAST_SESSION_START_OFFSET.total_seconds() // 60)}分前)"
    )


def _format_vs_slots(slots: tuple) -> str:
    return " / ".join("-" if slot.is_unknown else f"{slot.label}{slot.value}" for slot in slots)


def _match_entry_warnings(
    conn: sqlite3.Connection, entry: manual_match.ManualMatchEntry, plan
) -> list[str]:
    """確認画面に出す警告(書き込みは止めないが、目を通してほしいもの)。

    勝敗とランクの変化の矛盾(ルールA/D/E)は入力エラーとして既に弾いているため、
    ここに出るのはそれ以外のルール(I: 直後の試合のVS画面と帯が合わない、J: 合計ランク差が
    小さいのに変化ゼロ)と、VS画面のランクの入力内容に関するもの。
    """
    mine_values = [convert_rank_tier_to_unified_scale(s.label, s.value) for s in entry.vs_mine]
    opponent_values = [convert_rank_tier_to_unified_scale(s.label, s.value) for s in entry.vs_opponent]
    mine_known = [v for v in mine_values if v is not None]
    opponent_known = [v for v in opponent_values if v is not None]
    next_match_vs_tier = (
        _mine_vs_tier(fetch_vs_slot_ranks(conn, plan.next_staked_id)) if plan.next_staked_id is not None else None
    )
    found = [
        warning.message
        for warning in rank_warnings.evaluate(
            result=entry.result,
            rank_before=plan.rank_before,
            rank_after=entry.rank_after,
            league_change_label_detected=plan.league_changed,
            next_match_vs_tier=next_match_vs_tier,
            team_rank_totals=rank_warnings.TeamRankTotals(
                mine=sum(mine_known) if mine_known else None,
                opponent=sum(opponent_known) if opponent_known else None,
                mine_known_count=len(mine_known),
                opponent_known_count=len(opponent_known),
            ),
            player_shortage=entry.player_shortage,
        )
        if warning.rule_code not in manual_match.BLOCKING_RULE_CODES
    ]
    found += [
        w.message
        + " 追加後、ランク記録の健全性チェック(/health-check)にこの警告が出ます(確認済みにすれば消せます)。"
        for w in match_warnings.evaluate(mine_known_count=len(mine_known), opponent_known_count=len(opponent_known))
    ]
    self_slot = entry.vs_mine[0]
    if self_slot.label == "∞" and self_slot.value != int(plan.rank_before):
        found.append(
            f"VS画面の自分のランク(∞{self_slot.value})が、試合前のランク({plan.rank_before})の"
            f"帯番号({int(plan.rank_before)})と一致しません。"
        )
    return found


def _next_autoincrement_match_id(conn: sqlite3.Connection) -> int:
    """末尾に追加した場合に採番される試合IDの見込み(AUTOINCREMENTの採番規則に合わせる)。"""
    seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'matches'").fetchone()
    max_id = conn.execute("SELECT MAX(id) AS id FROM matches").fetchone()["id"]
    return max(seq["seq"] if seq is not None else 0, max_id or 0) + 1


def _build_match_entry_confirm_context(
    conn: sqlite3.Connection, entry: manual_match.ManualMatchEntry, plan
) -> dict:
    """確認画面に出す内容(追加する試合・前後の試合の表・変わる内容・警告)を組み立てる。"""
    position = plan.position
    new_id = position.new_id if position.new_id is not None else _next_autoincrement_match_id(conn)

    def row_for(match_id: int, *, shifted: bool) -> dict:
        match = fetch_match(conn, match_id)
        rank_before_text = "-" if match["rank_before"] is None else f"{match['rank_before']:.2f}"
        rank_before_changed = shifted and match_id == plan.next_staked_id
        if rank_before_changed:
            rank_before_text = f"{rank_before_text} → {entry.rank_after:.2f}"
        return {
            "kind": "existing",
            "id_text": f"{match_id} → {match_id + 1}" if shifted else str(match_id),
            "id_changed": shifted,
            "recorded_at": _format_recorded_at(match["detected_at"]),
            "result": _RESULT_LABELS.get(match["result"], match["result"]),
            "rank_before": rank_before_text,
            "rank_before_changed": rank_before_changed,
            "rank_after": "-" if match["rank_after"] is None else f"{match['rank_after']:.2f}",
            "session": _format_session_started_at(conn, match["session_id"]),
            "session_break": False,
        }

    rows = []
    if position.previous is not None:
        rows.append(row_for(position.previous.id, shifted=False))
    rows.append(
        {
            "kind": "new",
            "id_text": f"(新規) {new_id}",
            "id_changed": False,
            "recorded_at": entry.detected_at.strftime("%m/%d %H:%M:%S"),
            "result": _RESULT_LABELS[entry.result],
            "rank_before": f"{plan.rank_before:.2f}",
            "rank_before_changed": False,
            "rank_after": f"{entry.rank_after:.2f}",
            "session": _format_session_started_at(conn, position.session_id),
            # 追加する試合は配信(起動)の1試合目になるため、直前の試合との間で配信が切り替わる
            "session_break": position.previous is not None,
        }
    )
    shown = plan.shifted_match_ids[:_MATCH_ENTRY_SHIFTED_ROWS_SHOWN]
    if plan.session_new_started_at is not None:
        rows[-1]["session"] = _format_past_session_started_at(plan.session_new_started_at)
    # 試合前ランクが変わる試合は、表示件数の外にあっても必ず表に出す
    if plan.next_staked_id is not None and plan.next_staked_id not in shown:
        shown = shown + (plan.next_staked_id,)
    rows += [row_for(match_id, shifted=True) for match_id in shown]
    remaining = len(plan.shifted_match_ids) - len(shown)

    delta = round(entry.rank_after - plan.rank_before, 2)
    league_text = {"up": "(昇格)", "down": "(降格)"}.get(plan.league_changed, "")
    return {
        "summary": [
            ("試合終了時刻", entry.detected_at.strftime("%Y-%m-%d %H:%M:%S")),
            ("勝敗", _RESULT_LABELS[entry.result]),
            ("ランク", f"{plan.rank_before:.2f} → {entry.rank_after:.2f}({delta:+.2f}){league_text}"),
            # 直前の行がランクを賭けていない試合のこともあるため、試合前ランクの出どころを明示する
            ("試合前ランク", f"id={plan.previous_staked_id} の確定値を引き継ぎ"),
            ("人数差", "あり" if entry.player_shortage else "なし"),
            (
                "VS画面",
                f"自 {_format_vs_slots(entry.vs_mine)} ・ 相手 {_format_vs_slots(entry.vs_opponent)}"
                if entry.has_vs_ranks
                else "全員不明(保存しません)",
            ),
            (
                "属する配信",
                f"{plan.session_old_started_at.strftime('%m/%d %H:%M 起動')} → "
                f"{_format_past_session_started_at(plan.session_new_started_at)}"
                if plan.session_new_started_at is not None
                else _format_session_started_at(conn, position.session_id),
            ),
        ],
        "rows": rows,
        "remaining_shifted_count": remaining,
        "shifted_count": len(plan.shifted_match_ids),
        "shifted_from": plan.shifted_match_ids[0] if plan.shifted_match_ids else None,
        "clip_count": _count_clips_from(position.new_id) if position.new_id is not None else 0,
        "next_staked_new_id": plan.next_staked_id + 1 if plan.next_staked_id is not None else None,
        "next_staked_confirmed": plan.next_staked_rank_after is not None,
        "warnings": _match_entry_warnings(conn, entry, plan),
        "past_session": plan.session_new_started_at is not None,
        "session_old_started_at": (
            plan.session_old_started_at.strftime("%m/%d %H:%M") if plan.session_old_started_at is not None else None
        ),
        "session_new_started_at": (
            plan.session_new_started_at.strftime("%m/%d %H:%M") if plan.session_new_started_at is not None else None
        ),
    }


def _backup_before_match_entry(conn: sqlite3.Connection, db_path: Path) -> Path:
    """記録漏れ試合の追加の直前に、DBファイルと同じフォルダのbackups/へ丸ごと複製する。"""
    timestamp = now_jst().strftime("%Y%m%d_%H%M%S")
    dest = db_path.parent / _MATCH_ENTRY_BACKUP_DIR_NAME / f"{db_path.stem}_{timestamp}_before_match_entry.db"
    return backup_database(conn, dest)


_WEEKDAYS_JA = "月火水木金土日"
_MATCH_RESULT_LABELS = {"win": "勝ち", "lose": "負け", "draw": "引き分け"}


def _format_private_room_started_at(value: str) -> str:
    """専用部屋の開始時刻を「2026/10/02(金) 22:11」の形で返す(Issue #509)。

    1日に複数の部屋で遊ぶことがあるため、日付だけでなく時刻も出す(Issue #504)。
    """
    started = datetime.fromisoformat(value)
    if started.tzinfo is not None:
        started = started.astimezone(JST)
    return f"{started:%Y/%m/%d}({_WEEKDAYS_JA[started.weekday()]}) {started:%H:%M}"


def _private_room_summary(row: sqlite3.Row) -> dict:
    """fetch_private_rooms/fetch_private_roomの1行を表示用にまとめる(Issue #509)。"""
    counts = {"total": row["total"], "win": row["win"], "draw": row["draw"], "lose": row["lose"]}
    return {
        "id": row["id"],
        # 入力された開始時刻が無ければ、部屋の最初の試合の記録時刻を使う(Issue #506)
        "started_at": _format_private_room_started_at(row["started_at"] or row["first_detected_at"]),
        "title": row["title"],
        "host_name": row["host_name"],
        "stage_name": row["stage_name"],  # Issue #518: 大会の本番の部屋の段階名
        "thumbnail": row["thumbnail"],  # Issue #525: 部屋の最初の試合のVS画面
        **_private_room_counts_text(counts),
    }


def _private_room_counts_text(counts: dict) -> dict:
    win_rate = _win_rate_percent(counts)
    return {
        **counts,
        "wdl": f"{counts['win']}-{counts['draw']}-{counts['lose']}",
        "win_rate": f"{round(win_rate)}%" if win_rate is not None else "-",
    }


def _build_private_rooms_context(db_path: Path) -> dict:
    """専用部屋一覧(/private-rooms、Issue #509)の表示内容を組み立てる。"""
    conn = _connect(db_path)
    try:
        rows = fetch_private_rooms(conn)
    finally:
        conn.close()
    rooms = [_private_room_summary(row) for row in rows]
    totals = {key: sum(room[key] for room in rooms) for key in ("total", "win", "draw", "lose")}
    return {"rooms": rooms, "totals": _private_room_counts_text(totals)}


# Issue #511: 勝ち越し数の推移グラフ(SVG)の描画範囲。viewBox上の座標
_ROOM_CHART_WIDTH = 640
_ROOM_CHART_HEIGHT = 200
_ROOM_CHART_LEFT = 40
_ROOM_CHART_RIGHT = 630
_ROOM_CHART_TOP = 14
_ROOM_CHART_BOTTOM = 176
# 試合数がこれを超えたら、横軸の試合番号は5の倍数(と1試合目)だけ出す
_ROOM_CHART_ALL_LABELS_MAX_MATCHES = 20


def _build_room_run_chart(results: list[str]) -> dict:
    """勝ち越し数(勝ち−負けの累計)の推移グラフの座標を求める(Issue #511)。

    縦軸は0と実際の値を含む範囲に上下1ずつ余白を足す。範囲が広いときは目盛りを間引く。
    """
    runs = []
    run = 0
    for result in results:
        run += 1 if result == "win" else -1 if result == "lose" else 0
        runs.append(run)
    low = min(0, *runs) - 1
    high = max(0, *runs) + 1
    span = high - low
    step = 1 if span <= 8 else 2 if span <= 16 else 5

    def y_of(value: int) -> float:
        return round(_ROOM_CHART_TOP + (high - value) * (_ROOM_CHART_BOTTOM - _ROOM_CHART_TOP) / span, 1)

    count = len(runs)
    inner_left = _ROOM_CHART_LEFT + 20
    inner_right = _ROOM_CHART_RIGHT - 20

    def x_of(index: int) -> float:
        if count == 1:
            return round((inner_left + inner_right) / 2, 1)
        return round(inner_left + index * (inner_right - inner_left) / (count - 1), 1)

    points = []
    for index, (result, value) in enumerate(zip(results, runs)):
        number = index + 1
        show_label = count <= _ROOM_CHART_ALL_LABELS_MAX_MATCHES or number == 1 or number % 5 == 0
        points.append(
            {
                "x": x_of(index),
                "y": y_of(value),
                "fill": _MATCH_RESULT_BADGE_COLORS.get(result, "#898781"),
                "label": str(number) if show_label else "",
            }
        )
    grid_lines = [
        {
            "y": y_of(value),
            "label": f"+{value}" if value > 0 else str(value),
            "is_zero": value == 0,
        }
        for value in range(low, high + 1)
        if value % step == 0
    ]
    final = runs[-1]
    return {
        "width": _ROOM_CHART_WIDTH,
        "height": _ROOM_CHART_HEIGHT,
        "left": _ROOM_CHART_LEFT,
        "right": _ROOM_CHART_RIGHT,
        "label_y": _ROOM_CHART_HEIGHT - 4,
        "grid_lines": grid_lines,
        "points": points,
        "polyline": " ".join(f"{p['x']},{p['y']}" for p in points),
        "final_label": f"+{final}" if final > 0 else str(final),
    }


def _room_team_colors(mine_color: Optional[str], match_rows: list[sqlite3.Row]) -> dict:
    """部屋の自チーム・相手チームの色(Issue #545)。'blue'/'red'で返す。

    手で選んだ色(private_rooms.mine_color)があればそれを使う。無ければ部屋の試合のVS画面の
    自チームのチームカラーを青系/ピンク系に分類し(_normalize_team_color、Issue #424)、多い方に
    する(同数なら後の試合の色)。ゲームのピンク系を赤として扱う。分からなければ青にする。
    """
    source = "manual"
    if mine_color is None:
        counts = {"blue": 0, "red": 0}
        latest = None
        for match in match_rows:
            color = {_TEAM_COLOR_BLUE: "blue", _TEAM_COLOR_PINK: "red"}.get(
                _normalize_team_color(match["mine_team_color"])
            )
            if color is not None:
                counts[color] += 1
                latest = color
        if latest is None:
            mine_color, source = "blue", "unknown"
        else:
            if counts["blue"] != counts["red"]:
                mine_color = "blue" if counts["blue"] > counts["red"] else "red"
            else:
                mine_color = latest
            source = "auto"
    return {
        "mine": mine_color,
        "opponent": "red" if mine_color == "blue" else "blue",
        "source": source,
    }


def _build_room_player_records(
    goal_rows: list,
    match_rows: Optional[list] = None,
    participant_rows: Optional[dict] = None,
    team_colors: Optional[dict] = None,
) -> list[dict]:
    """選手ごとの記録(Issue #511/#530/#546)。

    ゴール数・アシスト数は、プレイヤーに結び付いたゴール(Issue #530)ならプレイヤーごとに数える
    (読み間違いがあっても同じ人にまとまる)。まだ結び付いていないものは読んだ名前(照合キー)
    ごとに数え、`unresolved`を立てる(画面では「?」を付ける)。オウンゴールは数えない。
    GOAL_RECORD_MODEにより名前がNULLのゴール(許可リスト外の伏せ字)も数えない。

    Issue #546: 出場数と出場時の勝率は、VS画面の名前を読んで割り当てた出場者(Issue #529)から
    数える(それより前の試合・読めなかった試合は数えられない)。勝率はその人のチームから見た
    勝ちの割合(引き分けは勝ちに数えない)。ゴール・アシストが無くても出場した人は並べる。
    team_colorsを渡すと(大会の部屋)、多く出た側のチームの色(`team`)を付ける。
    並びはゴール数→アシスト数→名前(ページ上で並べ替えられる)。
    """
    stats: dict[tuple, dict] = {}

    def _entry(key: tuple, name: str, unresolved: bool) -> dict:
        return stats.setdefault(
            key,
            {"name": name, "unresolved": unresolved, "goals": 0, "assists": 0, "played": 0, "wins": 0, "sides": {}},
        )

    def _add(name: Optional[str], player_id: Optional[int], player_name: Optional[str], field: str) -> None:
        if player_id is not None and player_name is not None:
            entry = _entry(("player", player_id), player_name, False)
        elif name and participant_match_key(name):
            entry = _entry(("name", participant_match_key(name)), name, True)
        else:
            return
        entry[field] += 1

    for goal in goal_rows:
        if goal["scorer_name"] != participant_db.OWN_GOAL_SCORER_NAME:
            _add(goal["scorer_name"], goal["scorer_player_id"], goal["scorer_player_name"], "goals")
        _add(goal["assist_name"], goal["assist_player_id"], goal["assist_player_name"], "assists")

    winning_result = {"mine": "win", "opponent": "lose"}
    for match in match_rows or []:
        seen: set[int] = set()
        for participant in (participant_rows or {}).get(match["id"], []):
            player_id = participant["player_id"]
            if player_id is None or participant["player_name"] is None or player_id in seen:
                continue
            seen.add(player_id)
            entry = _entry(("player", player_id), participant["player_name"], False)
            entry["played"] += 1
            entry["sides"][participant["side"]] = entry["sides"].get(participant["side"], 0) + 1
            if match["result"] == winning_result[participant["side"]]:
                entry["wins"] += 1

    records = []
    for value in sorted(stats.values(), key=lambda value: (-value["goals"], -value["assists"], value["name"])):
        sides = value.pop("sides")
        played = value["played"] or None
        team = None
        if team_colors is not None and sides:
            team = team_colors["mine" if sides.get("mine", 0) >= sides.get("opponent", 0) else "opponent"]
        records.append(
            {
                **value,
                "rank": len(records) + 1,
                "played": played,
                "ga": value["goals"] + value["assists"],
                "rate": round(value["wins"] / played * 100) if played else None,
                "team": team,
            }
        )
    return records


def _room_match_participants(rows: list[sqlite3.Row]) -> Optional[dict]:
    """部屋のページの試合の行に出す出場者(Issue #529)。名前を読んでいない試合はNone。

    割り当てた人はプレイヤーの名前、未確定の人は読んだ名前(薄く「?」付き)、名前タグが
    読めなかったスロットは出さない。
    """
    if not rows:
        return None
    sides: dict[str, list[dict]] = {"mine": [], "opponent": []}
    for participant in rows:
        if participant["player_name"] is not None:
            sides[participant["side"]].append({"name": participant["player_name"], "assigned": True})
        elif participant["read_name"]:
            sides[participant["side"]].append({"name": participant["read_name"], "assigned": False})
    return sides


def _build_private_room_context(db_path: Path, room_id: int) -> Optional[dict]:
    """専用部屋の個別ページ(/private-rooms/{id}、Issue #509/#511)の表示内容を組み立てる。

    記録対象の試合が無い部屋(一覧に出ない部屋)はNoneを返す。
    """
    conn = _connect(db_path)
    try:
        row = fetch_private_room(conn, room_id)
        if row is None:
            return None
        match_rows = fetch_private_room_matches(conn, room_id)
        # Issue #530: ゴールはプレイヤーへの結び付けつきで読む
        goal_rows = participant_db.fetch_room_goals(conn, room_id)
        previous_row, next_row = fetch_adjacent_private_rooms(conn, room_id)
        # Issue #518: 大会の部屋なら見出しの印と戻り先を大会ページにする。編集欄の大会の選択肢
        tournament_link = tournament_pages.room_link_label(conn, row)
        tournament_choices = tournament_pages.tournament_choices(conn)
        # Issue #528: 部屋のメンバー(表示と編集欄の初期値)
        members = room_member_db.fetch_room_members(conn, room_id)
        # Issue #569: アリーナの部屋なら、集計表へのリンクを出し、メンバーは8人を並び順どおりに入力する
        arena_room = arena_room_db.fetch_room(conn, room_id)
        members_form = room_setup_pages.members_form_context(
            conn,
            room_setup_pages.rows_from_members(members) or room_setup_pages.empty_rows(),
            arena=arena_room is not None,
        )
        # Issue #529: 試合ごとの出場者と、大会の部屋の対戦の組み合わせ
        participant_rows = participant_db.fetch_room_participants(conn, room_id)
        match_side_entries = participant_db.fetch_room_side_entry_names(conn, room_id)
        side_entries: list[dict] = []
        side_summary = None
        if row["tournament_id"] is not None:
            chosen = participant_db.fetch_room_side_entries(conn, room_id)
            has_choice = bool(chosen["mine"] or chosen["opponent"])
            side_entries = room_setup_pages.side_entry_rows(conn, row["tournament_id"], chosen if has_choice else None)
            side_summary = {
                side: [entry["summary"] for entry in side_entries if entry[side]] for side in ("mine", "opponent")
            }
        # Issue #530: 読み取りで決まらなかった名前と、試合ごとに直す入力欄
        unresolved_names = room_link_pages.unresolved_rows(conn, room_id)
        link_choices = room_link_pages.player_choices(conn, room_id)
        fix_forms = room_link_pages.match_fix_forms(conn, room_id, [match["id"] for match in match_rows])
        # Issue #536: 大会の部屋の出場メンバーと交代
        lineup = room_lineup_pages.room_lineup_context(conn, row, match_rows, participant_rows)
        # Issue #545: 出場メンバー等の自チーム・相手チームの色
        mine_color = conn.execute("SELECT mine_color FROM private_rooms WHERE id = ?", (room_id,)).fetchone()[0]
    finally:
        conn.close()
    goal_counts: dict[int, int] = {}
    for goal in goal_rows:
        goal_counts[goal["match_id"]] = goal_counts.get(goal["match_id"], 0) + 1
    is_tournament_main = row["tournament_id"] is not None and row["tournament_kind"] == "main"
    matches = []
    goals_for = goals_against = 0
    scored_match_count = 0
    for index, match in enumerate(match_rows, start=1):
        has_score = match["score_mine"] is not None and match["score_opponent"] is not None
        if has_score:
            scored_match_count += 1
            goals_for += match["score_mine"]
            goals_against += match["score_opponent"]
        matches.append(
            {
                "id": match["id"],
                "no": index,
                "recorded_at": datetime.fromisoformat(match["detected_at"]).strftime("%H:%M:%S"),
                "result": match["result"],
                "result_label": _MATCH_RESULT_LABELS.get(match["result"], match["result"]),
                "badge_letter": {"win": "W", "lose": "L", "draw": "D"}.get(match["result"], "?"),
                "badge_color": _MATCH_RESULT_BADGE_COLORS.get(match["result"], "#898781"),
                "score": f"{match['score_mine']}-{match['score_opponent']}" if has_score else None,
                "goal_count": goal_counts.get(match["id"], 0),
                "interrupted": bool(match["interrupted"]),
                "participants": _room_match_participants(participant_rows.get(match["id"], [])),
                "side_entries": match_side_entries.get(match["id"]),
                "fix": fix_forms.get(match["id"]),
                "lineup_mismatch": bool(lineup and lineup["mismatches"].get(match["id"])),
                # Issue #525: 試合ごとのVS画面は大会本番の部屋だけ出す
                "vs_screenshot": match["vs_screenshot"] if is_tournament_main else None,
            }
        )
    room = _private_room_summary(row)
    room_team_colors = _room_team_colors(mine_color, match_rows)
    started_at_value = row["started_at"]
    return {
        "room": room,
        "arena_room": arena_room,
        "matches": matches,
        # スコアのある試合・中断した試合が無い部屋では、まとめにその項目を出さない
        "goals_for_against": f"{goals_for}-{goals_against}" if scored_match_count else None,
        "interrupted_count": sum(1 for match in matches if match["interrupted"]),
        # Issue #528: 設定画面で作った直後の部屋は試合が0件
        "run_chart": _build_room_run_chart([match["result"] for match in matches]) if matches else None,
        "members": members,
        **members_form,
        "side_entries": side_entries,
        "side_summary": side_summary,
        "player_records": _build_room_player_records(
            goal_rows, match_rows, participant_rows, room_team_colors if lineup else None
        ),
        "unresolved_names": unresolved_names,
        "link_choices": link_choices,
        "lineup": lineup,
        "team_colors": room_team_colors,
        # 編集欄の初期値。開始時刻は入力済みの値だけを入れ、自動の場合は空欄にする
        "edit_started_at": (
            datetime.fromisoformat(started_at_value).astimezone(JST).strftime("%Y-%m-%dT%H:%M")
            if started_at_value
            else ""
        ),
        "auto_started_at": _format_private_room_started_at(row["first_detected_at"]),
        "tournament_link": tournament_link,
        "tournament_choices": tournament_choices,
        "edit_tournament_id": row["tournament_id"],
        "edit_tournament_kind": row["tournament_kind"] or "practice",
        "edit_stage_name": row["stage_name"] or "",
        # Issue #513: 部屋を分ける・つなげる
        "in_progress": match_activity.is_in_progress(),
        "previous_room": _adjacent_room_for_merge(previous_row, earlier=previous_row, later=row),
        "next_room": _adjacent_room_for_merge(next_row, earlier=row, later=next_row),
    }


def _adjacent_room_for_merge(
    neighbor: Optional[sqlite3.Row], *, earlier: Optional[sqlite3.Row], later: Optional[sqlite3.Row]
) -> Optional[dict]:
    """「前の部屋とつなげる」「次の部屋とつなげる」の表示内容(Issue #513)。

    つなげると先の部屋(earlier)が残り、タイトル・主催者名は先の部屋の値、空欄の項目だけ
    後の部屋(later)の値で埋まる。確認ダイアログに、2つの部屋の間隔と消える値を出す。
    """
    if neighbor is None or earlier is None or later is None:
        return None
    gap = datetime.fromisoformat(later["first_detected_at"]) - datetime.fromisoformat(earlier["last_detected_at"])
    gap_minutes = max(0, round(gap.total_seconds() / 60))
    if gap_minutes >= 60 * 24:
        gap_text = f"{gap_minutes // (60 * 24)}日後"
    elif gap_minutes >= 60:
        gap_text = f"{gap_minutes // 60}時間{gap_minutes % 60}分後"
    else:
        gap_text = f"{gap_minutes}分後"
    lost = []
    if later["title"] and earlier["title"]:
        lost.append(f"タイトル「{later['title']}」")
    if later["host_name"] and earlier["host_name"]:
        lost.append(f"主催者「{later['host_name']}」")
    if later["started_at"]:
        lost.append(f"開始時刻「{_format_private_room_started_at(later['started_at'])}」")
    return {
        "id": neighbor["id"],
        "title": neighbor["title"],
        "started_at": _format_private_room_started_at(neighbor["started_at"] or neighbor["first_detected_at"]),
        "total": neighbor["total"],
        "gap_text": gap_text,
        "earlier_total": earlier["total"],
        "later_total": later["total"],
        "lost_text": "、".join(lost),
    }


def _private_room_status(db_path: Optional[Path] = None) -> dict:
    """/adminの「新しい専用部屋を始める」まわりの表示に使う状態(Issue #506)。

    Issue #519: 大会の部屋を選んでいれば、その説明(tournament_label)を添える。大会を
    選んでいる間は「新しい専用部屋を始める」ボタンを出さない(操作ミスを避けるため)。
    """
    auto_switched_at = private_room.get_auto_switched_at()
    selection = private_room.get_room_selection()
    tournament_label = None
    if isinstance(selection, private_room.ArenaSelection):
        # Issue #569: アリーナの部屋
        tournament_label = f"アリーナ({'続きの部屋' if selection.room_id is not None else '新しい部屋'})"
    elif selection is not None:
        name = None
        if db_path is not None:
            conn = _connect(db_path)
            try:
                tournament = tournament_db.fetch_tournament(conn, selection.tournament_id)
            finally:
                conn.close()
            name = tournament.name if tournament else None
        kind = tournament_core.ROOM_KINDS.get(selection.kind, selection.kind)
        room = "続きの部屋" if selection.room_id is not None else "新しい部屋"
        tournament_label = f"{name or '大会'}の{kind}({room})"
    return {
        "room_type": get_room_type(),
        "in_progress": match_activity.is_in_progress(),
        "new_room_requested": private_room.is_new_room_requested(),
        "auto_switched_at": auto_switched_at.astimezone(JST).strftime("%H:%M:%S") if auto_switched_at else None,
        "tournament_selected": selection is not None,
        "tournament_label": tournament_label,
    }


_ROOM_MODE_NORMAL = "normal"
_ROOM_MODE_ARENA = "arena"


def _room_selection_value(selection: Optional[private_room.RoomSelection]) -> str:
    """大会・アリーナの部屋の選択を1つの文字列にする(/adminの表示時の値との比較に使う、Issue #519/#569)。"""
    if selection is None:
        return _ROOM_MODE_NORMAL
    if isinstance(selection, private_room.ArenaSelection):
        return f"{_ROOM_MODE_ARENA}:{selection.room_id if selection.room_id is not None else 'new'}"
    return f"{selection.kind}:{selection.tournament_id}:{selection.room_id if selection.room_id is not None else 'new'}"


def _admin_tournament_choices(db_path: Path) -> list[dict]:
    """/adminの大会の選択肢と、大会・区分ごとの既存の部屋(Issue #519)。

    まだ終わっていない大会だけを出す(選択中の大会は終わっていても出す)。部屋は新しい順で、
    最新の部屋の最後の試合が今日なら、その部屋の続きを既定にする(default_room)。
    """
    selection = private_room.get_tournament_selection()
    today = now_jst().date()
    conn = _connect(db_path)
    try:
        choices = []
        for tournament in reversed(tournament_db.fetch_tournaments(conn)):
            selected = selection is not None and selection.tournament_id == tournament.id
            if tournament_core.is_finished(tournament.days, today) and not selected:
                continue
            rooms = {}
            for kind in tournament_core.ROOM_KINDS:
                rows = fetch_private_rooms(conn, tournament.id, kind)
                rooms[kind] = {
                    "rooms": [
                        {
                            "id": row["id"],
                            "label": " / ".join(
                                part
                                for part in (
                                    _format_private_room_started_at(row["started_at"] or row["first_detected_at"]),
                                    row["stage_name"],
                                    f"{row['total']}試合",
                                )
                                if part
                            ),
                        }
                        for row in rows
                    ],
                    "default_room": (
                        str(rows[0]["id"])
                        if rows and datetime.fromisoformat(rows[0]["last_detected_at"]).astimezone(JST).date() == today
                        else "new"
                    ),
                }
            choices.append({"id": tournament.id, "name": tournament.name, "rooms": rooms})
    finally:
        conn.close()
    return choices


def _admin_arena_rooms(db_path: Path) -> dict:
    """/adminのアリーナの部屋の選択肢(Issue #569)。

    まだ保存していない部屋を新しい順に出す(選択中の部屋は保存済みでも出す)。既定は今の選択、
    アリーナを選んでいなければ、最新の部屋を今日使っていればその続き、そうでなければ新しい部屋。
    """
    selection = private_room.get_arena_selection()
    conn = _connect(db_path)
    try:
        rooms = arena_room_db.fetch_unfinished_rooms(conn)
        if selection is not None and selection.room_id not in (None, *(room.room_id for room in rooms)):
            current = arena_room_db.fetch_room(conn, selection.room_id)
            rooms = ([current] if current is not None else []) + rooms
    finally:
        conn.close()
    if selection is not None:
        selected = selection.room_id
    else:
        today = now_jst().date()
        latest = rooms[0] if rooms else None
        used_today = latest is not None and (latest.last_match_at or latest.created_at).astimezone(JST).date() == today
        selected = latest.room_id if used_today else None
    return {
        "selected": selected,
        "rooms": [
            {
                "id": room.room_id,
                "label": " / ".join(
                    part
                    for part in (
                        _format_private_room_started_at(room.created_at.isoformat()),
                        room.title,
                        f"{room.match_count}試合",
                        "保存済み" if room.session_id is not None else None,
                    )
                    if part
                ),
            }
            for room in rooms
        ],
    }


def _parse_room_selection(
    conn: sqlite3.Connection, room_mode: str, tournament_id: str, tournament_room: str, arena_room: str
) -> Optional[private_room.RoomSelection]:
    """/adminの大会・アリーナの部屋の入力を検証する(Issue #519/#569)。誤りはValueError(メッセージを画面に出す)。"""
    if room_mode in ("", _ROOM_MODE_NORMAL):
        return None
    if room_mode == _ROOM_MODE_ARENA:
        if arena_room in ("", "new"):
            return private_room.ArenaSelection(None)
        room = arena_room_db.fetch_room(conn, int(arena_room)) if arena_room.isdigit() else None
        if room is None:
            raise ValueError("選んだ部屋がアリーナの部屋ではありません。")
        selection = private_room.ArenaSelection(room.room_id)
        if (room.session_id is not None or room.discarded) and selection != private_room.get_arena_selection():
            raise ValueError("選んだアリーナの部屋は終わっています。「新しい部屋」を選んでください。")
        return selection
    if room_mode not in tournament_core.ROOM_KINDS:
        raise ValueError("部屋の種類が正しくありません。")
    if not tournament_id.isdigit() or tournament_db.fetch_tournament(conn, int(tournament_id)) is None:
        raise ValueError("大会を選んでください。")
    if tournament_room in ("", "new"):
        return private_room.TournamentSelection(int(tournament_id), room_mode, None)
    row = (
        conn.execute(
            "SELECT id FROM private_rooms WHERE id = ? AND tournament_id = ? AND tournament_kind = ?",
            (int(tournament_room), int(tournament_id), room_mode),
        ).fetchone()
        if tournament_room.isdigit()
        else None
    )
    if row is None:
        raise ValueError("選んだ部屋がその大会・区分の部屋ではありません。")
    return private_room.TournamentSelection(int(tournament_id), room_mode, row["id"])


def create_app(db_path: Path) -> FastAPI:
    app = FastAPI()
    # Issue #407: このモジュールの_connect()はスキーマ作成・マイグレーションを行わない
    # (Webサーバーは基本的にDBを読むだけ、という疎結合方針のため)。main.py経由なら
    # 起動時にdatabase.db.connect()が呼ばれるため問題にならないが、
    # scripts/run_web_dashboard.pyでWebサーバーだけを起動した場合は、新しく追加した
    # テーブル(match_rank_warning_acks等)が既存のDBファイルに無くOperationalErrorに
    # なる。起動時に一度だけスキーマを整えることでどちらの経路でも同じように動かす
    _connect_and_migrate(db_path).close()
    app.mount("/static", StaticFiles(directory=_WEB_DIR / "static"), name="static")

    @app.get("/api/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/api/virtual-camera-status")
    def api_virtual_camera_status():
        """OBS Virtual Cameraから映像が届いているか(Issue #470、/adminの表示用)。"""
        return {"status": virtual_camera_status.get_status()}

    @app.get("/api/private-room-status")
    def api_private_room_status():
        """専用部屋の区切りに関する状態(Issue #506、/adminの表示用)。"""
        return _private_room_status(db_path)

    @app.get("/api/matches/count")
    def matches_count() -> dict:
        return _fetch_matches_count(db_path)

    @app.get("/")
    def index(request: Request):
        counts = _fetch_matches_count(db_path)
        return _TEMPLATES.TemplateResponse(request, "index.html", {"counts": counts})

    @app.get("/admin")
    def admin(
        request: Request,
        status: Optional[str] = None,
        error: Optional[str] = None,
        error_room_type: Optional[str] = None,
        error_obs_scene_switching: Optional[str] = None,
    ):
        context = {
            "settings": get_editable_settings(),
            "room_type": get_room_type(),
            # Issue #440: startup_gateの対象外の常時操作可能なトグルのため、
            # 起動確認済みかどうかに関わらずそのまま現在値を出す
            "detection_paused": detection_pause.is_paused(),
            # Issue #470: 初期表示用。以降はadmin.htmlのスクリプトがポーリングで書き換える
            "virtual_camera_status": virtual_camera_status.get_status(),
            # Issue #506: 初期表示用。以降はadmin.htmlのスクリプトがポーリングで書き換える
            "private_room_status": _private_room_status(db_path),
            # Issue #519: 大会の部屋の選択欄。初期値は今の選択(大会を選んでいなければ普通の専用部屋)
            "tournament_choices": _admin_tournament_choices(db_path),
            "tournament_selection": private_room.get_tournament_selection(),
            "tournament_selection_value": _room_selection_value(private_room.get_room_selection()),
            # Issue #569: アリーナの部屋の選択欄
            "arena_rooms": _admin_arena_rooms(db_path),
            "arena_selected": private_room.get_arena_selection() is not None,
            "obs_scene_switching_confirmed": startup_gate.is_obs_scene_switching_confirmed(),
            "startup_confirmed": startup_gate.is_confirmed(),
            "status": status,
            "error": error,
            # Issue #410: 未選択の項目は、フォーム全体ではなくその項目の直下で指摘する
            "error_room_type": error_room_type,
            "error_obs_scene_switching": error_obs_scene_switching,
            "overlay_links": app.state.overlay_links,
            "page_link_groups": app.state.page_link_groups,
            "admin_css_version": _static_asset_version("admin.css"),
        }
        return _TEMPLATES.TemplateResponse(request, "admin.html", context)

    @app.get("/admin/shutdown")
    def admin_shutdown_confirm(request: Request):
        """システム終了の警告画面(Issue #485、モジュールdocstring参照)。"""
        context = {"admin_css_version": _static_asset_version("admin.css")}
        return _TEMPLATES.TemplateResponse(request, "admin_shutdown_confirm.html", context)

    @app.post("/admin/shutdown")
    def admin_shutdown(request: Request):
        """警告画面で同意されたシステム終了を要求する(Issue #485、モジュールdocstring参照)。"""
        if not shutdown_request.is_requested():
            _logger.info("設定画面(/admin)からシステムの終了が要求されました")
            shutdown_request.request_shutdown()
        context = {"admin_css_version": _static_asset_version("admin.css")}
        return _TEMPLATES.TemplateResponse(request, "admin_shutdown_done.html", context)

    def _apply_room_selection(
        room_mode: str, tournament_id: str, tournament_room: str, arena_room: str, rendered: str
    ) -> Optional[str]:
        """専用部屋を選んだときの大会・アリーナの部屋の選択を反映する(Issue #519/#569)。誤りがあればメッセージを返す。"""
        if not room_mode:
            # 古いページ等で欄が無い送信は、今の選択のまま変えない
            return None
        current = private_room.get_room_selection()
        conn = _connect(db_path)
        try:
            selection = _parse_room_selection(conn, room_mode, tournament_id, tournament_room, arena_room)
        except ValueError as exc:
            _logger.warning("設定画面(/admin)の大会・アリーナの部屋の選択を拒否しました: %s", exc)
            return str(exc)
        finally:
            conn.close()
        submitted = _room_selection_value(selection)
        current_value = _room_selection_value(current)
        if submitted == current_value:
            return None
        if submitted == rendered and current_value != rendered:
            # ページを開いた後に、最初の試合で作った部屋が選択に書き戻された(新しい部屋→続きの部屋)。
            # 選択欄を触っていないのに古い「新しい部屋」を送り返して部屋を分けてしまわないようにする
            _logger.info("設定画面(/admin)の大会・アリーナの部屋は、ページを開いた後に変わっていたため反映しませんでした")
            return None
        if match_activity.is_in_progress():
            _logger.warning("設定画面(/admin)の部屋の種類の切り替えを拒否しました: 試合の処理中です")
            return "試合の処理中は部屋の種類・大会・部屋を変えられません。試合が終わってから選び直してください。"
        private_room.set_room_selection(selection)
        _logger.info("設定画面(/admin)から部屋の種類の選択を変えました: %s -> %s", current_value, submitted)
        return None

    def _needs_room_setup(
        room_type_before: Optional[str], selection_before: Optional[private_room.RoomSelection]
    ) -> bool:
        """/adminの送信後に部屋の設定画面へ移るか(Issue #528、room_setup_pages.py参照)。

        専用部屋を選んでいて、起動時の確認がまだのとき・野良から専用部屋へ切り替えたとき・
        部屋の種類を変えたときに移る。大会・アリーナの部屋は「新しい部屋」のときだけで、「続き」では移らない。
        """
        if get_room_type() != "private":
            return False
        selection = private_room.get_room_selection()
        if selection is not None and selection.room_id is not None:
            return False
        if not startup_gate.is_confirmed() or room_type_before != "private":
            return True
        return selection != selection_before

    @app.post("/admin")
    def admin_update(
        room_type: str = Form(""),
        room_type_rendered: str = Form(""),
        detection_paused: str = Form("false"),
        allowed_players: str = Form(""),
        goal_record_mode: str = Form(...),
        rank_graph_match_limit: str = Form(...),
        rank_delta_distribution_scope: str = Form(...),
        obs_scene_switching_enabled: str = Form(""),
        log_level: str = Form(""),
        room_mode: str = Form(""),
        tournament_id: str = Form(""),
        tournament_room: str = Form(""),
        arena_room: str = Form(""),
        tournament_selection_rendered: str = Form(""),
    ):
        """/adminの唯一のフォーム送信を処理する(Issue #410、モジュールdocstring参照)。

        起動確認ゲート(Issue #379)の対象2項目(room_type・OBS_SCENE_SWITCHING_ENABLED)が
        未選択の場合はフィールド単位のエラーを返すが、**選択済みの項目は反映する**。
        片方だけ選んで送信した場合に、選んだ方をやり直さずに済むようにするため。
        両方選択済みなら、設定を反映したうえで起動確認(startup_gate.confirm_start())まで
        行い、main.py側のwait_for_confirmation()のブロックを解除する。

        Issue #440: detection_pausedは起動確認ゲートの対象外(常に選択済みの値を持ち、
        エラー・保留の対象にならない)ため、他のフィールドと独立してこの時点で即反映する。
        """
        new_detection_paused = detection_paused == "true"
        old_detection_paused = detection_pause.is_paused()
        if new_detection_paused != old_detection_paused:
            detection_pause.set_paused(new_detection_paused)
            _logger.info(
                "設定画面(/admin)から検知一時停止を切り替えました: %s -> %s",
                old_detection_paused,
                new_detection_paused,
            )

        field_errors: dict[str, str] = {}
        if not room_type:
            field_errors["error_room_type"] = "野良/専用部屋を選択してください。"
        if not obs_scene_switching_enabled:
            field_errors["error_obs_scene_switching"] = "OBSシーン自動切替を選択してください。"

        old_values = get_editable_settings()
        new_values = {
            "ALLOWED_PLAYERS": allowed_players,
            "GOAL_RECORD_MODE": goal_record_mode,
            "RANK_GRAPH_MATCH_LIMIT": rank_graph_match_limit,
            "RANK_DELTA_DISTRIBUTION_SCOPE": rank_delta_distribution_scope,
            # 未選択の場合は現在値をそのまま渡し、この項目だけ変更しないまま他の4項目を更新する
            # (update_editable_settingsは全項目が必須のため、空文字列は渡せない)
            "OBS_SCENE_SWITCHING_ENABLED": obs_scene_switching_enabled or old_values["OBS_SCENE_SWITCHING_ENABLED"],
            # Issue #472: フォームには常に含まれるが、欠けていた場合は現在値のまま変えない
            "NSS_TRACKER_LOG_LEVEL": log_level or old_values["NSS_TRACKER_LOG_LEVEL"],
        }
        try:
            update_editable_settings(new_values)
        except ConfigError as exc:
            _logger.warning("設定画面(/admin)からの更新が拒否されました: %s(送信値: %s)", exc, new_values)
            return RedirectResponse(f"/admin?error={quote(str(exc))}", status_code=303)
        if obs_scene_switching_enabled:
            # Issue #379: 空欄のプレースホルダーから明示的に選び直された場合のみ確認済みとみなす
            startup_gate.mark_obs_scene_switching_confirmed()
        if new_values != old_values:
            # Issue #440: detection_pausedがこのフォームに加わったことで、他の値を
            # 変えないまま送信する(一時停止だけ切り替える)頻度が上がった。値が
            # 実際に変わった場合だけログを出すようにし、無関係な再送信のたびに
            # 5項目分の値がそのまま出力されるノイズを避ける
            _logger.info("設定画面(/admin)から設定を更新しました: %s -> %s", old_values, new_values)
        if new_values["NSS_TRACKER_LOG_LEVEL"] != old_values["NSS_TRACKER_LOG_LEVEL"]:
            # Issue #472: ログレベルは起動時にmain.pyが一度だけロガーへ設定する値のため、
            # .envを書き換えるだけでは反映されない。その場でロガーのレベルを差し替える
            # (ハンドラ側はレベルを持たないため、ターミナル・ログファイルの両方に効く)。
            # 上の「設定を更新しました」ログを先に出してから差し替えるのは、WARNING以上へ
            # 上げた場合にこの変更自体の記録が消えないようにするため
            logging.getLogger("nss_tracker").setLevel(get_log_level())

        # Issue #528: 部屋の設定画面へ移るかを決めるため、反映前の状態を覚えておく
        room_type_before = get_room_type()
        selection_before = private_room.get_room_selection()
        if room_type and room_type == room_type_rendered and get_room_type() != room_type_rendered:
            # Issue #506: ページを開いた後に、ランクを賭けた試合の検知で設定が自動で野良へ
            # 切り替わっている(private_room.notify_ranked_match)。選択欄を触っていないのに
            # 古い値のまま送り返して専用部屋へ戻してしまわないよう、この項目だけ反映しない
            _logger.info(
                "設定画面(/admin)の野良/専用部屋は、ページを開いた後に%sへ切り替わっていたため反映しませんでした",
                get_room_type(),
            )
            room_type = ""
        if room_type:
            old_room_type = get_room_type()
            try:
                set_room_type(room_type)
            except ConfigError as exc:
                _logger.warning("設定画面(/admin)からの野良/専用部屋切り替えが拒否されました: %s", exc)
                return RedirectResponse(f"/admin?error={quote(str(exc))}", status_code=303)
            if room_type != old_room_type:
                _logger.info("設定画面(/admin)から野良/専用部屋設定を更新しました: %s -> %s", old_room_type, room_type)
            if room_type == "private":
                # Issue #506: 専用部屋を選び直したら、自動で野良へ切り替えた旨の表示を消す
                private_room.clear_auto_switch_notice()
                selection_error = _apply_room_selection(
                    room_mode, tournament_id, tournament_room, arena_room, tournament_selection_rendered
                )
                if selection_error:
                    return RedirectResponse(f"/admin?error={quote(selection_error)}", status_code=303)

        if field_errors:
            _logger.warning("設定画面(/admin)の未選択項目のため起動確認を保留しました: %s", sorted(field_errors))
            params = "&".join(f"{key}={quote(message)}" for key, message in field_errors.items())
            return RedirectResponse(f"/admin?{params}", status_code=303)

        if room_type and _needs_room_setup(room_type_before, selection_before):
            # Issue #528: 専用部屋を始めるときは部屋の設定画面へ移る。起動時の起動確認(OBS・YouTubeへの
            # 接続)は、そこで「部屋を作成」を押したときに行う
            _logger.info("設定画面(/admin)から部屋の設定画面へ移ります")
            return RedirectResponse("/private-rooms/new", status_code=303)
        if startup_gate.is_confirmed():
            return RedirectResponse("/admin?status=updated", status_code=303)
        try:
            startup_gate.confirm_start()
        except ConfigError as exc:
            # 通常はここに到達しない(上のfield_errorsで弾かれる)。防御的なフォールバック
            _logger.warning("設定画面(/admin)からの起動確認が拒否されました: %s", exc)
            return RedirectResponse(f"/admin?error={quote(str(exc))}", status_code=303)
        _logger.info("設定画面(/admin)から起動確認が完了しました。OBS・YouTube連携への接続を開始します")
        return RedirectResponse("/admin?status=confirmed", status_code=303)

    @app.get("/rank-entry")
    def rank_entry(
        request: Request,
        status: Optional[str] = None,
        error: Optional[str] = None,
        match_id: Optional[int] = None,
    ):
        context = {
            **_build_rank_entry_context(db_path),
            "status": status,
            "error": error,
            # Issue #409: ?match_id=Nでその試合のクリップを選択した状態で開く
            # (#408の健全性チェック一覧から該当試合へ飛ぶ導線で使う)
            "initial_match_id": match_id,
            "rank_entry_css_version": _static_asset_version("rank_entry.css"),
        }
        return _TEMPLATES.TemplateResponse(request, "rank_entry.html", context)

    @app.post("/rank-entry")
    def rank_entry_submit(
        match_id: int = Form(...),
        rank_after: str = Form(...),
        player_shortage: Optional[str] = Form(None),
    ):
        # Issue #449: 記録・修正した直後は最新の試合ではなく、今まさに記録した
        # その試合をもう一度表示する(記録漏れを遡って何試合分もまとめて記録する際、
        # 毎回最新試合へ戻されると順番に進めづらいため)。エラー時も同様に
        # match_idを保持し、入力し直す試合が変わってしまわないようにする
        #
        # Issue #462: 「味方が抜けて人数差あり」のチェックボックスは、ランク値の
        # パースより先に保存する。チェックを付けたのにランク値を打ち間違えた場合、
        # エラーで差し戻される際にチェックまで失われると入れ直しになるため
        # (未チェックのcheckboxはそもそも送信されないのでNoneで届く)
        shortage_value = player_shortage is not None
        conn = _connect(db_path)
        try:
            # Issue #440で学んだとおり、値が変わっていないのにログを出すとノイズに
            # なるため、実際に変わったときだけ更新・ログする。存在しない試合は
            # ここでは何もせず、後段のsave_manual_rank_after()のエラーに任せる
            current = fetch_match(conn, match_id)
            if current is not None and bool(current["player_shortage"]) != shortage_value:
                update_match_fields(conn, match_id, player_shortage=shortage_value)
                _logger.info(
                    "手動ランク入力(/rank-entry)から人数差フラグを更新しました: match_id=%d player_shortage=%s",
                    match_id,
                    shortage_value,
                )
            try:
                rank_after_value = float(rank_after)
            except ValueError:
                return RedirectResponse(
                    f"/rank-entry?match_id={match_id}&error={quote('数値を入力してください')}", status_code=303
                )
            try:
                save_manual_rank_after(conn, match_id, rank_after_value)
            except ValueError as exc:
                _logger.warning("手動ランク入力(/rank-entry)からの更新が拒否されました: %s", exc)
                return RedirectResponse(f"/rank-entry?match_id={match_id}&error={quote(str(exc))}", status_code=303)
        finally:
            conn.close()
        _logger.info("手動ランク入力(/rank-entry)からrank_afterを記録しました: match_id=%d rank_after=%s", match_id, rank_after_value)
        return RedirectResponse(f"/rank-entry?match_id={match_id}&status=saved", status_code=303)

    @app.post("/rank-entry/exclude")
    def rank_entry_exclude(match_id: int = Form(...), excluded: Optional[str] = Form(None)):
        """試合を記録対象外にする/対象外を解除する(Issue #479)。

        レッグバンドモード等、いつもの記録に含めたくない試合を、DBを手で触らずに
        外せるようにする。ランク入力とは別のフォームにしている(対象外にする試合は
        ランクを入力しないため)。未チェックのcheckboxは送信されないのでNoneで届く。
        """
        excluded_value = excluded is not None
        conn = _connect(db_path)
        try:
            set_match_excluded(conn, match_id, excluded_value)
        except ValueError as exc:
            _logger.warning("手動ランク入力(/rank-entry)からの記録対象外の切り替えが拒否されました: %s", exc)
            return RedirectResponse(f"/rank-entry?match_id={match_id}&error={quote(str(exc))}", status_code=303)
        finally:
            conn.close()
        _logger.info(
            "手動ランク入力(/rank-entry)から記録対象外を切り替えました: match_id=%d excluded=%s",
            match_id,
            excluded_value,
        )
        status = "excluded" if excluded_value else "included"
        return RedirectResponse(f"/rank-entry?match_id={match_id}&status={status}", status_code=303)

    # Issue #489: 記録漏れ試合の手動追加。入力 → 確認(POST /match-entry/confirm) →
    # 実行(POST /match-entry) → 完了(GET /match-entry/done)の流れ。DBを直接書き換える
    # (試合IDをずらす)ため、確認画面で「確認しました」にチェックするまで実行させず、
    # 実行直前にも条件を確かめ直してバックアップを取る
    def render_match_entry(request: Request, values: dict, errors: Optional[dict] = None, error: Optional[str] = None):
        context = {
            "values": values,
            "errors": errors or {},
            "error": error,
            "in_progress": match_activity.is_in_progress(),
            "vs_teams": _match_entry_vs_teams(),
            "vs_label_options": _MATCH_ENTRY_VS_LABEL_OPTIONS,
            "admin_css_version": _static_asset_version("admin.css"),
            "match_entry_css_version": _static_asset_version("match_entry.css"),
        }
        return _TEMPLATES.TemplateResponse(request, "match_entry.html", context)

    _IN_PROGRESS_MESSAGE = "試合中のため、いまは追加できません。試合が終わり試合間に戻ってから、もう一度お試しください。"

    @app.get("/match-entry")
    def match_entry(request: Request):
        return render_match_entry(request, _match_entry_default_values(db_path))

    @app.post("/match-entry/back")
    async def match_entry_back(request: Request):
        """確認画面の「戻って修正する」。入力値を保ったまま入力画面に戻す。"""
        form = await request.form()
        return render_match_entry(request, _match_entry_values_from_form(form))

    def plan_match_entry(form) -> tuple:
        """フォームを検証し、(入力値, 計画, 確認画面の内容, 入力欄ごとのエラー)を返す。"""
        entry, errors = manual_match.parse_form(form, now_jst())
        if entry is None:
            return None, None, None, errors
        conn = _connect(db_path)
        try:
            plan = plan_manual_match_insert(conn, entry, fetch_current_session_id(conn))
            context = _build_match_entry_confirm_context(conn, entry, plan)
        except manual_match.ManualMatchError as exc:
            return None, None, None, {exc.field: str(exc)}
        finally:
            conn.close()
        return entry, plan, context, {}

    @app.post("/match-entry/confirm")
    async def match_entry_confirm(request: Request):
        form = await request.form()
        values = _match_entry_values_from_form(form)
        if match_activity.is_in_progress():
            return render_match_entry(request, values, error=_IN_PROGRESS_MESSAGE)
        entry, plan, confirm_context, errors = await run_in_threadpool(plan_match_entry, form)
        if entry is None:
            return render_match_entry(request, values, errors=errors)
        context = {
            **confirm_context,
            "hidden_values": [
                (key, value) for key, value in values.items() if isinstance(value, str) and key != "rank_before_guess"
            ]
            + [(key, "on") for key in ("player_shortage", "vs_all_unknown") if values.get(key)],
            "admin_css_version": _static_asset_version("admin.css"),
            "match_entry_css_version": _static_asset_version("match_entry.css"),
        }
        return _TEMPLATES.TemplateResponse(request, "match_entry_confirm.html", context)

    def execute_match_entry(entry: manual_match.ManualMatchEntry) -> tuple[int, Path, bool]:
        conn = _connect(db_path)
        try:
            backup_path = _backup_before_match_entry(conn, db_path)
            _logger.info("記録漏れ試合の追加の前にDBをバックアップしました: %s", backup_path)
            new_id, plan = insert_manual_match(
                conn, entry, fetch_current_session_id(conn), before_commit=_shift_clip_files
            )
        finally:
            conn.close()
        return new_id, backup_path, plan.session_new_started_at is not None

    @app.post("/match-entry")
    async def match_entry_submit(request: Request):
        form = await request.form()
        values = _match_entry_values_from_form(form)
        if "confirmed" not in form:
            return render_match_entry(request, values, error="確認画面で「確認しました」にチェックを入れてから追加してください。")
        if match_activity.is_in_progress():
            return render_match_entry(request, values, error=_IN_PROGRESS_MESSAGE)
        entry, errors = manual_match.parse_form(form, now_jst())
        if entry is None:
            return render_match_entry(request, values, errors=errors)
        try:
            new_id, backup_path, past_session = await run_in_threadpool(execute_match_entry, entry)
        except manual_match.ManualMatchError as exc:
            _logger.warning("記録漏れ試合の追加が拒否されました: %s", exc)
            return render_match_entry(request, values, errors={exc.field: str(exc)})
        except Exception:
            _logger.exception("記録漏れ試合の追加に失敗しました(DBの変更は取り消しました)")
            return render_match_entry(
                request, values, error="追加に失敗したため、変更を取り消しました。詳しくはターミナルのログを確認してください。"
            )
        return RedirectResponse(
            f"/match-entry/done?match_id={new_id}&backup={quote(backup_path.name)}"
            + ("&past_session=1" if past_session else ""),
            status_code=303,
        )

    @app.get("/match-entry/done")
    def match_entry_done(request: Request, match_id: int, backup: str = "", past_session: bool = False):
        context = {
            "match_id": match_id,
            "past_session": past_session,
            "backup_path": f"{_MATCH_ENTRY_BACKUP_DIR_NAME}/{backup}" if backup else None,
            "admin_css_version": _static_asset_version("admin.css"),
            "match_entry_css_version": _static_asset_version("match_entry.css"),
        }
        return _TEMPLATES.TemplateResponse(request, "match_entry_done.html", context)

    # Issue #528: 部屋の設定画面。/private-rooms/{room_id}より先に登録する("new"を部屋のidとして扱わないため)
    room_setup_pages.register_routes(app, db_path, _TEMPLATES, _static_asset_version, _connect)
    # Issue #536: 大会の部屋の出場メンバーと交代
    room_lineup_pages.register_routes(app, db_path, _connect)

    @app.get("/private-rooms")
    def private_rooms(request: Request):
        """専用部屋の一覧(Issue #509)。ブラウザで見るだけのページで、自動更新はしない。"""
        context = {
            **_build_private_rooms_context(db_path),
            "private_rooms_css_version": _static_asset_version("private_rooms.css"),
        }
        return _TEMPLATES.TemplateResponse(request, "private_rooms.html", context)

    @app.get("/private-rooms/{room_id}")
    def private_room_detail(
        request: Request,
        room_id: int,
        status: Optional[str] = None,
        error: Optional[str] = None,
        new_room: Optional[int] = None,
        sides_error: Optional[str] = None,
        fix_match: Optional[int] = None,
        fix_error: Optional[str] = None,
        alias_error: Optional[str] = None,
        linked: Optional[int] = None,
        lineup_error: Optional[str] = None,
    ):
        """専用部屋の個別ページ(Issue #509/#511)。"""
        context = _build_private_room_context(db_path, room_id)
        if context is None:
            raise HTTPException(status_code=404, detail="専用部屋が見つかりません")
        context["private_rooms_css_version"] = _static_asset_version("private_rooms.css")
        context["status"] = status
        context["error"] = error
        context["new_room_id"] = new_room
        context["sides_error"] = sides_error
        # Issue #530: 試合ごとに直す欄の誤り(その試合の欄を開いたまま出す)と、登録できなかったエイリアス
        context["fix_match"] = fix_match
        context["fix_error"] = fix_error
        context["alias_error"] = alias_error
        context["linked"] = linked
        # Issue #536: 出場メンバー・交代の入力の誤り
        context["lineup_error"] = lineup_error
        return _TEMPLATES.TemplateResponse(request, "private_room.html", context)

    @app.post("/private-rooms/{room_id}")
    def private_room_update(
        room_id: int,
        title: str = Form(""),
        host_name: str = Form(""),
        started_at: str = Form(""),
        tournament_id: str = Form(""),
        tournament_kind: str = Form("practice"),
        stage_name: str = Form(""),
    ):
        """専用部屋のタイトル・主催者名・開始時刻と、大会の紐付けを保存する(Issue #511/#518)。

        空欄はNULLとして保存する。開始時刻を空欄にすると、自動(最初の試合の記録時刻)に戻る。
        大会を「なし」にすると普通の専用部屋に戻る。段階名は本番の部屋にだけ残す。
        """
        try:
            stage_name_value = tournament_core.clean_stage_name(stage_name)
        except tournament_core.TournamentInputError as error:
            return RedirectResponse(f"/private-rooms/{room_id}?error={quote(str(error))}", status_code=303)
        tournament_id_value = int(tournament_id) if tournament_id.strip().isdigit() else None
        started_at_value = None
        if started_at.strip():
            try:
                started_at_value = datetime.strptime(started_at.strip(), "%Y-%m-%dT%H:%M").replace(tzinfo=JST)
            except ValueError:
                return RedirectResponse(
                    f"/private-rooms/{room_id}?error={quote('開始時刻の形式が正しくありません')}", status_code=303
                )
        conn = _connect(db_path)
        try:
            update_private_room(
                conn,
                room_id,
                title=title.strip() or None,
                host_name=host_name.strip() or None,
                started_at=started_at_value,
            )
            # Issue #569: アリーナの部屋は大会に紐付けない(編集欄にも出していない)
            if arena_room_db.fetch_room(conn, room_id) is None:
                set_private_room_tournament(
                    conn,
                    room_id,
                    tournament_id=tournament_id_value,
                    tournament_kind=tournament_kind,
                    stage_name=stage_name_value,
                )
        except ValueError:
            raise HTTPException(status_code=404, detail="専用部屋が見つかりません")
        finally:
            conn.close()
        return RedirectResponse(f"/private-rooms/{room_id}?status=saved", status_code=303)

    def _private_room_change_blocked(room_id: int, action: str) -> Optional[RedirectResponse]:
        """試合の処理中は部屋を分ける・つなげる操作を受け付けない(Issue #513)。"""
        if not match_activity.is_in_progress():
            return None
        _logger.warning("専用部屋(private_rooms.id=%d)の%sを拒否しました: 試合の処理中です", room_id, action)
        message = f"試合の処理中は部屋を{action}られません。試合が終わってから操作してください。"
        return RedirectResponse(f"/private-rooms/{room_id}?error={quote(message)}", status_code=303)

    @app.post("/private-rooms/{room_id}/members")
    async def private_room_members_update(request: Request, room_id: int):
        """部屋のメンバーを保存する(Issue #528)。誤りがあれば入力を残したまま同じページで知らせる。"""
        form = await request.form()

        def _error(message: str):
            _logger.warning("専用部屋(private_rooms.id=%d)のメンバーを保存できませんでした: %s", room_id, message)
            context = _build_private_room_context(db_path, room_id)
            if context is None:
                raise HTTPException(status_code=404, detail="専用部屋が見つかりません")
            conn = _connect(db_path)
            try:
                context.update(
                    room_setup_pages.members_form_context(
                        conn, room_setup_pages.rows_from_form(form), arena=context["arena_room"] is not None
                    )
                )
            finally:
                conn.close()
            context.update(
                {
                    "status": None,
                    "error": None,
                    "member_error": message,
                    "private_rooms_css_version": _static_asset_version("private_rooms.css"),
                }
            )
            return _TEMPLATES.TemplateResponse(request, "private_room.html", context)

        try:
            members = room_setup_pages.parse_members(form)
        except PlayerInputError as exc:
            return _error(str(exc))
        conn = _connect(db_path)
        try:
            if fetch_private_room(conn, room_id) is None:
                raise HTTPException(status_code=404, detail="専用部屋が見つかりません")
            if arena_room_db.fetch_room(conn, room_id) is not None:
                arena_room_db.check_member_count(len(members))
            room_member_db.replace_room_members(conn, room_id, members)
            # Issue #529: ゲーム内の名前が増えた・直ったら、まだ誰か決まっていない出場者を割り当て直す
            participant_db.reassign_room(conn, room_id)
        except (PlayerInputError, ArenaInputError) as exc:
            return _error(str(exc))
        finally:
            conn.close()
        return RedirectResponse(f"/private-rooms/{room_id}?status=members_saved", status_code=303)

    @app.post("/private-rooms/{room_id}/sides")
    async def private_room_sides_update(request: Request, room_id: int):
        """大会の部屋の対戦の組み合わせを保存し、未確定の出場者を割り当て直す(Issue #529)。"""
        form = await request.form()
        conn = _connect(db_path)
        try:
            row = fetch_private_room(conn, room_id)
            if row is None or row["tournament_id"] is None:
                raise HTTPException(status_code=404, detail="大会の部屋が見つかりません")
            try:
                sides = room_setup_pages.parse_side_entries(conn, row["tournament_id"], form)
            except room_setup_pages.SideEntryError as exc:
                _logger.warning("専用部屋(private_rooms.id=%d)の対戦の組み合わせを保存できませんでした: %s", room_id, exc)
                return RedirectResponse(f"/private-rooms/{room_id}?sides_error={quote(str(exc))}", status_code=303)
            participant_db.replace_room_side_entries(conn, room_id, sides["mine"], sides["opponent"])
            participant_db.reassign_room(conn, room_id)
        finally:
            conn.close()
        return RedirectResponse(f"/private-rooms/{room_id}?status=sides_saved", status_code=303)

    def _link_redirect(room_id: int, status: str, failures: list[str], extra: str = "") -> RedirectResponse:
        url = f"/private-rooms/{room_id}?status={status}{extra}"
        if failures:
            url += f"&alias_error={quote('、'.join(failures))}"
        return RedirectResponse(url, status_code=303)

    @app.post("/private-rooms/{room_id}/unresolved")
    async def private_room_unresolved_update(request: Request, room_id: int):
        """読み取りで決まらなかった名前をまとめてプレイヤーに結び付ける(Issue #530)。"""
        form = await request.form()
        conn = _connect(db_path)
        try:
            if fetch_private_room(conn, room_id) is None:
                raise HTTPException(status_code=404, detail="専用部屋が見つかりません")
            changed, failures = room_link_pages.apply_unresolved(conn, room_id, form)
        finally:
            conn.close()
        return _link_redirect(room_id, "unresolved_saved", failures, f"&linked={changed}")

    @app.post("/private-rooms/{room_id}/matches/{match_id}/links")
    async def private_room_match_links_update(request: Request, room_id: int, match_id: int):
        """試合の出場者・得点・アシストを手で直す(Issue #530)。"""
        form = await request.form()
        conn = _connect(db_path)
        try:
            match = conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (match_id,)).fetchone()
            if match is None or match["private_room_id"] != room_id:
                raise HTTPException(status_code=404, detail="試合が見つかりません")
            try:
                failures = room_link_pages.apply_match_fix(conn, room_id, match_id, form)
            except participant_db.LinkInputError as exc:
                _logger.warning("試合(matches.id=%d)の結び付けを保存できませんでした: %s", match_id, exc)
                return RedirectResponse(
                    f"/private-rooms/{room_id}?fix_match={match_id}&fix_error={quote(str(exc))}#match-{match_id}",
                    status_code=303,
                )
        finally:
            conn.close()
        return _link_redirect(room_id, "links_saved", failures, f"&fix_match={match_id}")

    @app.post("/private-rooms/{room_id}/team-color")
    def private_room_team_color(room_id: int, mine_color: str = Form("")):
        """自チームの色を手で選ぶ(Issue #545)。'auto'で自動(VS画面のチームカラー)に戻す。"""
        value = None if mine_color == "auto" else mine_color
        conn = _connect(db_path)
        try:
            if fetch_private_room(conn, room_id) is None:
                raise HTTPException(status_code=404, detail="専用部屋が見つかりません")
            try:
                set_private_room_mine_color(conn, room_id, value)
            except ValueError as error:
                return RedirectResponse(f"/private-rooms/{room_id}?error={quote(str(error))}#lineup", status_code=303)
        finally:
            conn.close()
        return RedirectResponse(f"/private-rooms/{room_id}#lineup", status_code=303)

    @app.post("/private-rooms/{room_id}/split")
    def private_room_split(room_id: int, match_id: int = Form(...)):
        """指定した試合以降を新しい部屋に移す(Issue #513)。"""
        blocked = _private_room_change_blocked(room_id, "分け")
        if blocked is not None:
            return blocked
        conn = _connect(db_path)
        try:
            if fetch_private_room(conn, room_id) is None:
                raise HTTPException(status_code=404, detail="専用部屋が見つかりません")
            try:
                new_room_id = split_private_room(conn, room_id, match_id)
            except ValueError as error:
                _logger.warning("専用部屋(private_rooms.id=%d)を分けられませんでした: %s", room_id, error)
                return RedirectResponse(
                    f"/private-rooms/{room_id}?error={quote('その試合からは分けられません。')}", status_code=303
                )
        finally:
            conn.close()
        return RedirectResponse(f"/private-rooms/{room_id}?status=split&new_room={new_room_id}", status_code=303)

    @app.post("/private-rooms/{room_id}/merge")
    def private_room_merge(room_id: int, target_room_id: int = Form(...)):
        """時刻が隣り合う部屋とつなげる(Issue #513)。残るのは先の部屋で、そのページへ移る。"""
        blocked = _private_room_change_blocked(room_id, "つなげ")
        if blocked is not None:
            return blocked
        conn = _connect(db_path)
        try:
            if fetch_private_room(conn, room_id) is None:
                raise HTTPException(status_code=404, detail="専用部屋が見つかりません")
            previous_row, next_row = fetch_adjacent_private_rooms(conn, room_id)
            if previous_row is not None and previous_row["id"] == target_room_id:
                earlier_id, later_id = target_room_id, room_id
            elif next_row is not None and next_row["id"] == target_room_id:
                earlier_id, later_id = room_id, target_room_id
            else:
                _logger.warning(
                    "専用部屋(private_rooms.id=%d)とつなげられませんでした: private_rooms.id=%d は隣り合う部屋ではありません",
                    room_id,
                    target_room_id,
                )
                return RedirectResponse(
                    f"/private-rooms/{room_id}?error={quote('時刻が隣り合う部屋とだけつなげられます。')}", status_code=303
                )
            merge_private_rooms(conn, earlier_id, later_id)
        finally:
            conn.close()
        return RedirectResponse(f"/private-rooms/{earlier_id}?status=merged", status_code=303)

    @app.get("/health-check")
    def health_check(request: Request, status: Optional[str] = None, error: Optional[str] = None):
        """DB全体のランク記録の矛盾を一覧表示する(Issue #408)。

        `/rank-entry`と異なり自動更新(ポーリング)は入れない。見返して直すための
        ページなのでリロードで足り、自動更新があると入力途中のフォームが差し替わる
        事故が起きる(Issue #307で`/rank-entry`が実際に踏んだ不具合)。
        """
        context = {
            **_build_health_check_context(db_path),
            "status": status,
            "error": error,
            "health_check_css_version": _static_asset_version("health_check.css"),
        }
        return _TEMPLATES.TemplateResponse(request, "health_check.html", context)

    @app.post("/health-check/rank-after")
    def health_check_rank_after(match_id: int = Form(...), rank_after: str = Form(...)):
        """一覧から直接rank_afterを修正する(Issue #408)。

        クリップが残っていない試合はこのページ以外に直す手段が無いため
        (`/rank-entry`はディスク上のクリップを列挙して表示対象を決めている)。
        書き込み自体は`/rank-entry`と同じ`db.save_manual_rank_after()`を使うため、
        rank_beforeチェーンの連動更新・確認済み警告のクリアもそのまま効く。
        """
        try:
            rank_after_value = float(rank_after)
        except ValueError:
            return RedirectResponse(f"/health-check?error={quote('数値を入力してください')}", status_code=303)
        conn = _connect(db_path)
        try:
            save_manual_rank_after(conn, match_id, rank_after_value)
        except ValueError as exc:
            _logger.warning("健全性チェック(/health-check)からの更新が拒否されました: %s", exc)
            return RedirectResponse(f"/health-check?error={quote(str(exc))}", status_code=303)
        finally:
            conn.close()
        _logger.info(
            "健全性チェック(/health-check)からrank_afterを修正しました: match_id=%d rank_after=%s",
            match_id,
            rank_after_value,
        )
        return RedirectResponse("/health-check?status=saved", status_code=303)

    @app.post("/health-check/warnings")
    def health_check_warning_ack(match_id: int = Form(...), rule_code: str = Form(...), action: str = Form(...)):
        """一覧から警告を「確認済み」にする/取り消す(Issue #408)。

        `/rank-entry`側(#407)と同じ`match_rank_warning_acks`テーブルを共有するため、
        どちらで確認済みにしても両方の画面に反映される。Issue #441:
        `match_warnings.RULE_CODES`(ルールK)もこのページ限定で確認済みにできる。
        """
        if rule_code not in rank_warnings.RULE_CODES and rule_code not in match_warnings.RULE_CODES:
            _logger.warning("不明なルールコードのため警告の更新を拒否しました: %s", rule_code)
            return RedirectResponse(f"/health-check?error={quote('不明なルールコードです')}", status_code=303)
        conn = _connect(db_path)
        try:
            if action == "unacknowledge":
                delete_rank_warning_ack(conn, match_id, rule_code)
                _logger.info("ランク警告の確認済みを取り消しました: match_id=%d rule=%s", match_id, rule_code)
            else:
                save_rank_warning_ack(conn, match_id, rule_code)
                _logger.info("ランク警告を確認済みにしました: match_id=%d rule=%s", match_id, rule_code)
        finally:
            conn.close()
        return RedirectResponse("/health-check", status_code=303)

    @app.post("/health-check/match")
    def health_check_update_match(
        match_id: int = Form(...),
        result: str = Form(...),
        room_type: str = Form(...),
        player_shortage: Optional[str] = Form(None),
        excluded: Optional[str] = Form(None),
    ):
        """一覧から直接result/room_type/player_shortageを修正する(Issue #442、#462)。

        Issue #433(テニスのVS画面をサッカーの試合開始と誤検知)のようなレコードを
        その場で直せるようにする。rank_before/rank_afterは対象外(既存の入力
        フォームと機能が重複するため)。

        Issue #462: 「味方が抜けて人数差あり」を追加した。クリップが残っていない
        過去の試合もここから立てられる(`/rank-entry`はクリップのある試合しか開けない)。
        未チェックのcheckboxは送信されないのでNoneで届く。

        Issue #479: 「記録対象外」も同じフォームで切り替える。クリップの無い
        ランクを賭けない試合(レッグバンドモードの試合の一部等)はここからしか
        立てられない。rank_beforeチェーンの張り直しは`db.set_match_excluded()`が担う。
        """
        shortage_value = player_shortage is not None
        excluded_value = excluded is not None
        conn = _connect(db_path)
        try:
            update_match_fields(
                conn, match_id, result=result, room_type=room_type, player_shortage=shortage_value
            )
            set_match_excluded(conn, match_id, excluded_value)
        except ValueError as exc:
            _logger.warning("健全性チェック(/health-check)からの試合修正が拒否されました: %s", exc)
            return RedirectResponse(f"/health-check?error={quote(str(exc))}", status_code=303)
        finally:
            conn.close()
        _logger.info(
            "健全性チェック(/health-check)から試合を修正しました: "
            "match_id=%d result=%s room_type=%s player_shortage=%s excluded=%s",
            match_id,
            result,
            room_type,
            shortage_value,
            excluded_value,
        )
        return RedirectResponse("/health-check?status=match-updated", status_code=303)

    @app.post("/health-check/match/delete")
    def health_check_delete_match(match_id: int = Form(...)):
        """一覧から試合レコードを関連テーブル・クリップごと削除する(Issue #442)。

        DB側の削除(goals/vs_slot_ranks/match_rank_warning_acksの連動削除)は
        `db.delete_match()`が担う。クリップファイルの削除はDBに依存しない
        web/server.py側の責務として、ここでまとめて行う。
        """
        conn = _connect(db_path)
        try:
            # Issue #525: VS画面のスクリーンショットも消す(ファイルの削除はクリップと同じくここで行う)
            screenshot = conn.execute("SELECT vs_screenshot FROM matches WHERE id = ?", (match_id,)).fetchone()
            delete_match(conn, match_id)
        except ValueError as exc:
            _logger.warning("健全性チェック(/health-check)からの試合削除が拒否されました: %s", exc)
            return RedirectResponse(f"/health-check?error={quote(str(exc))}", status_code=303)
        finally:
            conn.close()
        for clips_dir in (DEFAULT_CLIPS_DIR, GAUGE_CLIPS_DIR):
            (clips_dir / f"{match_id}.mp4").unlink(missing_ok=True)
        if screenshot is not None:
            vs_screenshots.delete(screenshot[0])
        _logger.info("健全性チェック(/health-check)から試合を削除しました: match_id=%d", match_id)
        return RedirectResponse("/health-check?status=match-deleted", status_code=303)

    @app.post("/rank-entry/warnings")
    def rank_entry_warning_ack(match_id: int = Form(...), rule_code: str = Form(...), action: str = Form(...)):
        """入力値検証の警告を「確認済み」にする/取り消す(Issue #407)。

        警告には原理的に無くせない誤検知が含まれる(チームの人数がDBに記録されて
        いないため、味方が抜けて3人になった試合のΔ=0を区別できない。
        rank_warnings.pyのモジュールdocstring参照)。試合が溜まってきたときに
        確認済みの警告が残り続けて新しい警告に気付けなくなるのを避けるため、
        人間が確認したうえで個別に消せるようにする。
        """
        # Issue #449: rank_entry_submit()と同じ理由で、確認済みにした試合へ
        # そのまま留まるようにする(以前はmatch_idを持たず最新試合へ飛んでいた)
        if rule_code not in rank_warnings.RULE_CODES:
            _logger.warning("不明なルールコードのため警告の更新を拒否しました: %s", rule_code)
            return RedirectResponse(
                f"/rank-entry?match_id={match_id}&error={quote('不明なルールコードです')}", status_code=303
            )
        conn = _connect(db_path)
        try:
            if action == "unacknowledge":
                delete_rank_warning_ack(conn, match_id, rule_code)
                _logger.info("ランク警告の確認済みを取り消しました: match_id=%d rule=%s", match_id, rule_code)
            else:
                save_rank_warning_ack(conn, match_id, rule_code)
                _logger.info("ランク警告を確認済みにしました: match_id=%d rule=%s", match_id, rule_code)
        finally:
            conn.close()
        return RedirectResponse(f"/rank-entry?match_id={match_id}", status_code=303)

    @app.get("/api/rank-entry-clips")
    def rank_entry_clips() -> dict:
        return _build_rank_entry_context(db_path)

    @app.get("/rank-entry/clips/{match_id}.mp4")
    def rank_entry_clip_file(match_id: int):
        clip_path = DEFAULT_CLIPS_DIR / f"{match_id}.mp4"
        if not clip_path.is_file():
            raise HTTPException(status_code=404, detail="クリップが見つかりません")
        return FileResponse(clip_path, media_type="video/mp4")

    @app.get("/vs-screenshots/{name}")
    def vs_screenshot_file(name: str):
        """専用部屋・大会のVS画面のスクリーンショット(Issue #525)。"""
        path = vs_screenshots.path_for(name)
        if path is None:
            raise HTTPException(status_code=404, detail="VS画面が見つかりません")
        return FileResponse(path, media_type="image/jpeg")

    @app.get("/rank-entry/gauge-clips/{match_id}.mp4")
    def rank_entry_gauge_clip_file(match_id: int):
        clip_path = GAUGE_CLIPS_DIR / f"{match_id}.mp4"
        if not clip_path.is_file():
            raise HTTPException(status_code=404, detail="クリップが見つかりません")
        return FileResponse(clip_path, media_type="video/mp4")

    @app.get("/api/rank-history")
    def rank_history() -> dict:
        return {"matches": _fetch_rank_history(db_path)}

    @app.get("/overlay/rank-graph")
    def overlay_rank_graph(request: Request):
        history = _fetch_rank_history(db_path)
        summary = _fetch_rank_graph_summary(db_path)
        epoch = match_transition.get_between_matches_epoch()
        svg = _render_rank_graph_svg(history, summary, epoch=epoch)
        context = {
            "svg": svg,
            "refresh_interval_ms": _RANK_GRAPH_REFRESH_INTERVAL_MS,
            "debug_bg_style": _overlay_debug_bg_style(request),
        }
        return _TEMPLATES.TemplateResponse(request, "overlay_rank_graph.html", context)

    @app.get("/overlay/goal-stats-winrate")
    def overlay_goal_stats_winrate(request: Request):
        players = _fetch_goal_stats(db_path)
        # 許可リストが1名(=配信者本人)だけの場合、プレイヤー名を表示する意味が
        # 無い(自明なため)上、配信画面に自分の実名を出したくない場合もあるため、
        # 名前を出さない簡略表示に切り替える(ユーザーとの相談で決定)
        single_player_mode = len(get_allowed_players()) == 1
        winrate_data = _fetch_winrate(db_path)
        session_fill = _diverging_bar_fill_percents(winrate_data["session"])
        cumulative_fill = _diverging_bar_fill_percents(winrate_data["cumulative"])
        context = {
            "players": players,
            "single_player_mode": single_player_mode,
            "session": winrate_data["session"],
            "session_win_rate_text": _format_win_rate_text(winrate_data["session"]),
            "session_win_fill_pct": session_fill["win"],
            "session_lose_fill_pct": session_fill["lose"],
            "cumulative": winrate_data["cumulative"],
            "cumulative_win_rate_text": _format_win_rate_text(winrate_data["cumulative"]),
            "cumulative_win_fill_pct": cumulative_fill["win"],
            "cumulative_lose_fill_pct": cumulative_fill["lose"],
            "refresh_interval_ms": _OVERLAY_REFRESH_INTERVAL_MS,
            "debug_bg_style": _overlay_debug_bg_style(request),
        }
        return _TEMPLATES.TemplateResponse(request, "overlay_goal_stats_winrate.html", context)

    @app.get("/api/match-log")
    def match_log() -> dict:
        return {"results": _fetch_match_log(db_path)}

    @app.get("/overlay/match-log")
    def overlay_match_log(request: Request):
        results = _fetch_match_log(db_path)
        badges = _build_match_log_badges(results)
        context = {
            "badges": badges,
            "refresh_interval_ms": _OVERLAY_REFRESH_INTERVAL_MS,
            "debug_bg_style": _overlay_debug_bg_style(request),
        }
        return _TEMPLATES.TemplateResponse(request, "overlay_match_log.html", context)

    @app.get("/api/vs-rank-comparison")
    def vs_rank_comparison() -> dict:
        comparison = _fetch_vs_rank_comparison(db_path)
        if comparison is None:
            return {"mine": None, "opponent": None}
        return comparison

    @app.get("/overlay/vs-rank-comparison")
    def overlay_vs_rank_comparison(request: Request):
        comparison = _fetch_vs_rank_comparison(db_path)
        # スナップショットが1件も無い・直近の試合でVS画面を見逃した場合も表示形式
        # 自体は崩さず、値を"-"にするだけにする(ユーザーとの相談で決定、Issue #276で
        # "none"から変更)。チームカラーも同様に、検知できていない場合・青系/ピンク系の
        # どちらにも分類できなかった場合(Issue #424)は_DEFAULT_TEAM_COLORにする
        context = (
            {
                "mine_value": _format_vs_rank_value(comparison["mine"]),
                "opponent_value": _format_vs_rank_value(comparison["opponent"]),
                "mine_team_color": comparison["mine_team_color"],
                "opponent_team_color": comparison["opponent_team_color"],
            }
            if comparison is not None
            else {
                "mine_value": "-",
                "opponent_value": "-",
                "mine_team_color": _DEFAULT_TEAM_COLOR,
                "opponent_team_color": _DEFAULT_TEAM_COLOR,
            }
        )
        # 他ウィジェットより短い間隔にし、VS画面確定後できるだけ早く新しい試合の
        # 値に切り替わるようにする(#100、ユーザーとの相談で決定)
        context["refresh_interval_ms"] = _VS_RANK_COMPARISON_REFRESH_INTERVAL_MS
        context["debug_bg_style"] = _overlay_debug_bg_style(request)
        # Issue #438: 試合間リセット(空スナップショット、main.py側)による"-"表示と、
        # セッション開始直後でまだ一度もVS画面を検知していない(#359)"-"表示を区別する
        # ためのepoch。overlay-refresh.jsのcountモードが、"-"→数値の遷移時にこの値を
        # 見て、リセット後(epoch > 0)ならカウントアップ演出を再生し、セッション開始直後
        # (epoch == 0)なら従来どおり無演出にする(rank-graphのsignalモードと同じ
        # match_transition.get_between_matches_epoch()を流用)
        context["epoch"] = match_transition.get_between_matches_epoch()
        return _TEMPLATES.TemplateResponse(request, "overlay_vs_rank_comparison.html", context)

    @app.get("/api/rank-delta-distribution")
    def rank_delta_distribution() -> dict:
        return _fetch_rank_delta_distribution(db_path)

    @app.get("/overlay/rank-delta-distribution")
    def overlay_rank_delta_distribution(request: Request):
        distribution = _fetch_rank_delta_distribution(db_path)
        svg = _render_rank_delta_box_plot_svg(distribution["win"], distribution["lose"])
        context = {
            "svg": svg,
            "refresh_interval_ms": _OVERLAY_REFRESH_INTERVAL_MS,
            "debug_bg_style": _overlay_debug_bg_style(request),
        }
        return _TEMPLATES.TemplateResponse(request, "overlay_rank_delta_distribution.html", context)

    @app.get("/overlay/dive-time")
    def overlay_dive_time(request: Request):
        state = youtube_chat.get_dive_time_state()
        context = {
            "dive_time_mode": state.mode if state is not None else None,
            "dive_time": state.time if state is not None else None,
            "snipe_target": state.snipe_target if state is not None else None,
            "refresh_interval_ms": _DIVE_TIME_REFRESH_INTERVAL_MS,
            "debug_bg_style": _overlay_debug_bg_style(request),
        }
        return _TEMPLATES.TemplateResponse(request, "overlay_dive_time.html", context)

    # Issue #584: 普段の配信画面の時計。以前はリポジトリの外のHTMLをOBSが直接開いていた
    @app.get("/overlay/clock")
    def overlay_clock(request: Request):
        context = {
            "css_version": _static_asset_version("overlay_clock.css"),
            "js_version": _static_asset_version("overlay_clock.js"),
            "debug_bg_style": _overlay_debug_bg_style(request),
        }
        return _TEMPLATES.TemplateResponse(request, "overlay_clock.html", context)

    # Issue #257: 全overlayルートの登録が終わった時点で1回だけ組み立てる
    # (リクエストのたびに再計算する必要は無く、ラベル追記漏れがあれば
    # アプリ起動時=create_app()呼び出し時点でRuntimeErrorにより気づける)
    # Issue #517: プレイヤー管理ページ(server.pyが大きくなりすぎないよう別モジュールに置く)
    player_pages.register_routes(app, db_path, _TEMPLATES, _static_asset_version, _connect)
    # Issue #554: アリーナの集計ページ
    arena_pages.register_routes(
        app, db_path, _TEMPLATES, _static_asset_version, _connect, _overlay_debug_bg_style
    )
    # Issue #518: 大会一覧・大会ページ(同じ理由で別モジュール)
    tournament_pages.register_routes(
        app, db_path, _TEMPLATES, _static_asset_version, _connect, _private_room_summary, _private_room_counts_text
    )

    # Issue #522: 大会固有のページ・ウィジェット
    tournament_context = tournament_registry.WebContext(
        db_path=db_path,
        connect=_connect,
        static_asset_version=_static_asset_version,
        overlay_debug_bg_style=_overlay_debug_bg_style,
        room_team_colors=_room_team_colors,
    )
    for module in tournament_registry.MODULES:
        module.register_routes(app, tournament_context)

    app.state.overlay_links = _overlay_widget_links(app)
    app.state.page_link_groups = _admin_page_link_groups(app)

    return app
