"""試合結果・ゴールのSQLiteへの保存。

DBファイルの保存先は`.env`の`DB_PATH`で指定する(必須、未設定時は
`connect()`呼び出し時に`ConfigError`。config.get_db_path参照)。

日時カラムは2種類ある:
- detected_at: 試合結果/ゴールを検知した実時刻(ドメイン上の日時)。期間で
  絞り込むグラフ集計等はこちらを使う
- created_at / updated_at: レコード自体の作成・更新時刻(監査用の一般的な
  カラム)。今後追加するテーブルにも同様に持たせる想定

いずれもJST(日本標準時、timeutil.now_jst参照)で保存する。個人利用(日本国内)
のみを想定しており、UTCで保存すると目視確認時に9時間ズレて分かりにくいため。

goalsテーブルはmatches.idをmatch_idとして参照する(matchesテーブル自体には
先回りして将来項目を持たせない、という既存方針どおり)。得点者名がOCRで
全く読み取れなかった場合(scorer_nameがNone)、save_goal()は何も挿入せず
Noneを返す(このケースは.envのGOAL_RECORD_MODEに関わらず一律)。

GOAL_RECORD_MODE(Issue #88)は許可リスト(config.is_allowed_player())の
扱いを3種類から選べる:
- "all": 許可リストに関係なく得点者・アシストを両方そのまま記録する
- "allowlist"(従来の挙動): 得点者・アシストのどちらか一方でも許可リストに
  あれば、両方の名前をそのまま記録する。どちらも許可リストに無い場合は
  何も挿入せずNoneを返す(ローカル運用のみのため、許可リスト外の実名が
  DBに残ること自体は許容する、という判断)
- "allowlist_redact": 得点者・アシストのどちらか一方でも許可リストにあれば
  記録するが、DBに載る名前は許可リストにあるものだけにする(許可リスト外の
  名前はNULLで保存する)。このためgoals.scorer_nameはNOT NULL制約を持たない
  (_migrate_goals_scorer_name_nullable参照)

save_goal()が保存しなかった場合、その理由(得点者名が読み取れなかった/
許可リスト外)をログに残すが、許可リスト外の実名自体はログにも出さない
(ログファイルはgit管理外とはいえ、記録しないと決めた実名を別の場所に
書き出さないため)。

vs_slot_ranksテーブルは、VS画面(マッチング完了)確定時点の両チーム最大4人分の
ランクバッジを1行=1スロット(最大1試合あたり8行)で保存する。goalsテーブルと
同じくmatches.idをmatch_idとして参照する。名前を持たない(ランクの数値のみを
記録する、個人の識別情報は持たない設計。CLAUDE.md・Issue #39参照)ため、goals
のような許可リストによるフィルタリングは行わない。rank_tierは∞/S/A帯内の数値、
rank_tier_labelは'∞'/'S'/'A'のいずれか(Issue #40)。B/C/D/Eバッジ・ランク非表示・
読み取り失敗はいずれも区別せずrank_tier/rank_tier_labelともNULLのまま全スロット分
そのまま保存する(detection.vs_rank側もポリシーを持たず見えたものをそのまま報告
する設計と対応させている)。rank_tier_label列追加時に既存DBファイルへの移行関数を
用意し忘れており、VS画面検知が実機で機能する(Issue #116)まで発覚しなかった
(Issue #119、_migrate_vs_slot_ranks_add_rank_tier_label参照)。

vs_rank_snapshots/vs_rank_snapshot_slotsテーブルは、対戦相手ランク比較ウィジェット
(web/server.py、Issue #100/#113/#145)が試合結果確定を待たずに即座に表示を更新
できるようにするための「直近VS画面スナップショット」を保存する。vs_slot_ranks
(試合結果確定時にmatches.idと紐づけてまとめて保存、履歴データ用)とは別に、
VS画面確定を検知した瞬間(state.match_state.MatchStateMachine.pop_vs_screen_event
参照)にmain.pyが即書き込む。ウィジェット側は常に最新の1件(id最大)だけを見る
(matches/vs_slot_ranksと異なり過去の試合ごとの履歴として使う想定は無いため、
古い行を削除せず単純に追記し続けてよい)。VS画面を見逃した試合が終了した際は、
mine_team_color/opponent_team_colorをNULLにしたスナップショットを明示的に追加
書き込みすることで、ウィジェットの表示を新しい試合のnone/noneにリセットする
(main.py._record_match_result参照。VS画面を確定できた場合は同じデータを2回
書くだけになるため何もしない)。

sessionsテーブルは「配信セッション」(Issue #93)を表す。1セッション=main.pyの
プロセス起動1回に対応する(手動起動のみを想定する現状の運用と一致させるため、
CLAUDE.md「常駐アプリとしての起動方法」参照)。main.py起動直後にcreate_session()
で1行作成し、正常終了時(main()のfinally節)にend_session()でended_atを記録する。
異常終了(プロセスkillなど)の場合はended_atがNULLのまま残るが、次回起動時に
新しいセッション行が作られるだけなので実害はない。matches.session_idはこの
sessionsテーブルを参照する(NULL許容、Issue #93より前に記録された既存matches行は
NULLのまま)。Webサーバーは検知・記録処理と別スレッド/別コネクションで動くため
(モジュールdocstring内、web/server.py参照)、直接session_idを共有できない。
そのためfetch_current_session_id()はsessionsテーブルの最新行(MAX(id))を
「現在実行中(または直近)のセッション」とみなして返す。プロセスは起動ごとに
1回しかセッション行を作らないため、この最新行判定だけで常に一意に定まる。
"""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from nss_tracker.config import (
    get_db_path,
    get_goal_record_mode,
    get_rank_after_correction_enabled,
    get_room_type,
    is_allowed_player,
)
from nss_tracker import manual_match, private_room, rank_estimate
from nss_tracker.database import arena as arena_db
from nss_tracker.database import arena_order as arena_order_db
from nss_tracker.database import arena_rooms as arena_room_db
from nss_tracker.database import goal_sides as goal_side_db
from nss_tracker.database import lineups as lineup_db
from nss_tracker.database import participants as participant_db
from nss_tracker.database import players as player_db
from nss_tracker.database import room_members as room_member_db
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.database import vs_screenshots as vs_screenshot_db
from nss_tracker.detection.vs_rank import SlotRank
from nss_tracker.state.match_state import MatchResult
from nss_tracker.timeutil import JST, now_jst
from nss_tracker.tournaments import registry as tournament_registry

logger = logging.getLogger("nss_tracker.database")

# Issue #305系(手動入力への移行)の会話で決定: matches.rank_before/rank_after/
# rank_before_ocr/rank_after_ocrは小数第2位までに丸めて保存する(小数第3位を
# 四捨五入)。以前はCLAUDE.md記載どおり「DBには生の小数値をそのまま記録し、
# 丸めは表示層の責務とする」方針だったが、ゲージ由来の小数値(例:
# 41.11724137931034)がそのままDB・手動入力の推定値に出てしまい読みにくい
# ため、書き込み時点で丸める方針に変更した(state/match_state.pyのMatchResult
# 自体は引き続き生の精度を保持する。丸めるのはこのモジュールがDBへ書き込む
# 直前のみ)。_SCHEMAのCHECK制約は丸め漏れの保険。
def _round_rank(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, 2)


# Issue #179/#253: 試合と試合の間でランクは変動しない(勝敗が付いた試合でしか
# 変わらない、ユーザー確認済み)ため、ある試合のrank_afterは次の試合のrank_before
# と本来一致するはず。rank_afterには読み取りアニメーション由来の残差が残りうる
# ため、次の試合のrank_before(アニメーションに依存しない静的な値のため精度が
# 高い)を使って直前の試合のrank_afterを常に補正する。セッションや経過時間では
# 区切らない(ユーザーとの相談で決定。セッション再起動を挟んでも試合自体は
# 続いている場合があり、逆に長時間空いてもゲーム内の試合としては連続している
# 場合があるため)。
#
# 以前は差分が一定閾値を超える場合に「間に未記録の試合を挟んだ可能性がある」と
# みなし補正をスキップしていたが、2026-08-07の実機テストでrank_after自体の
# 読み取りが閾値を超えて大きくずれるケース(ライブキャプチャ固有の誤読、0.47程度)
# が見つかり、閾値判定がその誤りをそのまま見逃してしまうことが判明した。
# 「試合間でランクは変動しない」という前提はセッション・経過時間に関わらず常に
# 成り立つため、差分の大小で補正要否を判断する閾値自体が不要と判断し撤廃した
# (ユーザー確認済み)。

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,       -- 配信セッション開始時刻(main.py起動時刻、ISO8601, JST)
    ended_at TEXT,                  -- 配信セッション終了時刻。正常終了時のみ設定、異常終了時はNULLのまま
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER REFERENCES sessions(id), -- 検知時点の配信セッション。Issue #93より前の既存行はNULL
    detected_at TEXT NOT NULL,      -- 結果バナー検知時刻(ISO8601, JST)
    result TEXT NOT NULL,           -- 'win' / 'lose' / 'draw'
    -- rank_before/rank_after/rank_before_ocr/rank_after_ocrはいずれも小数第2位まで
    -- (db.py の_round_rank参照、書き込み前に丸める)。CHECK制約は書き込み漏れの
    -- 保険として置く(ユーザー確認済み、Issue #305系の会話で決定)
    rank_before REAL CHECK (rank_before IS NULL OR ROUND(rank_before, 2) = rank_before),
                                     -- 試合開始時点のランク値。Issue #308以降は、直近の
                                     -- ランクを賭けた試合のrank_after(確定済みのもの)を
                                     -- そのまま引き継ぐ値(チェーン)。まだ引き継ぎ元が
                                     -- 未確定の場合はNULLのまま(rank_before_ocr参照)
    rank_after REAL CHECK (rank_after IS NULL OR ROUND(rank_after, 2) = rank_after),
                                     -- ランク変動確定後の値。Issue #306以降は手動入力専用
                                     -- (自動検知はこの列に書き込まず、手動入力されるまでNULLのまま)
    rank_before_ocr REAL CHECK (rank_before_ocr IS NULL OR ROUND(rank_before_ocr, 2) = rank_before_ocr),
                                     -- 自動検知(OCR/VS画面)が読み取った試合開始時点のランク値。
                                     -- Issue #308。比較用、および直近の確定済み試合が無い場合
                                     -- (セッション最初のランクを賭けた試合等)のrank_beforeの
                                     -- フォールバック値としても使う
    rank_after_ocr REAL CHECK (rank_after_ocr IS NULL OR ROUND(rank_after_ocr, 2) = rank_after_ocr),
                                     -- 自動検知(OCR)が読み取ったランク変動確定後の値。Issue #306。
                                     -- 比較・将来のOCR精度検証用で、rank_afterのように表示・
                                     -- league_changed算出には使わない
    rank_after_estimate REAL CHECK (rank_after_estimate IS NULL OR ROUND(rank_after_estimate, 2) = rank_after_estimate),
                                     -- 確定済みの過去の試合(勝敗・合計ランク差→増減量)から
                                     -- 推定したランク変動後の値。Issue #486。/rank-entryの初期値・
                                     -- 「推定値を使う」に使う。rank_beforeが未確定の間はNULL
                                     -- (refresh_rank_after_estimate参照)
    league_changed TEXT,            -- 'up' / 'down' / NULL
    mine_team_color TEXT,           -- VS画面で実測した自チームの色(hex文字列、例: '#64bde2')。Issue #113
    opponent_team_color TEXT,       -- 同、相手チーム。VS画面を検知できなかった試合ではどちらもNULL
    room_type TEXT NOT NULL DEFAULT 'random', -- 'random'(野良) / 'private'(専用部屋)。Issue #358。
                                     -- ランクが検出された試合(rank_before_ocr/rank_after_ocrの
                                     -- いずれかが非NULL)は常に'random'を強制する(save_match_result参照)
    league_change_label_detected TEXT, -- 'up' / 'down' / NULL。Issue #374。昇格演出/降格ラベルを
                                     -- 視覚的に検知できたか(league_changedとは独立、数値化の
                                     -- 成否に関わらず記録する)。rank_stakedが0の試合
                                     -- (バッジ完全未読)でここが非NULLの場合、rank_beforeチェーンが
                                     -- この試合を素通りする際にWARNINGを出す
                                     -- (_warn_if_skipped_match_had_league_change_label参照)
    rank_staked INTEGER NOT NULL DEFAULT 0, -- 1=ランクを賭けた試合 / 0=賭けていない試合。Issue #446。
                                     -- VS画面のスロット0(自分自身)のランクバッジを読めたかで決める
                                     -- (state/match_state.pyのcurrent_match_has_rankと同じ条件)。
                                     -- rank_beforeチェーンの対象・手動入力の可否はすべてこの列で
                                     -- 判定する(以前はrank_before_ocrの非NULLで代用していたが、
                                     -- 結果バナー確定時のバッジ読み取りに失敗した試合が
                                     -- 永久に入力できなくなるため。save_match_result参照)
    player_shortage INTEGER NOT NULL DEFAULT 0, -- 1=試合中に味方が抜けて人数差があった試合。Issue #462。
                                     -- 自動検知はせず、/rank-entry・/health-checkから人間が立てる
                                     -- (チームの人数は画面から検知しておらず、他に知る手段が無い)。
                                     -- 既定は0なので、触らなければ従来と同じ挙動になる。
                                     -- Δ=0(ランク増減ゼロ)になる2つの理由のうち「味方が抜けて3人」を
                                     -- 「合計ランク差が大きい」と区別するために使う(rank_warnings.pyの
                                     -- ルールJの抑止、およびランク増減分布の集計除外)
    excluded INTEGER NOT NULL DEFAULT 0, -- 1=記録対象外(試合そのものが無かったものとして扱う)。Issue #479。
                                     -- レッグバンドモード等、いつもの記録に含めたくない試合を
                                     -- /rank-entry・/health-checkから人間が立てる。勝率・ランク
                                     -- 推移・rank_beforeチェーン等の集計からはすべて除外するが、
                                     -- 行自体とgoalsは削除せず残す(set_match_excluded参照)
    interrupted INTEGER NOT NULL DEFAULT 0, -- 1=「試合終了」を見ないまま次のVS画面へ戻った試合。Issue #493。
                                     -- 専用部屋で部屋主が「やりなおす」を押した場合(通信切断も同じ
                                     -- 遷移になる)。resultは結果バナーではなく、ゴール後の中央スコア
                                     -- 表示(score_mine/score_opponent)から決めている
    score_mine INTEGER,             -- ゴール後の中央スコア表示から読んだ最後のスコア(自チーム)。Issue #493。
    score_opponent INTEGER,         -- 同、相手チーム。野良・専用部屋とも読む(読めなかった試合はNULL)。
                                     -- ゴールが1件も無いまま中断した試合は0-0
    private_room_id INTEGER REFERENCES private_rooms(id), -- 専用部屋の試合が属する部屋。Issue #506。
                                     -- 野良の試合はNULL。保存時点の「現在の部屋」へ割り当てる
                                     -- (_assign_private_room_for_new_match参照)
    vs_detected_at TEXT,            -- VS画面を確定した時刻(ISO8601, JST)。Issue #529。部屋の開始時刻の
                                     -- 表示に使う。VS画面を見逃した試合・Issue #529より前の試合はNULL
    created_at TEXT NOT NULL,       -- レコード作成時刻(ISO8601, JST)
    updated_at TEXT NOT NULL        -- レコード最終更新時刻(ISO8601, JST)
);

-- Issue #506: 専用部屋(1回の起動の中で続けて遊んだ専用部屋の試合のまとまり)。
-- 主催者が誰かは自動では分からないため、タイトル・主催者名は後から人間が入力する
CREATE TABLE IF NOT EXISTS private_rooms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER REFERENCES sessions(id), -- 部屋を作った時点の配信セッション(起動)
    title TEXT,                     -- タイトル(識別名)。NULLなら日時で表示する
    host_name TEXT,                 -- 主催者名。NULL可
    started_at TEXT,                -- 人間が入力した開始時刻(ISO8601, JST)。NULLの間は
                                     -- 部屋の最初の試合のdetected_atを開始時刻として表示する
    tournament_id INTEGER REFERENCES tournaments(id), -- Issue #518: 大会の部屋ならその大会。NULLなら普通の専用部屋
    tournament_kind TEXT CHECK (tournament_kind IS NULL OR tournament_kind IN ('practice', 'main')),
                                     -- 大会の部屋の区分(練習/本番)。tournament_idと両方NULLか両方非NULL
    stage_name TEXT,                -- 本番の段階名(予選リーグ等、任意)
    setup_at TEXT,                  -- Issue #528: 部屋の設定画面で作った時刻。NULLなら試合の保存時に自動で作った部屋
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL REFERENCES matches(id),
    detected_at TEXT NOT NULL,      -- ゴール検知時刻(ISO8601, JST)
    scorer_name TEXT,               -- GOAL_RECORD_MODE=allowlist_redactでNULLになりうる
    assist_name TEXT,               -- アシスト無し、または上記redactの場合NULL
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vs_slot_ranks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL REFERENCES matches(id),
    side TEXT NOT NULL,             -- 'mine' / 'opponent'
    slot_index INTEGER NOT NULL,    -- 0(カメラに最も近い位置)〜3(最も奥)
    rank_tier INTEGER,              -- 帯内の数値。未識別・B~E・非表示はNULL
    rank_tier_label TEXT,           -- '∞'/'S'/'A'。未識別・B~E・非表示はNULL
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS match_rank_warning_acks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL REFERENCES matches(id),
    rule_code TEXT NOT NULL,        -- rank_warnings.RULE_CODESのいずれか('A'/'C'/'D'/'E'/'H'/'I'/'J')、
                                     -- またはmatch_warnings.RULE_CODES('K'、Issue #441)
    acknowledged_at TEXT NOT NULL,  -- 確認済みにした時刻(ISO8601, JST)
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- Issue #407: 試合単位ではなくルール単位で記録する。ルールI(次の試合のVS画面との
    -- 照合)のように後から判定可能になって新しく警告が付くことがあるため、試合単位で
    -- 一括非表示にすると後から増えた警告まで隠れてしまう
    UNIQUE (match_id, rule_code)
);

CREATE TABLE IF NOT EXISTS vs_rank_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER REFERENCES sessions(id),
    detected_at TEXT NOT NULL,      -- VS画面確定時刻(ISO8601, JST)
    mine_team_color TEXT,           -- vs_mine_ranksが空(VS画面を見逃した/検知できなかった)場合はNULL
    opponent_team_color TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vs_rank_snapshot_slots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL REFERENCES vs_rank_snapshots(id),
    side TEXT NOT NULL,             -- 'mine' / 'opponent'
    slot_index INTEGER NOT NULL,    -- 0(カメラに最も近い位置)〜3(最も奥)
    rank_tier INTEGER,
    rank_tier_label TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _migrate_goals_scorer_name_nullable(conn: sqlite3.Connection) -> None:
    """Issue #88: goals.scorer_nameのNOT NULL制約を外す既存DBファイルの移行。

    _SCHEMAは新規DBでは最初からNOT NULL無しでgoalsテーブルを作るため、
    この関数は「_SCHEMA変更前に作られた既存のnss_tracker.dbファイル」を
    開いたときにだけ実際に移行処理を行う(該当しなければ即returnで無害)。
    SQLiteは列のNOT NULL制約を直接変更するALTER TABLEをサポートしないため、
    新しいスキーマでテーブルを作り直し、データを移してから差し替える。
    """
    columns = conn.execute("PRAGMA table_info(goals)").fetchall()
    scorer_column = next((c for c in columns if c["name"] == "scorer_name"), None)
    if scorer_column is None or scorer_column["notnull"] == 0:
        return

    logger.info("goalsテーブルのscorer_name列のNOT NULL制約を移行しています")
    conn.executescript(
        """
        CREATE TABLE goals_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id INTEGER NOT NULL REFERENCES matches(id),
            detected_at TEXT NOT NULL,
            scorer_name TEXT,
            assist_name TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO goals_new SELECT * FROM goals;
        DROP TABLE goals;
        ALTER TABLE goals_new RENAME TO goals;
        """
    )
    conn.commit()


def _migrate_matches_add_session_id(conn: sqlite3.Connection) -> None:
    """Issue #93: 既存DBファイルのmatchesテーブルにsession_id列を追加する。

    NOT NULL制約が絡まない列追加のため、goalsのケース(_migrate_goals_scorer_name_nullable、
    テーブルの作り直しが必要)と異なりALTER TABLE ADD COLUMNだけで済む。新規DBでは
    _SCHEMA自体に既にsession_id列を含むため、この関数は無害にreturnする。
    """
    columns = conn.execute("PRAGMA table_info(matches)").fetchall()
    if any(c["name"] == "session_id" for c in columns):
        return

    logger.info("matchesテーブルにsession_id列を追加しています")
    conn.execute("ALTER TABLE matches ADD COLUMN session_id INTEGER REFERENCES sessions(id)")
    conn.commit()


def _migrate_vs_slot_ranks_add_rank_tier_label(conn: sqlite3.Connection) -> None:
    """Issue #119: 既存DBファイルのvs_slot_ranksテーブルにrank_tier_label列を追加する。

    rank_tier_label自体はIssue #40(S/A帯識別)でスキーマに追加した列だが、
    _migrate_matches_add_session_idのような移行関数が無かったため、それより前に
    vs_slot_ranksテーブルが作られた既存DBファイルには反映されないまま残っていた
    (CREATE TABLE IF NOT EXISTSは既存テーブルがあると列追加をしてくれないため)。
    VS画面検知(Issue #39/#68/#116)が実機で機能するまでsave_vs_slot_ranks自体が
    一度も実行されていなかったため、この欠落が長らく発覚しなかった。
    NOT NULL制約が絡まない列追加のため、_migrate_matches_add_session_idと同じく
    ALTER TABLE ADD COLUMNだけで済む。新規DBでは_SCHEMA自体に既にrank_tier_label
    列を含むため、この関数は無害にreturnする。
    """
    columns = conn.execute("PRAGMA table_info(vs_slot_ranks)").fetchall()
    if any(c["name"] == "rank_tier_label" for c in columns):
        return

    logger.info("vs_slot_ranksテーブルにrank_tier_label列を追加しています")
    conn.execute("ALTER TABLE vs_slot_ranks ADD COLUMN rank_tier_label TEXT")
    conn.commit()


def _migrate_matches_add_team_color(conn: sqlite3.Connection) -> None:
    """Issue #113: 既存DBファイルのmatchesテーブルにmine_team_color/opponent_team_color列を追加する。

    NOT NULL制約が絡まない列追加のため、_migrate_matches_add_session_idと同じく
    ALTER TABLE ADD COLUMNだけで済む。新規DBでは_SCHEMA自体に既に両列を含むため、
    この関数は無害にreturnする。
    """
    columns = conn.execute("PRAGMA table_info(matches)").fetchall()
    if any(c["name"] == "mine_team_color" for c in columns):
        return

    logger.info("matchesテーブルにmine_team_color/opponent_team_color列を追加しています")
    conn.execute("ALTER TABLE matches ADD COLUMN mine_team_color TEXT")
    conn.execute("ALTER TABLE matches ADD COLUMN opponent_team_color TEXT")
    conn.commit()


def _migrate_matches_add_rank_after_ocr(conn: sqlite3.Connection) -> None:
    """Issue #306: 既存DBファイルのmatchesテーブルにrank_after_ocr列を追加する。

    NOT NULL制約が絡まない列追加のため、_migrate_matches_add_session_idと同じく
    ALTER TABLE ADD COLUMNだけで済む。新規DBでは_SCHEMA自体に既にrank_after_ocr
    列を含むため、この関数は無害にreturnする。
    """
    columns = conn.execute("PRAGMA table_info(matches)").fetchall()
    if any(c["name"] == "rank_after_ocr" for c in columns):
        return

    logger.info("matchesテーブルにrank_after_ocr列を追加しています")
    conn.execute("ALTER TABLE matches ADD COLUMN rank_after_ocr REAL")
    conn.commit()


def _migrate_matches_add_rank_before_ocr(conn: sqlite3.Connection) -> None:
    """Issue #308: 既存DBファイルのmatchesテーブルにrank_before_ocr列を追加する。

    NOT NULL制約が絡まない列追加のため、ALTER TABLE ADD COLUMNだけで済む。
    新規DBでは_SCHEMA自体に既にrank_before_ocr列を含むため、この関数は無害にreturnする。

    Issue #308より前に記録された既存行は、rank_before自体がOCR/VS画面由来の値
    そのものだった(rank_beforeがチェーン導出値になるのはこの列追加以降)ため、
    既存のrank_beforeをそのままrank_before_ocrへコピーして埋める(比較列の
    過去データが空のままにならないようにするため)。
    """
    columns = conn.execute("PRAGMA table_info(matches)").fetchall()
    if any(c["name"] == "rank_before_ocr" for c in columns):
        return

    logger.info("matchesテーブルにrank_before_ocr列を追加しています")
    conn.execute("ALTER TABLE matches ADD COLUMN rank_before_ocr REAL")
    conn.execute("UPDATE matches SET rank_before_ocr = rank_before WHERE rank_before IS NOT NULL")
    conn.commit()


def _migrate_matches_add_room_type(conn: sqlite3.Connection) -> None:
    """Issue #358: 既存DBファイルのmatchesテーブルにroom_type列を追加する。

    DEFAULT付きのNOT NULL列追加のため、SQLiteのALTER TABLE ADD COLUMNだけで済む
    (DEFAULTがある場合、既存行にもその値が自動的に埋まる)。既存行は全て
    'random'(野良)扱いになる。専用部屋の試合を遡って区別することはできない
    (CLAUDE.md・Issue #358参照)。新規DBでは_SCHEMA自体に既にroom_type列を含む
    ため、この関数は無害にreturnする。
    """
    columns = conn.execute("PRAGMA table_info(matches)").fetchall()
    if any(c["name"] == "room_type" for c in columns):
        return

    logger.info("matchesテーブルにroom_type列を追加しています(既存行は全て'random'扱い)")
    conn.execute("ALTER TABLE matches ADD COLUMN room_type TEXT NOT NULL DEFAULT 'random'")
    conn.commit()


def _migrate_matches_add_league_change_label_detected(conn: sqlite3.Connection) -> None:
    """Issue #374: 既存DBファイルのmatchesテーブルにleague_change_label_detected列を追加する。

    NOT NULL制約が絡まない列追加のため、ALTER TABLE ADD COLUMNだけで済む。既存行は
    全てNULLのまま(過去の試合について、昇格演出/降格ラベルを検知していたかどうかを
    遡って復元することはできない)。新規DBでは_SCHEMA自体に既にこの列を含むため、
    この関数は無害にreturnする。
    """
    columns = conn.execute("PRAGMA table_info(matches)").fetchall()
    if any(c["name"] == "league_change_label_detected" for c in columns):
        return

    logger.info("matchesテーブルにleague_change_label_detected列を追加しています")
    conn.execute("ALTER TABLE matches ADD COLUMN league_change_label_detected TEXT")
    conn.commit()


def _migrate_matches_add_rank_staked(conn: sqlite3.Connection) -> None:
    """Issue #446: 既存DBファイルのmatchesテーブルにrank_staked列を追加する。

    「ランクを賭けた試合か」の判定根拠を、結果バナー確定時のバッジ読み取り
    (`rank_before_ocr`の非NULL)からVS画面のスロット0(自分自身)の読み取りへ
    移すための列(モジュールdocstring・save_match_result参照)。

    既存行のバックフィルは次のどちらかを満たせば1にする:

    - `rank_before_ocr`が非NULL … 従来の基準で「ランクを賭けた試合」だった行
    - `vs_slot_ranks`のmine slot0の`rank_tier_label`が非NULL … VS画面で自分の
      ランクバッジを読めていた行(バッジ読み取りに失敗して従来の基準から
      漏れていた行を拾い直すのが、この移行の主目的)

    あわせて、rank_stakedが1なのに`rank_before`がNULLのままの行を、直前の
    「ランクを賭けた試合」の確定済み`rank_after`で埋める一度きりの補修を行う
    (_repair_missing_rank_before参照)。従来の基準から漏れていた行は、前後の
    試合をいくら確定させても`rank_before`が埋まらず`/rank-entry`から永久に
    入力できない状態で残っているため。**既存の値は書き換えない**(NULLの行を
    埋めるだけ)。

    新規DBでは_SCHEMA自体に既にrank_staked列を含むため、この関数は無害にreturnする
    (補修対象の行も存在しない)。
    """
    columns = conn.execute("PRAGMA table_info(matches)").fetchall()
    if any(c["name"] == "rank_staked" for c in columns):
        return

    logger.info("matchesテーブルにrank_staked列を追加しています")
    conn.execute("ALTER TABLE matches ADD COLUMN rank_staked INTEGER NOT NULL DEFAULT 0")
    conn.execute("UPDATE matches SET rank_staked = 1 WHERE rank_before_ocr IS NOT NULL")
    conn.execute(
        "UPDATE matches SET rank_staked = 1 WHERE EXISTS ("
        "  SELECT 1 FROM vs_slot_ranks v"
        "  WHERE v.match_id = matches.id AND v.side = 'mine' AND v.slot_index = 0"
        "    AND v.rank_tier_label IS NOT NULL"
        ")"
    )
    conn.commit()
    _repair_missing_rank_before(conn)


def _migrate_matches_add_player_shortage(conn: sqlite3.Connection) -> None:
    """Issue #462: 既存DBファイルのmatchesテーブルにplayer_shortage列を追加する。

    DEFAULT付きのNOT NULL列追加のため、SQLiteのALTER TABLE ADD COLUMNだけで済む
    (DEFAULTがある場合、既存行にもその値が自動的に埋まる)。

    既存行は全て0(人数差なし)になる。**遡ってのバックフィルは行わない。** チームの
    人数はDB上のどこにも記録されておらず、画面からも検知していないため、過去の
    試合について機械的に復元する手段が無い(配信アーカイブを見るしかない)。
    既定が0なので、フラグを一切触らなければ従来と全く同じ挙動になる。

    新規DBでは_SCHEMA自体に既にplayer_shortage列を含むため、この関数は無害にreturnする。
    """
    columns = conn.execute("PRAGMA table_info(matches)").fetchall()
    if any(c["name"] == "player_shortage" for c in columns):
        return

    logger.info("matchesテーブルにplayer_shortage列を追加しています(既存行は全て0=人数差なし扱い)")
    conn.execute("ALTER TABLE matches ADD COLUMN player_shortage INTEGER NOT NULL DEFAULT 0")
    conn.commit()


def _migrate_matches_add_excluded(conn: sqlite3.Connection) -> None:
    """Issue #479: 既存DBファイルのmatchesテーブルにexcluded列を追加する。

    DEFAULT付きのNOT NULL列追加のため、ALTER TABLE ADD COLUMNだけで済む。既存行は
    全て0(記録対象)になり、触らなければ従来と全く同じ挙動になる。新規DBでは
    _SCHEMA自体に既にexcluded列を含むため、この関数は無害にreturnする。
    """
    columns = conn.execute("PRAGMA table_info(matches)").fetchall()
    if any(c["name"] == "excluded" for c in columns):
        return

    logger.info("matchesテーブルにexcluded列を追加しています(既存行は全て0=記録対象扱い)")
    conn.execute("ALTER TABLE matches ADD COLUMN excluded INTEGER NOT NULL DEFAULT 0")
    conn.commit()


def _migrate_matches_add_rank_after_estimate(conn: sqlite3.Connection) -> None:
    """Issue #486: 既存DBファイルのmatchesテーブルにrank_after_estimate列を追加する。

    追加時、手動入力待ち(rank_afterが未確定)の試合だけ推定値を埋める。確定済みの
    試合は入力に使われることが無いため埋めない。新規DBでは_SCHEMA自体に既に
    rank_after_estimate列を含むため、この関数は無害にreturnする。
    """
    columns = conn.execute("PRAGMA table_info(matches)").fetchall()
    if any(c["name"] == "rank_after_estimate" for c in columns):
        return

    logger.info("matchesテーブルにrank_after_estimate列を追加しています")
    conn.execute(
        "ALTER TABLE matches ADD COLUMN rank_after_estimate REAL "
        "CHECK (rank_after_estimate IS NULL OR ROUND(rank_after_estimate, 2) = rank_after_estimate)"
    )
    conn.commit()
    pending = conn.execute(
        "SELECT id FROM matches WHERE rank_staked = 1 AND excluded = 0 AND rank_after IS NULL"
    ).fetchall()
    for row in pending:
        refresh_rank_after_estimate(conn, row["id"])


def _migrate_matches_add_interrupted_and_score(conn: sqlite3.Connection) -> None:
    """Issue #493: 既存DBファイルのmatchesテーブルにinterrupted・score_mine・score_opponent列を追加する。

    既存行はinterrupted=0・スコアNULLになる(過去の試合のスコアは復元できない)。
    新規DBでは_SCHEMA自体に既にこれらの列を含むため、この関数は無害にreturnする。
    """
    columns = {c["name"] for c in conn.execute("PRAGMA table_info(matches)").fetchall()}
    if "interrupted" in columns:
        return

    logger.info("matchesテーブルにinterrupted・score_mine・score_opponent列を追加しています")
    conn.execute("ALTER TABLE matches ADD COLUMN interrupted INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE matches ADD COLUMN score_mine INTEGER")
    conn.execute("ALTER TABLE matches ADD COLUMN score_opponent INTEGER")
    conn.commit()


def _migrate_matches_add_private_room_id(conn: sqlite3.Connection) -> None:
    """Issue #506: 既存DBファイルのmatchesテーブルにprivate_room_id列を追加し、既存の
    専用部屋の試合を部屋にまとめる。

    専用部屋の試合がある起動(session_id)ごとに1部屋を作る(1回の起動=1部屋、ユーザーとの
    相談で決定)。列を追加したときに一度だけ行う。新規DBでは_SCHEMA自体に既にこの列を含むため、
    この関数は無害にreturnする。
    """
    columns = {c["name"] for c in conn.execute("PRAGMA table_info(matches)").fetchall()}
    if "private_room_id" in columns:
        return

    logger.info("matchesテーブルにprivate_room_id列を追加しています")
    conn.execute("ALTER TABLE matches ADD COLUMN private_room_id INTEGER REFERENCES private_rooms(id)")
    now = now_jst().isoformat()
    session_ids = [
        row["session_id"]
        for row in conn.execute(
            "SELECT session_id, MIN(id) AS first_id FROM matches WHERE room_type = 'private' "
            "GROUP BY session_id ORDER BY first_id"
        )
    ]
    for session_id in session_ids:
        cursor = conn.execute(
            "INSERT INTO private_rooms (session_id, created_at, updated_at) VALUES (?, ?, ?)",
            (session_id, now, now),
        )
        conn.execute(
            "UPDATE matches SET private_room_id = ? WHERE room_type = 'private' AND session_id IS ?",
            (cursor.lastrowid, session_id),
        )
        logger.info(
            "既存の専用部屋の試合をまとめました: private_rooms.id=%d (session_id=%s)", cursor.lastrowid, session_id
        )
    conn.commit()


def _migrate_matches_add_vs_detected_at(conn: sqlite3.Connection) -> None:
    """Issue #529: 既存DBファイルのmatchesテーブルにvs_detected_at列を追加する(既存行はNULL)。"""
    columns = {c["name"] for c in conn.execute("PRAGMA table_info(matches)").fetchall()}
    if "vs_detected_at" in columns:
        return
    logger.info("matchesテーブルにvs_detected_at列を追加しています")
    conn.execute("ALTER TABLE matches ADD COLUMN vs_detected_at TEXT")
    conn.commit()


def _migrate_private_rooms_add_tournament(conn: sqlite3.Connection) -> None:
    """Issue #518: private_roomsに大会との紐付け(tournament_id・tournament_kind・stage_name)を足す。

    既存の部屋はすべて普通の専用部屋(NULL)のまま。
    """
    columns = {c["name"] for c in conn.execute("PRAGMA table_info(private_rooms)").fetchall()}
    if "tournament_id" in columns:
        return
    logger.info("private_roomsテーブルに大会との紐付けの列を追加しています")
    conn.execute("ALTER TABLE private_rooms ADD COLUMN tournament_id INTEGER REFERENCES tournaments(id)")
    conn.execute(
        "ALTER TABLE private_rooms ADD COLUMN tournament_kind TEXT "
        "CHECK (tournament_kind IS NULL OR tournament_kind IN ('practice', 'main'))"
    )
    conn.execute("ALTER TABLE private_rooms ADD COLUMN stage_name TEXT")
    conn.commit()


def _migrate_private_rooms_add_mine_color(conn: sqlite3.Connection) -> None:
    """Issue #545: private_roomsに自チームの色を手で選んだ値(mine_color、'blue'/'red')を足す。

    NULLは自動(試合のVS画面のチームカラーから決める)。既存の部屋はNULL。
    """
    columns = {c["name"] for c in conn.execute("PRAGMA table_info(private_rooms)").fetchall()}
    if "mine_color" in columns:
        return
    logger.info("private_roomsテーブルに自チームの色の列を追加しています")
    conn.execute("ALTER TABLE private_rooms ADD COLUMN mine_color TEXT CHECK (mine_color IN ('blue', 'red'))")
    conn.commit()


def _migrate_private_rooms_add_setup_at(conn: sqlite3.Connection) -> None:
    """Issue #528: private_roomsに部屋の設定画面で作った時刻(setup_at)を足す。既存の部屋はNULL。"""
    columns = {c["name"] for c in conn.execute("PRAGMA table_info(private_rooms)").fetchall()}
    if "setup_at" in columns:
        return
    logger.info("private_roomsテーブルに部屋の設定画面で作った時刻の列を追加しています")
    conn.execute("ALTER TABLE private_rooms ADD COLUMN setup_at TEXT")
    conn.commit()


def _team_rank_diffs(conn: sqlite3.Connection) -> dict[int, Optional[int]]:
    """vs_slot_ranksから試合ごとの合計ランク差(rank_estimate.team_rank_diff)を求める。"""
    slots: dict[int, dict[str, list]] = {}
    for row in conn.execute("SELECT match_id, side, rank_tier, rank_tier_label FROM vs_slot_ranks"):
        sides = slots.setdefault(row["match_id"], {"mine": [], "opponent": []})
        sides.setdefault(row["side"], []).append((row["rank_tier_label"], row["rank_tier"]))
    return {
        match_id: rank_estimate.team_rank_diff(sides["mine"], sides["opponent"]) for match_id, sides in slots.items()
    }


def refresh_rank_after_estimate(conn: sqlite3.Connection, match_id: int) -> None:
    """試合のrank_after_estimate(推定値、Issue #486)を計算し直して保存する。

    推定の入力(rank_before・勝敗・VS画面のランク・人数差フラグ)が変わるたびに
    呼ぶ。学習データは確定済み・記録対象・人数差なしの勝ち/負けの試合で、対象の
    試合自身は含めない(計算の中身はrank_estimate.py参照)。ランクを賭けていない
    試合・記録対象外の試合は推定しない(NULLのまま)。
    """
    row = conn.execute(
        "SELECT id, result, rank_before, rank_staked, excluded, player_shortage, "
        "league_change_label_detected, rank_after_estimate FROM matches WHERE id = ?",
        (match_id,),
    ).fetchone()
    if row is None:
        return
    estimate = None
    if row["rank_staked"] and not row["excluded"] and row["rank_before"] is not None:
        diffs = _team_rank_diffs(conn)
        samples = [
            rank_estimate.Sample(
                result=r["result"],
                team_rank_diff=diffs.get(r["id"]),
                delta=r["rank_after"] - r["rank_before"],
            )
            for r in conn.execute(
                "SELECT id, result, rank_before, rank_after FROM matches "
                "WHERE excluded = 0 AND player_shortage = 0 AND result IN ('win', 'lose') "
                "AND rank_before IS NOT NULL AND rank_after IS NOT NULL AND id != ?",
                (match_id,),
            )
        ]
        estimate = rank_estimate.estimate_rank_after(
            rank_before=row["rank_before"],
            result=row["result"],
            team_rank_diff=diffs.get(match_id),
            league_change_label=row["league_change_label_detected"],
            player_shortage=bool(row["player_shortage"]),
            samples=samples,
        )
    if estimate == row["rank_after_estimate"]:
        return
    conn.execute(
        "UPDATE matches SET rank_after_estimate = ?, updated_at = ? WHERE id = ?",
        (estimate, now_jst().isoformat(), match_id),
    )
    conn.commit()


def _repair_missing_rank_before(conn: sqlite3.Connection) -> None:
    """rank_stakedが1なのにrank_beforeがNULLのままの行を、直前の「ランクを賭けた
    試合」の確定済みrank_afterで埋める(Issue #446、_migrate_matches_add_rank_stakedから
    一度だけ呼ばれる)。

    引き継ぎ元(直前のランクを賭けた試合)が無い、またはその試合のrank_afterが
    まだ未確定の場合はNULLのままにする(値を捏造しない)。古い順に処理するため、
    複数件が連続して欠けていても前から順に埋まっていく。
    """
    rows = conn.execute(
        "SELECT id FROM matches WHERE rank_staked = 1 AND rank_before IS NULL ORDER BY id ASC"
    ).fetchall()
    for row in rows:
        previous = conn.execute(
            "SELECT id, rank_after FROM matches "
            "WHERE id < ? AND rank_staked = 1 ORDER BY id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        if previous is None or previous["rank_after"] is None:
            continue
        now = now_jst().isoformat()
        conn.execute(
            "UPDATE matches SET rank_before = ?, updated_at = ? WHERE id = ?",
            (previous["rank_after"], now, row["id"]),
        )
        conn.commit()
        logger.info(
            "matches.id=%d のrank_beforeを、直前のランクを賭けた試合(id=%d)の"
            "rank_after(%s)で補修しました(Issue #446の移行)",
            row["id"],
            previous["id"],
            previous["rank_after"],
        )


def connect(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """DBに接続し、テーブルが無ければ作成して返す。

    db_pathを省略した場合はconfig.get_db_path()を呼び出し時に評価する
    (モジュールインポート時にDB_PATHを要求してしまうと、DB接続を伴わない
    テスト・スクリプトの実行までDB_PATH未設定でConfigErrorになってしまうため)。
    """
    if db_path is None:
        db_path = get_db_path()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    conn.commit()
    _migrate_goals_scorer_name_nullable(conn)
    _migrate_matches_add_session_id(conn)
    _migrate_vs_slot_ranks_add_rank_tier_label(conn)
    _migrate_matches_add_team_color(conn)
    _migrate_matches_add_rank_after_ocr(conn)
    _migrate_matches_add_rank_before_ocr(conn)
    _migrate_matches_add_room_type(conn)
    _migrate_matches_add_league_change_label_detected(conn)
    _migrate_matches_add_rank_staked(conn)
    _migrate_matches_add_player_shortage(conn)
    _migrate_matches_add_excluded(conn)
    _migrate_matches_add_rank_after_estimate(conn)
    _migrate_matches_add_interrupted_and_score(conn)
    _migrate_matches_add_private_room_id(conn)
    _migrate_matches_add_vs_detected_at(conn)
    # Issue #517: プレイヤーDB(専用部屋・大会の名簿)は別モジュールが自分のテーブルを持つ
    player_db.ensure_schema(conn)
    # Issue #518: 大会(エントリー等)も別モジュールが自分のテーブルを持つ
    tournament_db.ensure_schema(conn)
    _migrate_private_rooms_add_tournament(conn)
    _migrate_private_rooms_add_setup_at(conn)
    _migrate_private_rooms_add_mine_color(conn)
    # Issue #528: 専用部屋のメンバー
    room_member_db.ensure_schema(conn)
    # Issue #529: 試合ごとの出場者・大会の部屋の対戦の組み合わせ
    participant_db.ensure_schema(conn)
    # Issue #536: 大会の部屋の出場メンバーと交代
    lineup_db.ensure_schema(conn)
    # Issue #522: ゴールがどちらの得点か
    goal_side_db.ensure_schema(conn)
    # Issue #522: 大会固有のコードが持つテーブル
    for module in tournament_registry.MODULES:
        module.ensure_schema(conn)
    # Issue #525: VS画面のスクリーンショット
    vs_screenshot_db.ensure_schema(conn)
    # Issue #553: アリーナ(シーズン・セッション)
    arena_db.ensure_schema(conn)
    arena_order_db.ensure_schema(conn)
    # Issue #569: アリーナの部屋と途中のセッション
    arena_room_db.ensure_schema(conn)
    logger.info("DBに接続しました: %s", Path(db_path).resolve())
    return conn


def create_session(conn: sqlite3.Connection) -> int:
    """新しい配信セッションをsessionsテーブルに1行作成し、挿入したレコードのidを返す。

    main.py起動ごとに1回だけ呼ばれる想定(モジュールdocstring参照)。
    """
    now = now_jst().isoformat()
    cursor = conn.execute(
        "INSERT INTO sessions (started_at, created_at, updated_at) VALUES (?, ?, ?)",
        (now, now, now),
    )
    conn.commit()
    return cursor.lastrowid


def end_session(conn: sqlite3.Connection, session_id: int) -> None:
    """指定した配信セッションにended_atを記録する(main.py正常終了時に1回呼ばれる想定)。"""
    now = now_jst().isoformat()
    conn.execute(
        "UPDATE sessions SET ended_at = ?, updated_at = ? WHERE id = ?",
        (now, now, session_id),
    )
    conn.commit()


def fetch_current_session_id(conn: sqlite3.Connection) -> Optional[int]:
    """現在実行中(または直近)とみなす配信セッションのidを返す。

    sessionsテーブルの最新行(MAX(id))を返す(モジュールdocstring参照)。
    セッションが1件も無ければNoneを返す。
    """
    row = conn.execute("SELECT id FROM sessions ORDER BY id DESC LIMIT 1").fetchone()
    return row["id"] if row is not None else None


def _maybe_correct_previous_match_rank_after(conn: sqlite3.Connection, current_rank_before: Optional[float]) -> None:
    """直前の試合のrank_afterを、今回の試合のrank_beforeを使って必要なら補正する(Issue #179/#253)。

    モジュールdocstring参照。試合間でランクは変動しない前提のため、差分の大小に
    関わらず常に補正する(値が完全に一致している場合のみ、更新の必要が無いため
    スキップする)。Issue #285: 直前の試合でランクバッジを最後まで一度も読み取れず
    rank_afterがNoneのまま記録されたケースも、このNoneの状態こそ「補正が特に
    必要な状態」であるにも関わらず、以前はrank_afterがNoneの場合は無条件にスキップ
    しており、そのままDBに欠損が残り続けるバグがあった。rank_afterの現在値が
    Noneかどうかに関わらず常に補正するよう修正した。league_changedの再計算は
    行わない(通常のrank_after読み取り誤差の範囲では帯を跨ぐことは無い想定)。

    Issue #295: 実機データで、この仕組み自体が(次の試合のrank_beforeの読み取り
    誤差を通じて)直前の試合の正しかった値を逆に壊してしまうケースが見つかった。
    仕組み自体は残しつつ、.envのRANK_AFTER_CORRECTION_ENABLEDで一時的に
    無効化できるようにする(無効時は直前の試合のrank_afterを一切書き換えない)。

    Issue #306: rank_afterはこの関数以降、save_match_result()では書き込まれなく
    なり、手動入力(save_manual_rank_after())によってのみ設定されるようになった。
    そのため非NULLのrank_afterは「人間が確定させた値」を意味する。
    RANK_AFTER_CORRECTION_ENABLEDを将来trueに戻した場合でも、手動確定済みの値を
    OCR由来の推測(次の試合のrank_before)で上書きしてはならないため、
    rank_afterが既に非NULLの場合は補正自体を行わない(ユーザー確認済み)。
    """
    if not get_rank_after_correction_enabled():
        logger.debug("RANK_AFTER_CORRECTION_ENABLEDが無効化されているため、前試合のrank_after補正をスキップしました")
        return
    if current_rank_before is None:
        return
    row = conn.execute(
        "SELECT id, rank_after FROM matches WHERE excluded = 0 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return
    previous_rank_after = row["rank_after"]
    if previous_rank_after is not None:
        # Issue #306: 非NULLは手動確定済みを意味するため上書きしない(docstring参照)
        return
    current_rank_before = _round_rank(current_rank_before)
    now = now_jst().isoformat()
    conn.execute(
        "UPDATE matches SET rank_after = ?, updated_at = ? WHERE id = ?",
        (current_rank_before, now, row["id"]),
    )
    conn.commit()
    logger.info(
        "matches.id=%d のrank_afterを未読み取り(None)から%sに補完しました(次の試合のrank_before基準)",
        row["id"],
        current_rank_before,
    )


def _warn_if_skipped_match_had_league_change_label(
    conn: sqlite3.Connection, after_id: int, before_id: Optional[int] = None
) -> None:
    """Issue #374: rank_beforeチェーンがafter_idから(before_id指定時はその手前まで)
    素通りした試合の中に、ランクを賭けていない扱い(rank_stakedが0)だが昇格/降格ラベルは
    検知できていた(league_change_label_detectedが非NULL)試合が無いか確認し、あれば
    WARNINGログを出す。

    チェーンはrank_stakedが1の行だけを見て辿るため(_resolve_rank_before/
    _backfill_next_rank_before参照)、その間にある該当試合は素通りされ、これ以降の
    rank_beforeが実態と1帯ズレたまま気づかれずに記録されてしまう(実際に発生した
    ケースの詳細はGitHub Issue #374参照。7試合目でバッジが完全に読み取れないまま
    降格ラベルだけ検知され、8試合目のrank_beforeが1帯ズレて記録された)。

    Issue #446でrank_stakedの判定をVS画面側へ移したため、「バッジは読めなかったが
    VS画面では自分のランクを読めていた」試合は素通りされなくなり、この警告が出る
    ケース自体が減る(VS画面も読めなかった試合だけが残る)。

    数値の自動推定は行わない(スコープ外、Issue #374本文の「最小案」を参照)。
    あくまで人間が気づいて/rank-entry等で手動修正できるようにする通知に留める。
    """
    query = (
        "SELECT id, league_change_label_detected FROM matches "
        "WHERE id > ? AND rank_staked = 0 AND excluded = 0 AND league_change_label_detected IS NOT NULL"
    )
    params: tuple = (after_id,)
    if before_id is not None:
        query += " AND id < ?"
        params = (after_id, before_id)
    query += " ORDER BY id ASC"
    for row in conn.execute(query, params).fetchall():
        logger.warning(
            "matches.id=%d は昇格/降格ラベル(%s)を検知しましたが、バッジが完全に読み取れず"
            "数値化できませんでした。これ以降のrank_beforeチェーンは、この試合での帯の変化を"
            "反映できていない可能性があります(実態と1帯ズレているかもしれません、要目視確認)",
            row["id"],
            row["league_change_label_detected"],
        )


def _resolve_rank_before(
    conn: sqlite3.Connection, rank_before_ocr: Optional[float], rank_staked: bool
) -> Optional[float]:
    """新しい試合のrank_before(チェーン導出値)を決定する(Issue #308)。

    ランクを賭けない試合(rank_stakedがFalse)はチェーンの対象外で、常にNoneを返す。
    ランクを賭けた試合は、直近の「ランクを賭けた試合」(rank_stakedが1の行、
    確定済みかどうかは問わない)を1件だけ見る:

    - 直近の試合が無い(DB上で最初のランクを賭けた試合、またはそれまでの試合が
      すべてランクを賭けない試合だった場合): 引き継ぎ元が無いため、フォールバックと
      してこの試合自身のrank_before_ocr(OCR実測値)をそのまま使う。バッジを
      読み取れずrank_before_ocrもNoneの場合はNoneのまま(値を捏造しない。
      DB上で最初のランクを賭けた試合でのみ起こりうる既知の制限)
    - 直近の試合のrank_afterが確定済み(非NULL): その値をそのまま引き継ぐ
    - 直近の試合のrank_afterが未確定(NULL、手動入力待ち): チェーンが詰まっている
      ため、この試合のrank_beforeもNoneのまま(手動入力待ち)にする。直近の試合が
      確定した時点でsave_manual_rank_after()がこの試合のrank_beforeを遡って
      埋める(_backfill_next_rank_before参照)

    戻り値は_round_rank()で丸め済み(フォールバックのrank_before_ocrは呼び出し元の
    生の値のため、ここで丸める。チェーン由来のrank_afterは既に丸め済みのはずだが
    念のため通す)。

    Issue #446: 「ランクを賭けた試合か」の判定をrank_before_ocrの非NULLから
    rank_staked列(VS画面のスロット0を読めたか)へ移した。結果バナー確定時の
    バッジ読み取りに失敗しただけの試合がチェーンから丸ごと除外され、前後の試合を
    いくら確定させてもrank_beforeが埋まらない(=/rank-entryから永久に入力できない)
    状態になっていたため(モジュールdocstring・save_match_result参照)。

    Issue #374: 上記「直近の試合」を探す際、間に素通りした試合(rank_stakedが0)が
    実は昇格/降格ラベルを検知していた場合、WARNINGログを出す
    (_warn_if_skipped_match_had_league_change_label参照。今回返す値自体は補正しない)。
    """
    if not rank_staked:
        return None
    row = conn.execute(
        "SELECT id, rank_after FROM matches WHERE rank_staked = 1 AND excluded = 0 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return _round_rank(rank_before_ocr) if rank_before_ocr is not None else None
    _warn_if_skipped_match_had_league_change_label(conn, row["id"])
    return _round_rank(row["rank_after"])


def _backfill_next_rank_before(conn: sqlite3.Connection, confirmed_match_id: int, rank_after: float) -> None:
    """confirmed_match_idのrank_afterが確定したことで、rank_beforeのチェーンが
    詰まっていた後続の試合を解決できないか確認し、解決できれば埋める(Issue #308)。

    「直近のランクを賭けた試合」(rank_stakedが1)を時系列順に1件ずつ
    辿り、rank_beforeがまだNoneの間は今回確定した値を使って埋め、そのままさらに
    次の試合へ連鎖的に辿る(通常の運用では古い順に1件ずつ確定させるため高々1件
    しか埋まらないはずだが、まとめて何件も未確定のまま溜まっていた場合等の
    保険として複数件に対応できるようにしている)。

    Issue #374: 各ステップで素通りした試合(rank_stakedが0)が昇格/降格
    ラベルを検知していた場合、WARNINGログを出す
    (_warn_if_skipped_match_had_league_change_label参照)。
    """
    current_rank_after = rank_after
    after_id = confirmed_match_id
    while True:
        row = conn.execute(
            "SELECT id, rank_before, rank_after FROM matches "
            "WHERE id > ? AND rank_staked = 1 AND excluded = 0 ORDER BY id ASC LIMIT 1",
            (after_id,),
        ).fetchone()
        if row is None or row["rank_before"] is not None:
            return
        _warn_if_skipped_match_had_league_change_label(conn, after_id, row["id"])
        now = now_jst().isoformat()
        conn.execute(
            "UPDATE matches SET rank_before = ?, updated_at = ? WHERE id = ?",
            (current_rank_after, now, row["id"]),
        )
        conn.commit()
        logger.info(
            "matches.id=%d のrank_beforeを直前の試合(id=%d)の確定済みrank_after(%s)で埋めました",
            row["id"],
            after_id,
            current_rank_after,
        )
        refresh_rank_after_estimate(conn, row["id"])
        if row["rank_after"] is None:
            return
        after_id = row["id"]
        current_rank_after = row["rank_after"]


def _force_overwrite_next_rank_before(conn: sqlite3.Connection, corrected_match_id: int, rank_after: float) -> None:
    """確定済みのrank_afterを後から修正した際(Issue #338)、直後の試合(1件のみ)の
    rank_beforeを新しい値で連動更新する。

    rank_beforeはユーザーが直接レビューする項目ではなく、常に前の試合のrank_after
    から導出される値のため、直後の試合が既に確定済み(rank_afterも非NULL)であっても
    無条件で上書きする(ユーザー確認済み)。ただしその場合、直後の試合自身の
    rank_after・league_changedは(ユーザーが独立して確認した値のため)変更しない。
    結果としてleague_changedが新しいrank_beforeと整合しなくなる可能性があるため、
    気づけるようWARNINGログを出す(自動での再計算はしない)。

    通常の初回確定時に使う_backfill_next_rank_before()(rank_beforeが未解決の間、
    複数件を連鎖的に埋める)とは異なり、こちらは直後の1件のみを対象にした
    片道の上書きで、そこから先へは連鎖しない。直後の試合よりさらに後の試合の
    rank_beforeは、直後の試合自身が確定した実際のrank_afterに基づいているため、
    今回の修正の影響を受けない。
    """
    row = conn.execute(
        "SELECT id, rank_before, rank_after FROM matches "
        "WHERE id > ? AND rank_staked = 1 AND excluded = 0 ORDER BY id ASC LIMIT 1",
        (corrected_match_id,),
    ).fetchone()
    if row is None:
        return
    now = now_jst().isoformat()
    conn.execute(
        "UPDATE matches SET rank_before = ?, updated_at = ? WHERE id = ?",
        (rank_after, now, row["id"]),
    )
    conn.commit()
    logger.info(
        "matches.id=%d のrank_beforeを、修正された試合(id=%d)のrank_after(%s)で連動更新しました",
        row["id"],
        corrected_match_id,
        rank_after,
    )
    refresh_rank_after_estimate(conn, row["id"])
    if row["rank_after"] is not None:
        logger.warning(
            "matches.id=%d は既にrank_afterが確定済み(%s)のままrank_beforeのみ連動更新したため、"
            "league_changedの判定基準が古いrank_beforeのままになっている可能性があります(要手動確認)",
            row["id"],
            row["rank_after"],
        )


def save_match_result(conn: sqlite3.Connection, match: MatchResult, session_id: Optional[int] = None) -> int:
    """MatchResultを1件matchesテーブルに保存し、挿入したレコードのidを返す。

    session_idを省略した場合はNULLのまま保存する(セッション機構導入前と同じ挙動を
    前提にするテスト・スクリプト向け。main.py本体は必ず実際のsession_idを渡す)。

    保存前に、直前の試合のrank_afterを今回のrank_beforeで補正できないか確認する
    (Issue #179、_maybe_correct_previous_match_rank_after参照)。

    Issue #306: 自動検知(OCR)が読み取ったmatch.rank_afterは、正の値であるrank_after
    列ではなく比較用のrank_after_ocr列へ保存する。rank_after(・そこから算出される
    league_changed)は手動入力(save_manual_rank_after())が確定させるまでNULLの
    ままにする(ランクを賭けない試合はmatch.rank_after自体がNoneのため、
    rank_after_ocrもNoneのまま保存されるだけで扱いは変わらない)。

    Issue #308: 同様にmatch.rank_before(自動検知値)もrank_before_ocr列へ保存し、
    正の値であるrank_beforeは直近のランクを賭けた試合のrank_afterから導出する
    (_resolve_rank_before参照)。

    Issue #358: room_typeはconfig.get_room_type()(/adminから切り替える現在設定、
    .envには永続化しない)を基本とするが、match.rank_before/match.rank_afterの
    いずれかが非None(=ランクが検出された試合)の場合は、ランクを賭けた対戦は
    仕組み上野良でしか成立しないため、現在設定によらず必ず'random'を強制する
    (切り替え忘れによる誤混入を防ぐ安全装置、ユーザー確認済み)。

    Issue #374: match.league_change_label_detected(昇格演出/降格ラベルの検知結果、
    数値化の成否に関わらず独立に持ち回る)もそのままleague_change_label_detected列へ
    保存する。ランクを賭けていない扱い(rank_stakedが0)の試合でここが非NULLだと、
    後続の試合のrank_beforeチェーンがこの試合を素通りする際にWARNINGが出る
    (_warn_if_skipped_match_had_league_change_label参照)。

    Issue #446: 「ランクを賭けた試合か」(rank_staked列)は、**VS画面のスロット0
    (自分自身)のランクバッジを読めたか**を主な根拠にする。state/match_state.pyの
    `MatchStateMachine.current_match_has_rank`(結果バナー確定時にランク変動の
    追跡へ進むかどうかの判定、Issue #235/#430)と同じ条件で、DB層だけが別の基準
    (`rank_before_ocr`の非NULL)を使っていた食い違いの解消でもある。実測では全125試合中、
    VS画面が失敗してバッジだけ成功した試合は1件も無く(逆は3件)、判定基準として
    VS画面側が厳密に優れている。

    ただし従来の基準(`rank_before_ocr`が非NULL)も**OR条件として残す**。VS画面を
    見逃したがバッジは読めた、という組み合わせは実測では1件も無いものの、
    そちらが起きた場合に今度は逆向きにチェーンから漏れてしまうため
    (この判定は「広い方に倒す」のが安全: 誤ってstakedにした試合は手動入力の
    選択肢に1件余分に出るだけだが、誤って非stakedにした試合は永久に入力できなく
    なる)。移行時のバックフィル条件(_migrate_matches_add_rank_staked)もこれと
    同じOR条件にしてある。

    Issue #493: match.interrupted(「試合終了」を見ないまま次のVS画面へ戻った試合)と
    match.score(ゴール後の中央スコア表示から読んだ最後のスコア)もそのまま保存する。

    Issue #506: 専用部屋の試合は、保存時点の「現在の部屋」へ割り当てる
    (_assign_private_room_for_new_match参照)。

    Issue #529: VS画面を確定した時刻(match.vs_detected_at)も保存する。VS画面で読んだ名前
    (出場者)はこの後でmain.pyがsave_match_participants()で保存する。
    """
    _maybe_correct_previous_match_rank_after(conn, match.rank_before)
    rank_staked = bool(match.vs_mine_ranks and match.vs_mine_ranks[0].tier is not None) or (
        match.rank_before is not None
    )
    rank_before = _resolve_rank_before(conn, match.rank_before, rank_staked)
    is_ranked_match = match.rank_before is not None or match.rank_after is not None
    room_type = "random" if is_ranked_match else get_room_type()
    private_room_id = _assign_private_room_for_new_match(conn, session_id) if room_type == "private" else None
    now = now_jst().isoformat()
    cursor = conn.execute(
        "INSERT INTO matches "
        "(session_id, detected_at, result, rank_before, rank_before_ocr, rank_after_ocr, "
        "mine_team_color, opponent_team_color, room_type, league_change_label_detected, "
        "rank_staked, interrupted, score_mine, score_opponent, private_room_id, vs_detected_at, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            session_id,
            match.detected_at.isoformat(),
            match.result,
            rank_before,
            _round_rank(match.rank_before),
            _round_rank(match.rank_after),
            match.mine_team_color,
            match.opponent_team_color,
            room_type,
            match.league_change_label_detected,
            1 if rank_staked else 0,
            1 if match.interrupted else 0,
            match.score[0] if match.score is not None else None,
            match.score[1] if match.score is not None else None,
            private_room_id,
            match.vs_detected_at.isoformat() if match.vs_detected_at is not None else None,
            now,
            now,
        ),
    )
    conn.commit()
    # Issue #486: VS画面のランクはこの後のsave_vs_slot_ranksで保存されるため、
    # そちらでも計算し直す(VS画面を見逃した試合はここで計算したものが残る)
    refresh_rank_after_estimate(conn, cursor.lastrowid)
    return cursor.lastrowid


# Issue #506: /health-checkで野良の試合を専用部屋へ直したとき、隣の専用部屋の試合と
# これ以上離れていたら同じ部屋に入れず新しい部屋を作る。実測では同じ部屋の試合の間隔は
# 4〜20分(20分は記録できなかった試合(Issue #423)を挟んだケース)だった
PRIVATE_ROOM_JOIN_MAX_GAP_MINUTES = 60


def _create_private_room(
    conn: sqlite3.Connection,
    session_id: Optional[int],
    *,
    tournament_id: Optional[int] = None,
    tournament_kind: Optional[str] = None,
    stage_name: Optional[str] = None,
) -> int:
    now = now_jst().isoformat()
    cursor = conn.execute(
        "INSERT INTO private_rooms (session_id, tournament_id, tournament_kind, stage_name, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (session_id, tournament_id, tournament_kind, stage_name, now, now),
    )
    return cursor.lastrowid


def create_private_room_from_setup(
    conn: sqlite3.Connection,
    session_id: Optional[int],
    *,
    title: Optional[str],
    host_name: Optional[str],
    members: list["room_member_db.MemberInput"],
    tournament: Optional["private_room.TournamentSelection"] = None,
    arena: bool = False,
) -> int:
    """部屋の設定画面(/private-rooms/new、Issue #528)から部屋を作り、idを返す。

    メンバーの入力に誤りがあればPlayerInputErrorで、その場合は部屋を作らない。
    以後の専用部屋の試合はこの部屋に入る(普通の専用部屋はprivate_room.set_active_room、
    大会の新しい部屋はprivate_room.bind_tournament_roomで選択に書き戻す)。
    Issue #569: arenaならアリーナの部屋にする(メンバーは8人必須、違えばArenaInputError)。
    """
    if arena:
        arena_room_db.check_member_count(len(members))
    # メンバーを先に検証する(誤りがあれば部屋を作らない)
    room_member_db.validate_room_members(conn, members)
    if tournament is not None:
        room_id = _create_private_room(
            conn, session_id, tournament_id=tournament.tournament_id, tournament_kind=tournament.kind
        )
    else:
        room_id = _create_private_room(conn, session_id)
    now = now_jst().isoformat()
    conn.execute(
        "UPDATE private_rooms SET title = ?, host_name = ?, setup_at = ?, updated_at = ? WHERE id = ?",
        (title, host_name, now, now, room_id),
    )
    if arena:
        arena_room_db.create(conn, room_id)
    conn.commit()
    room_member_db.replace_room_members(conn, room_id, members)
    if tournament is not None:
        private_room.bind_tournament_room(room_id)
    elif arena:
        private_room.bind_arena_room(room_id)
    else:
        private_room.set_active_room(room_id)
    logger.info(
        "部屋の設定画面から専用部屋を作りました: private_rooms.id=%d title=%s host_name=%s メンバー%d人%s",
        room_id,
        title,
        host_name,
        len(members),
        f"(大会 tournaments.id={tournament.tournament_id} {tournament.kind})" if tournament is not None else "(アリーナ)" if arena else "",
    )
    return room_id


def _assign_private_room_for_new_match(conn: sqlite3.Connection, session_id: Optional[int]) -> int:
    """これから保存する専用部屋の試合の部屋を決める(Issue #506)。

    同じ起動の中で最後に専用部屋の試合が入った部屋を使う。その起動にまだ部屋が無い
    場合と、新しい部屋の要求(/adminのボタン・ランクを賭けた試合の検知、
    private_room.py参照)が立っている場合は、新しい部屋を作る。

    Issue #519: /adminで大会の部屋を選んでいれば、それに従う(_assign_tournament_room)。
    Issue #569: アリーナの部屋も同じ(_assign_arena_room)。
    普通の専用部屋は、大会・アリーナの部屋を飛ばして最後に普通の専用部屋の試合が入った部屋を使う。
    """
    selection = private_room.get_tournament_selection()
    if selection is not None:
        return _assign_tournament_room(conn, session_id, selection)
    arena_selection = private_room.get_arena_selection()
    if arena_selection is not None:
        return _assign_arena_room(conn, session_id, arena_selection)
    start_new = private_room.consume_new_room_request()
    active_room_id = private_room.get_active_room()
    if not start_new and active_room_id is not None:
        # Issue #528: 部屋の設定画面で作った部屋(大会・アリーナの部屋でないものだけ)
        row = conn.execute(
            "SELECT r.id FROM private_rooms r WHERE r.id = ? AND r.tournament_id IS NULL "
            f"AND {arena_room_db.NOT_ARENA_SQL}",
            (active_room_id,),
        ).fetchone()
        if row is not None:
            return row["id"]
    if not start_new:
        row = conn.execute(
            "SELECT m.private_room_id FROM matches m JOIN private_rooms r ON r.id = m.private_room_id "
            f"WHERE m.session_id IS ? AND r.tournament_id IS NULL AND {arena_room_db.NOT_ARENA_SQL} "
            "ORDER BY m.id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if row is not None:
            return row["private_room_id"]
    room_id = _create_private_room(conn, session_id)
    logger.info(
        "新しい専用部屋として記録を始めます: private_rooms.id=%d%s",
        room_id,
        "(新しい部屋の要求による)" if start_new else "",
    )
    return room_id


def _assign_tournament_room(
    conn: sqlite3.Connection, session_id: Optional[int], selection: "private_room.TournamentSelection"
) -> int:
    """/adminで選んだ大会の部屋を返す。新しい部屋を選んでいれば作り、選択に書き戻す(Issue #519)。

    時間の空き・アプリの再起動では部屋を分けない(起動をまたいでも同じ部屋に入れる)。
    選んだ部屋が見つからない・別の大会や区分の部屋になっていた場合は、新しい部屋を作る。
    """
    if selection.room_id is not None:
        row = conn.execute(
            "SELECT id FROM private_rooms WHERE id = ? AND tournament_id = ? AND tournament_kind = ?",
            (selection.room_id, selection.tournament_id, selection.kind),
        ).fetchone()
        if row is not None:
            return row["id"]
        logger.warning(
            "選んでいた大会の部屋(private_rooms.id=%d)が見つからないため、新しい部屋として記録します",
            selection.room_id,
        )
    room_id = _create_private_room(
        conn, session_id, tournament_id=selection.tournament_id, tournament_kind=selection.kind
    )
    private_room.bind_tournament_room(room_id)
    logger.info(
        "大会(tournaments.id=%d)の%sの新しい部屋として記録を始めます: private_rooms.id=%d",
        selection.tournament_id,
        "本番" if selection.kind == "main" else "練習",
        room_id,
    )
    return room_id


def _assign_arena_room(
    conn: sqlite3.Connection, session_id: Optional[int], selection: "private_room.ArenaSelection"
) -> int:
    """/adminで選んだアリーナの部屋を返す。部屋をまだ作っていなければ作る(Issue #569)。

    部屋の設定画面で「部屋を作成」を押さないまま試合を記録した場合の部屋は、参加者が空欄のまま
    になる(部屋のページで後から入力する)。大会の部屋と同じく、アプリの再起動では部屋を分けない。
    """
    if selection.room_id is not None and arena_room_db.fetch_room(conn, selection.room_id) is not None:
        return selection.room_id
    room_id = _create_private_room(conn, session_id)
    arena_room_db.create(conn, room_id)
    private_room.bind_arena_room(room_id)
    logger.info("アリーナの新しい部屋として記録を始めます: private_rooms.id=%d", room_id)
    return room_id


def _find_private_room_to_join(conn: sqlite3.Connection, match_id: int) -> Optional[int]:
    """既存の試合を専用部屋に直したとき、入れる部屋を探す(Issue #506)。

    同じ起動の中で、直前の専用部屋の試合の部屋、無ければ直後の試合の部屋を使う。
    ただし試合の時刻がPRIVATE_ROOM_JOIN_MAX_GAP_MINUTES以上離れている部屋には入れない。
    入れる部屋が無ければNoneを返す(呼び出し元が新しい部屋を作る)。
    Issue #519/#569: 大会・アリーナの部屋には自動で入れない(大会の部屋へは部屋のページで直す)。
    """
    target = conn.execute("SELECT session_id, detected_at FROM matches WHERE id = ?", (match_id,)).fetchone()
    target_at = _parse_detected_at(target["detected_at"])
    for comparison, order in (("<", "DESC"), (">", "ASC")):
        neighbor = conn.execute(
            f"SELECT m.private_room_id, m.detected_at FROM matches m "
            f"JOIN private_rooms r ON r.id = m.private_room_id "
            f"WHERE m.session_id IS ? AND m.id {comparison} ? AND r.tournament_id IS NULL "
            f"AND {arena_room_db.NOT_ARENA_SQL} "
            f"ORDER BY m.id {order} LIMIT 1",
            (target["session_id"], match_id),
        ).fetchone()
        if neighbor is None:
            continue
        gap_minutes = abs((_parse_detected_at(neighbor["detected_at"]) - target_at).total_seconds()) / 60
        if gap_minutes < PRIVATE_ROOM_JOIN_MAX_GAP_MINUTES:
            return neighbor["private_room_id"]
    return None


def _reassign_private_room_after_room_type_change(conn: sqlite3.Connection, match_id: int, room_type: str) -> None:
    """試合のroom_typeを手動で直したときに、部屋の割り当てを合わせる(Issue #506)。"""
    row = conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (match_id,)).fetchone()
    if room_type == "random":
        if row["private_room_id"] is None:
            return
        conn.execute("UPDATE matches SET private_room_id = NULL WHERE id = ?", (match_id,))
        logger.info("matches.id=%d を専用部屋(private_rooms.id=%d)から外しました", match_id, row["private_room_id"])
        return
    if row["private_room_id"] is not None:
        return
    room_id = _find_private_room_to_join(conn, match_id)
    created = room_id is None
    if created:
        session_id = conn.execute("SELECT session_id FROM matches WHERE id = ?", (match_id,)).fetchone()["session_id"]
        room_id = _create_private_room(conn, session_id)
    conn.execute("UPDATE matches SET private_room_id = ? WHERE id = ?", (room_id, match_id))
    logger.info(
        "matches.id=%d を専用部屋(private_rooms.id=%d)に%s",
        match_id,
        room_id,
        "新しい部屋として入れました" if created else "入れました",
    )


def save_manual_rank_after(conn: sqlite3.Connection, match_id: int, rank_after: float) -> None:
    """試合のrank_after(ランク変動確定後の値)を手動入力で確定させる(Issue #306)。

    league_changedは対象試合のrank_beforeとの帯番号(int)比較から算出し、あわせて
    書き込む(state/match_state.pyの_finalize()と同じ、帯番号(整数)同士で比較する
    方式。小数のランク値同士で比較すると、帯自体は変わっていないのにゲージの
    僅かな増減だけで誤判定するため)。対象の試合が存在しない、またはランクを
    賭けていない試合(rank_stakedが0)の場合はValueErrorを送出する
    (呼び出し元がfetch_oldest_pending_manual_rank_match()の結果のみを渡す前提のため、
    通常はここに到達しない想定の防御的チェック)。

    Issue #446: このガードは以前`rank_before_ocr`のNULL判定で行っていたが、
    結果バナー確定時のバッジ読み取りに失敗しただけの試合まで弾いてしまい、
    永久に入力できない状態になっていた(save_match_result参照)。

    Issue #308: rank_beforeのチェーンがまだ詰まっていて解決できていない
    (rank_stakedは1だがrank_beforeがまだNULL)試合もValueErrorを送出する
    (fetch_oldest_pending_manual_rank_match()は通常この状態の試合を返さないはずだが、
    直前の試合がまだ未確定のまま呼び出された場合の防御的チェック)。確定後は、
    このrank_afterを引き継ぎ元として待っていた後続の試合のrank_beforeが
    解決できないか確認する(_backfill_next_rank_before参照)。

    Issue #407: 値の修正時は、この試合の「確認済み」にされたランク警告
    (match_rank_warning_acks)をすべて取り消す。判定の前提になっている値そのものが
    変わるため、確認し直させる。

    Issue #338: 既にrank_afterが確定済みの試合に対して呼ばれた場合(値の修正)は、
    通常の初回確定時とは連動更新の扱いを分ける。直後の試合が既に未確定→確定済み
    どちらの状態でも構わず、rank_beforeだけを新しい値へ強制的に上書きする
    (_force_overwrite_next_rank_before参照。通常の_backfill_next_rank_before()は
    「まだ未確定の間だけ埋める」設計のため、修正時にそのまま使うと直後の試合が
    既に確定済みの場合に連動が効かない)。
    """
    row = conn.execute(
        "SELECT rank_before, rank_staked, rank_after, excluded FROM matches WHERE id = ?", (match_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"matches.id={match_id} が見つかりません")
    if row["excluded"]:
        raise ValueError(f"matches.id={match_id} は記録対象外の試合です(先に対象外を解除してください)")
    if not row["rank_staked"]:
        raise ValueError(f"matches.id={match_id} はランクを賭けていない試合です(rank_stakedが0)")
    rank_before = row["rank_before"]
    if rank_before is None:
        raise ValueError(
            f"matches.id={match_id} は直前の試合のrank_afterがまだ未確定のため、rank_beforeを解決できません"
        )
    is_correction = row["rank_after"] is not None

    rank_after = _round_rank(rank_after)
    tier_before = int(rank_before)
    tier_after = int(rank_after)
    if tier_after > tier_before:
        league_changed = "up"
    elif tier_after < tier_before:
        league_changed = "down"
    else:
        league_changed = None

    now = now_jst().isoformat()
    conn.execute(
        "UPDATE matches SET rank_after = ?, league_changed = ?, updated_at = ? WHERE id = ?",
        (rank_after, league_changed, now, match_id),
    )
    conn.commit()
    logger.info(
        "matches.id=%d のrank_afterを手動入力で%s: rank=%s->%s league_changed=%s",
        match_id,
        "修正しました" if is_correction else "確定しました",
        rank_before,
        rank_after,
        league_changed,
    )
    if is_correction:
        # Issue #407: rank_afterが変われば警告の前提そのものが変わるため、
        # この試合の「確認済み」はすべて取り消して判定し直させる
        cleared = clear_rank_warning_acks(conn, match_id)
        if cleared:
            logger.info(
                "matches.id=%d のrank_after修正に伴い、確認済みのランク警告%d件を取り消しました", match_id, cleared
            )
        _force_overwrite_next_rank_before(conn, match_id, rank_after)
    else:
        _backfill_next_rank_before(conn, match_id, rank_after)


_VALID_MATCH_RESULTS = ("win", "lose", "draw")
_VALID_MATCH_ROOM_TYPES = ("random", "private")


def update_match_fields(
    conn: sqlite3.Connection,
    match_id: int,
    *,
    result: Optional[str] = None,
    room_type: Optional[str] = None,
    player_shortage: Optional[bool] = None,
) -> None:
    """試合レコードの手動編集できる項目を更新する(Issue #442、#462)。

    Issue #433(テニスのVS画面をサッカーの試合開始と誤検知)のようなレコードを
    その場で直せるようにする。編集対象はresult/room_type/player_shortageのみに
    留める。rank_before/rank_afterは既存の`/rank-entry`・`/health-check`の入力
    フォーム(Issue #407/#408)と機能が重複するため対象外(ユーザーとの相談で決定)。
    渡さなかった項目は変更しない。

    Issue #462: `player_shortage`(味方が抜けて人数差があった試合か)を追加した。
    `/health-check`の一括修正モードに加え、`/rank-entry`のランク入力フォームからも
    この関数を呼ぶ(試合直後が一番覚えているタイミングのため)。呼び出し元がどの
    画面から来たかはそれぞれのハンドラ側でログに残す。

    Issue #506: room_typeを変えた場合は専用部屋の割り当ても合わせる(野良にしたら
    部屋から外し、専用部屋にしたら同じ起動の隣の部屋へ入れる)。
    """
    if result is None and room_type is None and player_shortage is None:
        return
    row = conn.execute("SELECT id FROM matches WHERE id = ?", (match_id,)).fetchone()
    if row is None:
        raise ValueError(f"matches.id={match_id} が見つかりません")
    if result is not None and result not in _VALID_MATCH_RESULTS:
        raise ValueError(
            f"resultの値が不正です: {result}({'/'.join(_VALID_MATCH_RESULTS)}のいずれかを指定してください)"
        )
    if room_type is not None and room_type not in _VALID_MATCH_ROOM_TYPES:
        raise ValueError(
            f"room_typeの値が不正です: {room_type}({'/'.join(_VALID_MATCH_ROOM_TYPES)}のいずれかを指定してください)"
        )

    updates = []
    params: list = []
    if result is not None:
        updates.append("result = ?")
        params.append(result)
    if room_type is not None:
        updates.append("room_type = ?")
        params.append(room_type)
        # Issue #506: 部屋の割り当てを合わせる(コミットはこの後の更新とまとめて行う)
        _reassign_private_room_after_room_type_change(conn, match_id, room_type)
    if player_shortage is not None:
        updates.append("player_shortage = ?")
        params.append(1 if player_shortage else 0)
    updates.append("updated_at = ?")
    params.append(now_jst().isoformat())
    params.append(match_id)
    conn.execute(f"UPDATE matches SET {', '.join(updates)} WHERE id = ?", params)
    conn.commit()
    logger.info(
        "matches.id=%d を修正しました: result=%s room_type=%s player_shortage=%s",
        match_id,
        result,
        room_type,
        player_shortage,
    )
    if result is not None or player_shortage is not None:
        refresh_rank_after_estimate(conn, match_id)


_PRIVATE_ROOM_SUMMARY_SELECT = """
    SELECT r.id, r.session_id, r.title, r.host_name, r.started_at,
           r.tournament_id, r.tournament_kind, r.stage_name,
           MIN(COALESCE(m.vs_detected_at, m.detected_at)) AS first_detected_at,
           MAX(m.detected_at) AS last_detected_at,
           COUNT(m.id) AS total,
           SUM(m.result = 'win') AS win,
           SUM(m.result = 'draw') AS draw,
           SUM(m.result = 'lose') AS lose,
           """ + vs_screenshot_db.ROOM_THUMBNAIL_SQL + """ AS thumbnail
    FROM private_rooms r
    JOIN matches m ON m.private_room_id = r.id AND m.excluded = 0
"""


def fetch_private_rooms(
    conn: sqlite3.Connection, tournament_id: Optional[int] = None, tournament_kind: Optional[str] = None
) -> list[sqlite3.Row]:
    """専用部屋の一覧を、部屋ごとの成績つきで新しい順に返す(Issue #509)。

    記録対象外(excluded)の試合は数えない。記録対象の試合が1件も無い部屋は返さない
    (試合が0件になった部屋は削除せず一覧に出さないだけにする、Issue #506)。
    並び順は開始時刻(入力値、無ければ最初の試合の記録時刻)の新しい順。

    Issue #518: 引数を省略すると、大会に紐付いていない普通の専用部屋だけを返す
    (大会の練習・本番の部屋は/private-roomsに出さず、大会ページに出すため)。
    tournament_idを渡すとその大会の部屋を返し、tournament_kindで練習/本番に絞れる。
    """
    if tournament_id is None:
        # Issue #569: アリーナの部屋も/private-roomsの一覧・合計に入れない(/arenaからたどる)
        where, params = f"WHERE r.tournament_id IS NULL AND {arena_room_db.NOT_ARENA_SQL} ", ()
    elif tournament_kind is None:
        where, params = "WHERE r.tournament_id = ? ", (tournament_id,)
    else:
        where, params = "WHERE r.tournament_id = ? AND r.tournament_kind = ? ", (tournament_id, tournament_kind)
    return conn.execute(
        _PRIVATE_ROOM_SUMMARY_SELECT
        + where
        + "GROUP BY r.id ORDER BY COALESCE(r.started_at, MIN(COALESCE(m.vs_detected_at, m.detected_at))) DESC, r.id DESC",
        params,
    ).fetchall()


def fetch_private_room(conn: sqlite3.Connection, room_id: int) -> Optional[sqlite3.Row]:
    """専用部屋1件を成績つきで返す(Issue #509)。記録対象の試合が無ければNone。

    Issue #528: 部屋の設定画面で作った部屋は、まだ試合が無くても返す(作った直後からメンバーを
    直せるようにするため)。開始時刻の代わりに作った時刻を返す。
    """
    row = conn.execute(_PRIVATE_ROOM_SUMMARY_SELECT + "WHERE r.id = ? GROUP BY r.id", (room_id,)).fetchone()
    if row is not None:
        return row
    return conn.execute(
        "SELECT r.id, r.session_id, r.title, r.host_name, r.started_at, r.tournament_id, r.tournament_kind, "
        "r.stage_name, r.created_at AS first_detected_at, NULL AS last_detected_at, 0 AS total, 0 AS win, "
        "0 AS draw, 0 AS lose, NULL AS thumbnail FROM private_rooms r WHERE r.id = ? AND r.setup_at IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM matches WHERE private_room_id = r.id)",
        (room_id,),
    ).fetchone()


def fetch_private_room_matches(conn: sqlite3.Connection, room_id: int) -> list[sqlite3.Row]:
    """専用部屋の記録対象の試合を古い順に返す(Issue #509)。"""
    return conn.execute(
        "SELECT * FROM matches WHERE private_room_id = ? AND excluded = 0 ORDER BY id", (room_id,)
    ).fetchall()


def fetch_adjacent_private_rooms(
    conn: sqlite3.Connection, room_id: int
) -> tuple[Optional[sqlite3.Row], Optional[sqlite3.Row]]:
    """一覧(fetch_private_rooms)で時刻が隣り合う部屋を(前の部屋, 次の部屋)で返す(Issue #513)。

    「前」は開始時刻が古い側。一覧に出ない部屋の場合は(None, None)。
    Issue #518: 隣り合う部屋は同じまとまり(普通の専用部屋どうし、または同じ大会の同じ
    区分(練習/本番)どうし)の中で探す。違うまとまりの部屋とつなげたいときは、先に部屋の
    大会の紐付けを揃える。
    """
    room = conn.execute("SELECT tournament_id, tournament_kind FROM private_rooms WHERE id = ?", (room_id,)).fetchone()
    if room is None:
        return None, None
    rooms = fetch_private_rooms(conn, room["tournament_id"], room["tournament_kind"])  # 新しい順
    for index, row in enumerate(rooms):
        if row["id"] == room_id:
            previous_room = rooms[index + 1] if index + 1 < len(rooms) else None
            next_room = rooms[index - 1] if index > 0 else None
            return previous_room, next_room
    return None, None


def split_private_room(conn: sqlite3.Connection, room_id: int, from_match_id: int) -> int:
    """専用部屋の指定した試合以降を新しい部屋に移し、新しい部屋のidを返す(Issue #513)。

    記録対象外の試合も、試合の順番(id)どおりに一緒に移す。新しい部屋のタイトル・主催者・
    開始時刻は空欄で始める(別の部屋なら主催者も違うことが多いため)。元の部屋の入力内容は残す。
    分けられるのは部屋の記録対象の試合のうち2試合目以降だけ(どちらの部屋にも試合が残るように)。
    Issue #569: アリーナの部屋から分けた部屋は、普通の専用部屋になる(1部屋=1セッションのため)。
    """
    visible_ids = [row["id"] for row in fetch_private_room_matches(conn, room_id)]
    if from_match_id not in visible_ids:
        raise ValueError(f"matches.id={from_match_id} は専用部屋(private_rooms.id={room_id})の試合ではありません")
    if visible_ids.index(from_match_id) == 0:
        raise ValueError("部屋の1試合目からは分けられません")
    session_id = conn.execute("SELECT session_id FROM matches WHERE id = ?", (from_match_id,)).fetchone()[0]
    room = conn.execute("SELECT * FROM private_rooms WHERE id = ?", (room_id,)).fetchone()
    with conn:
        # Issue #518: 大会の部屋を分けたら、新しい部屋も同じ大会・区分・段階名のまま
        new_room_id = _create_private_room(
            conn,
            session_id,
            tournament_id=room["tournament_id"],
            tournament_kind=room["tournament_kind"],
            stage_name=room["stage_name"],
        )
        moved = conn.execute(
            "UPDATE matches SET private_room_id = ? WHERE private_room_id = ? AND id >= ?",
            (new_room_id, room_id, from_match_id),
        ).rowcount
        # Issue #545: 手で選んだ自チームの色も引き継ぐ
        conn.execute("UPDATE private_rooms SET mine_color = ? WHERE id = ?", (room["mine_color"], new_room_id))
        # Issue #528: 新しい部屋も同じメンバーで始める(入れ替わった人は部屋のページで直す)
        room_member_db.copy_room_members(conn, room_id, new_room_id)
        # Issue #529: 大会の部屋の対戦の組み合わせも同じにする
        participant_db.copy_room_side_entries(conn, room_id, new_room_id)
        # Issue #536: 新しい部屋は分けた試合の時点の出場メンバーで始め、それより後の交代を移す
        lineup_db.split_room_lineup(conn, room_id, new_room_id, from_match_id)
    logger.info(
        "専用部屋(private_rooms.id=%d)を分けました: matches.id=%d以降の%d試合を新しい部屋(private_rooms.id=%d)へ移しました",
        room_id,
        from_match_id,
        moved,
        new_room_id,
    )
    return new_room_id


def merge_private_rooms(conn: sqlite3.Connection, earlier_room_id: int, later_room_id: int) -> None:
    """時刻が隣り合う2つの専用部屋を、先の部屋へつなげる(Issue #513)。

    後の部屋の試合をすべて先の部屋へ移す。タイトル・主催者名は先の部屋の値を残し、
    先の部屋で空欄の項目だけ後の部屋の値で埋める。開始時刻は先の部屋の値のまま(後の部屋の
    開始時刻で埋めると、先の部屋の試合より後の時刻が開始時刻になってしまうため)。
    試合が無くなった後の部屋は削除しない(一覧に出さないだけ、Issue #506)。
    """
    _, next_room = fetch_adjacent_private_rooms(conn, earlier_room_id)
    if next_room is None or next_room["id"] != later_room_id:
        raise ValueError(
            f"専用部屋(private_rooms.id={earlier_room_id})と(private_rooms.id={later_room_id})は時刻が隣り合っていません"
        )
    earlier = conn.execute("SELECT * FROM private_rooms WHERE id = ?", (earlier_room_id,)).fetchone()
    later = conn.execute("SELECT * FROM private_rooms WHERE id = ?", (later_room_id,)).fetchone()
    title = earlier["title"] or later["title"]
    host_name = earlier["host_name"] or later["host_name"]
    later_first_at = conn.execute(
        f"SELECT MIN({lineup_db.MATCH_TIME_SQL}) FROM matches WHERE private_room_id = ? AND excluded = 0", (later_room_id,)
    ).fetchone()[0]
    with conn:
        moved = conn.execute(
            "UPDATE matches SET private_room_id = ? WHERE private_room_id = ?",
            (earlier_room_id, later_room_id),
        ).rowcount
        conn.execute(
            "UPDATE private_rooms SET title = ?, host_name = ?, updated_at = ? WHERE id = ?",
            (title, host_name, now_jst().isoformat(), earlier_room_id),
        )
        # Issue #528: 後の部屋にしかいないメンバーを足す
        room_member_db.merge_room_members(conn, earlier_room_id, later_room_id)
        # Issue #536: 後の部屋の出場メンバーは、後の部屋の最初の試合からの交代として先の部屋へ移す
        lineup_db.merge_room_lineups(conn, earlier_room_id, later_room_id, later_first_at)
    logger.info(
        "専用部屋をつなげました: private_rooms.id=%d の%d試合を private_rooms.id=%d へ移しました"
        "(後の部屋の title=%s host_name=%s started_at=%s)",
        later_room_id,
        moved,
        earlier_room_id,
        later["title"],
        later["host_name"],
        later["started_at"],
    )


TEAM_COLORS = ("blue", "red")


def set_private_room_mine_color(conn: sqlite3.Connection, room_id: int, mine_color: Optional[str]) -> None:
    """部屋の自チームの色を手で選ぶ(Issue #545)。Noneで自動(VS画面のチームカラー)に戻す。"""
    if mine_color is not None and mine_color not in TEAM_COLORS:
        raise ValueError(f"自チームの色が正しくありません: {mine_color!r}")
    with conn:
        updated = conn.execute(
            "UPDATE private_rooms SET mine_color = ?, updated_at = ? WHERE id = ?",
            (mine_color, now_jst().isoformat(), room_id),
        ).rowcount
    if not updated:
        raise ValueError(f"private_rooms.id={room_id} が見つかりません")
    logger.info("専用部屋(private_rooms.id=%d)の自チームの色を%sにしました", room_id, mine_color or "自動")


def update_private_room(
    conn: sqlite3.Connection,
    room_id: int,
    *,
    title: Optional[str],
    host_name: Optional[str],
    started_at: Optional[datetime],
) -> None:
    """専用部屋のタイトル・主催者名・開始時刻を保存する(Issue #511)。

    空欄(None)はNULLとして保存する。開始時刻がNULLの間は、部屋の最初の試合の
    記録時刻を開始時刻として表示する(Issue #506)。
    """
    row = conn.execute("SELECT * FROM private_rooms WHERE id = ?", (room_id,)).fetchone()
    if row is None:
        raise ValueError(f"private_rooms.id={room_id} が見つかりません")
    started_at_text = started_at.isoformat() if started_at is not None else None
    conn.execute(
        "UPDATE private_rooms SET title = ?, host_name = ?, started_at = ?, updated_at = ? WHERE id = ?",
        (title, host_name, started_at_text, now_jst().isoformat(), room_id),
    )
    conn.commit()
    logger.info(
        "専用部屋(private_rooms.id=%d)を更新しました: title=%s->%s host_name=%s->%s started_at=%s->%s",
        room_id,
        row["title"],
        title,
        row["host_name"],
        host_name,
        row["started_at"],
        started_at_text,
    )


def set_private_room_tournament(
    conn: sqlite3.Connection,
    room_id: int,
    *,
    tournament_id: Optional[int],
    tournament_kind: Optional[str],
    stage_name: Optional[str],
) -> None:
    """専用部屋を大会の練習・本番に紐付ける、または外す(Issue #518)。

    tournament_idがNoneなら普通の専用部屋に戻す(区分・段階名も消す)。段階名は本番の
    部屋にだけ残す。
    """
    row = conn.execute("SELECT * FROM private_rooms WHERE id = ?", (room_id,)).fetchone()
    if row is None:
        raise ValueError(f"private_rooms.id={room_id} が見つかりません")
    if tournament_id is None:
        tournament_kind = stage_name = None
    else:
        if conn.execute("SELECT 1 FROM tournaments WHERE id = ?", (tournament_id,)).fetchone() is None:
            raise ValueError(f"tournaments.id={tournament_id} が見つかりません")
        if arena_room_db.fetch_room(conn, room_id) is not None:
            raise ValueError("アリーナの部屋は大会に紐付けられません")
        if tournament_kind not in ("practice", "main"):
            raise ValueError(f"部屋の区分が正しくありません: {tournament_kind}")
        if tournament_kind != "main":
            stage_name = None
    conn.execute(
        "UPDATE private_rooms SET tournament_id = ?, tournament_kind = ?, stage_name = ?, updated_at = ? WHERE id = ?",
        (tournament_id, tournament_kind, stage_name, now_jst().isoformat(), room_id),
    )
    conn.commit()
    if (row["tournament_id"], row["tournament_kind"], row["stage_name"]) != (tournament_id, tournament_kind, stage_name):
        logger.info(
            "専用部屋(private_rooms.id=%d)の大会の紐付けを変えました: tournament_id=%s->%s 区分=%s->%s 段階名=%s->%s",
            room_id,
            row["tournament_id"],
            tournament_id,
            row["tournament_kind"],
            tournament_kind,
            row["stage_name"],
            stage_name,
        )


def delete_match(conn: sqlite3.Connection, match_id: int) -> None:
    """試合レコードを関連テーブルごと削除する(Issue #442)。

    SQLiteの外部キー制約は現状有効化されていないため、matchesだけ消すと
    goals/vs_slot_ranks/match_rank_warning_acksが孤立行として残ってしまう。
    Issue #433でテニスの誤検知(matches id=45)を手動SQLで削除した際、この3テーブルを
    個別に消す必要があったことを踏まえ、まとめて削除する。`vs_rank_snapshots`は
    session単位でmatch_idと直接紐付いていないため対象外。

    削除前の内容はログにINFOで残す(削除後に内容を追えるようにする、今回のように
    「消してから聞かれても分からない」を防ぐため)。クリップファイル
    (`clips/rank_entry_clips/`等)の削除は`web/server.py`側の責務とする
    (db.pyはファイルシステムに依存しない、という既存方針を踏襲する)。
    """
    row = conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
    if row is None:
        raise ValueError(f"matches.id={match_id} が見つかりません")
    logger.info("matches.id=%d を削除します(削除前の内容: %s)", match_id, dict(row))
    conn.execute("DELETE FROM goals WHERE match_id = ?", (match_id,))
    conn.execute("DELETE FROM vs_slot_ranks WHERE match_id = ?", (match_id,))
    conn.execute("DELETE FROM match_rank_warning_acks WHERE match_id = ?", (match_id,))
    # Issue #529: 試合ごとの出場者
    participant_db.delete_for_match(conn, match_id)
    # Issue #522: 大会固有のテーブル
    for table in tournament_db.tables_with_match_id(conn):
        conn.execute(f"DELETE FROM {table} WHERE match_id = ?", (match_id,))
    conn.execute("DELETE FROM matches WHERE id = ?", (match_id,))
    conn.commit()
    logger.info("matches.id=%d を削除しました", match_id)


def _relink_rank_before(conn: sqlite3.Connection, target_id: int) -> None:
    """target_id(ランクを賭けた・記録対象の試合)のrank_beforeを、直前の「ランクを
    賭けた・記録対象の試合」のrank_afterから張り直す(Issue #479)。

    記録対象外の切り替えでチェーンの並びが変わったときに使う。値の決め方は
    _resolve_rank_beforeと同じ(直前が無ければ自身のrank_before_ocr、直前が未確定
    ならNULL)。ただしtarget自身のrank_afterが確定済みの場合は、rank_beforeを
    NULLへ戻すことはしない(確定済みの試合のΔが計算できなくなるため)。値を
    張り替える場合は_force_overwrite_next_rank_beforeと同じくWARNINGを出す。
    """
    target = conn.execute(
        "SELECT id, rank_before, rank_before_ocr, rank_after FROM matches WHERE id = ?", (target_id,)
    ).fetchone()
    previous = conn.execute(
        "SELECT id, rank_after FROM matches WHERE id < ? AND rank_staked = 1 AND excluded = 0 "
        "ORDER BY id DESC LIMIT 1",
        (target_id,),
    ).fetchone()
    if previous is None:
        new_rank_before = _round_rank(target["rank_before_ocr"])
    else:
        new_rank_before = previous["rank_after"]
    if new_rank_before == target["rank_before"]:
        return
    if new_rank_before is None and target["rank_after"] is not None:
        logger.warning(
            "matches.id=%d は直前の試合(id=%s)が未確定のためrank_beforeを張り直せませんでした"
            "(rank_afterが確定済み(%s)のため、現在のrank_before=%sのまま残します。要手動確認)",
            target_id,
            previous["id"] if previous is not None else None,
            target["rank_after"],
            target["rank_before"],
        )
        return
    conn.execute(
        "UPDATE matches SET rank_before = ?, updated_at = ? WHERE id = ?",
        (new_rank_before, now_jst().isoformat(), target_id),
    )
    conn.commit()
    logger.info(
        "matches.id=%d のrank_beforeを、記録対象外の切り替えに伴い%sから%sへ張り直しました",
        target_id,
        target["rank_before"],
        new_rank_before,
    )
    refresh_rank_after_estimate(conn, target_id)
    if target["rank_after"] is not None:
        logger.warning(
            "matches.id=%d は既にrank_afterが確定済み(%s)のままrank_beforeのみ張り直したため、"
            "league_changedの判定基準が古いrank_beforeのままになっている可能性があります(要手動確認)",
            target_id,
            target["rank_after"],
        )


def set_match_excluded(conn: sqlite3.Connection, match_id: int, excluded: bool) -> None:
    """試合を記録対象外にする/対象外を解除する(Issue #479)。

    記録対象外の試合は**試合そのものが無かったもの**として扱う。勝率・直近試合結果
    ログ・ランク推移グラフ・ランク増減分布・手動入力待ちの件数・rank_beforeチェーン
    など、matchesを集計・参照する箇所はすべてexcluded = 0で絞り込む。一方、行自体と
    goals(得点者・アシスト)は削除せずそのまま残す(ユーザー要望。delete_match()との
    違いはここ)。

    切り替えるとrank_beforeチェーンの並びが変わるため、その場で張り直す:

    - 対象外にした場合: 直後の「ランクを賭けた・記録対象の試合」のrank_beforeを、
      この試合を飛ばした直前の試合のrank_afterで張り直す(レッグバンドモード等で
      未確定のまま止まっていたチェーンがこれで流れる)
    - 対象外を解除した場合: この試合自身(ランクを賭けた試合なら)と、その直後の
      試合のrank_beforeを、この試合を挟んだ並びで張り直す
    """
    row = conn.execute("SELECT id, excluded, rank_staked FROM matches WHERE id = ?", (match_id,)).fetchone()
    if row is None:
        raise ValueError(f"matches.id={match_id} が見つかりません")
    if bool(row["excluded"]) == excluded:
        return
    conn.execute(
        "UPDATE matches SET excluded = ?, updated_at = ? WHERE id = ?",
        (1 if excluded else 0, now_jst().isoformat(), match_id),
    )
    conn.commit()
    logger.info("matches.id=%d を%sしました", match_id, "記録対象外に" if excluded else "記録対象に戻")
    if not excluded and row["rank_staked"]:
        _relink_rank_before(conn, match_id)
    following = conn.execute(
        "SELECT id FROM matches WHERE id > ? AND rank_staked = 1 AND excluded = 0 ORDER BY id ASC LIMIT 1",
        (match_id,),
    ).fetchone()
    if following is not None:
        _relink_rank_before(conn, following["id"])


def fetch_oldest_pending_manual_rank_match(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    """rank_after未確定(手動入力待ち)の試合のうち、最も古い1件を返す(Issue #306)。

    ランクを賭けた試合(rank_stakedが1)かつrank_afterが未確定(NULL)の
    ものが対象。ランクを賭けない試合はrank_stakedが0のため対象外
    (従来どおり)。1件も無ければNoneを返す。

    Issue #308/#446: 判定にはrank_before(チェーン導出値、まだ解決できておらず
    NULLのことがある)ではなくrank_staked(VS画面で自分のランクバッジを読めたか、
    チェーンの解決状況に関わらず必ず入っている)を使う。古い順に確定させていく
    運用であれば返す試合のrank_beforeは通常既に解決済みのはずだが、万一
    (直前セッションの終わり際等)未解決のまま返ることもありうるため、
    呼び出し側(web/server.py)でrank_beforeがNoneの場合の表示を用意している。
    """
    return conn.execute(
        "SELECT * FROM matches WHERE rank_staked = 1 AND excluded = 0 AND rank_after IS NULL "
        "ORDER BY id ASC LIMIT 1"
    ).fetchone()


def fetch_pending_manual_rank_match_count(conn: sqlite3.Connection) -> int:
    """rank_after未確定(手動入力待ち)の試合の件数を返す(Issue #308)。

    /rank-entryページで「他に○件未確定です」という形の目安表示に使う
    (fetch_oldest_pending_manual_rank_matchと同じ絞り込み条件)。
    """
    row = conn.execute(
        "SELECT COUNT(*) AS count FROM matches WHERE rank_staked = 1 AND excluded = 0 AND rank_after IS NULL"
    ).fetchone()
    return row["count"]


def fetch_match(conn: sqlite3.Connection, match_id: int) -> Optional[sqlite3.Row]:
    """指定したidの試合を1件取得する。無ければNoneを返す(Issue #307、動画クリップの
    ラベル表示用に試合情報を引く用途)。
    """
    return conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()


def fetch_all_matches(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """保存済みの試合結果を記録順(id昇順)ですべて取得する。"""
    return conn.execute("SELECT * FROM matches ORDER BY id").fetchall()


def fetch_recent_matches(
    conn: sqlite3.Connection,
    limit: int,
    *,
    room_type: Optional[str] = None,
    session_id: Optional[int] = None,
) -> list[sqlite3.Row]:
    """直近limit件の試合を、古い順(id昇順)で返す。

    配信セッションをまたいで「直近N試合」を一覧表示したいウィジェット向け
    (直近試合結果ログ等)。該当件数がlimit未満の場合はある分だけ返す。
    ランク推移グラフは Issue #436 以降 fetch_confirmed_rank_matches を使う。

    Issue #422: room_type / session_idを指定するとその条件で絞り込む。直近試合結果
    ログ(/overlay/match-log)が、配信をまたいで野良と専用部屋の結果を混ぜて表示して
    しまうのを防ぐために使う(絞り込み方の詳細はweb/server.pyの_fetch_match_log参照)。
    いずれも省略時は絞り込まない。

    Issue #479: 記録対象外(excluded)の試合は常に含めない。
    """
    query = "SELECT * FROM matches"
    conditions = ["excluded = 0"]
    params: list = []
    if room_type is not None:
        conditions.append("room_type = ?")
        params.append(room_type)
    if session_id is not None:
        conditions.append("session_id = ?")
        params.append(session_id)
    query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(query, tuple(params)).fetchall()
    return list(reversed(rows))


def fetch_confirmed_rank_matches(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """rank_afterが確定済みの野良の試合を記録順(id昇順)ですべて返す(Issue #436)。

    ランク推移グラフ用。専用部屋・ランクを賭けない試合・確定待ちの試合は含めない。
    ランクを賭けた試合は必ず'random'で保存される(save_match_result参照)ため、
    room_typeの条件は実質的には重複だが、専用部屋を数に含めないという意図を
    明示するために残している。
    """
    return conn.execute(
        "SELECT * FROM matches WHERE rank_after IS NOT NULL AND room_type = 'random' AND excluded = 0 ORDER BY id"
    ).fetchall()


def fetch_latest_rank_after(conn: sqlite3.Connection) -> Optional[float]:
    """直近の確定済みrank_afterを返す(Issue #313、ランク推移グラフの「現在のランク」用)。

    配信セッションで絞り込まない全期間のうち最新の1件。該当が1件も無ければNoneを返す。
    """
    row = conn.execute(
        "SELECT rank_after FROM matches WHERE rank_after IS NOT NULL AND excluded = 0 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row["rank_after"] if row is not None else None


def fetch_max_rank_after(conn: sqlite3.Connection) -> Optional[float]:
    """全期間のrank_afterの最大値を返す(Issue #313、ランク推移グラフの「最高ランク」用)。

    RANK_GRAPH_MATCH_LIMITによるグラフの表示範囲とは独立に、DB全体から集計する
    (ユーザー確認済み)。該当が1件も無ければNoneを返す。
    """
    row = conn.execute("SELECT MAX(rank_after) AS max_rank FROM matches WHERE excluded = 0").fetchone()
    return row["max_rank"]


def fetch_matches_for_session(conn: sqlite3.Connection, session_id: int) -> list[sqlite3.Row]:
    """指定した配信セッションに属する試合を記録順(id昇順)で取得する。

    Issue #101(勝敗別ランク増減分布)向け。記録対象外(excluded、Issue #479)の試合は含めない。
    """
    return conn.execute(
        "SELECT * FROM matches WHERE session_id = ? AND excluded = 0 ORDER BY id", (session_id,)
    ).fetchall()


def save_goal(
    conn: sqlite3.Connection,
    match_id: int,
    scorer_name: Optional[str],
    assist_name: Optional[str],
    detected_at: datetime,
    is_own_goal: bool = False,
    record_all: bool = False,
) -> Optional[int]:
    """ゴールを1件goalsテーブルに保存する。

    Issue #530: record_all=True(専用部屋の試合)のときは、GOAL_RECORD_MODEに関わらず"all"と
    同じ扱いで保存する。部屋の得点ランキング・プレイヤーへの結び付けに、許可リスト外の人の
    ゴールも要るため(部屋のページはブラウザで自分が見るだけ、Issue #511と同じ考え方)。

    scorer_nameがNoneの場合(OCR失敗等)は.envのGOAL_RECORD_MODEに関わらず
    保存できずNoneを返す(Issue #522: record_all=Trueのときは得点者なしで保存する)。scorer_nameが存在する場合の挙動はGOAL_RECORD_MODE
    (config.get_goal_record_mode()、モジュールdocstring参照)によって変わる:
    "all"は常にそのまま保存、"allowlist"はどちらか一方が許可リストにあれば
    両方そのまま保存(どちらも無ければNoneを返す)、"allowlist_redact"は
    どちらか一方が許可リストにあれば保存するが、許可リストに無い方の名前は
    NULLにして保存する。

    Issue #217: オウンゴール(is_own_goal=True)は得点者名パネル自体が表示され
    ないためscorer_nameは常にNoneで渡ってくる(state.match_state参照)。
    GOAL_RECORD_MODE="all"の場合のみ、scorer_nameに固定文字列「オウンゴール」を
    書き込んで記録する。許可リストと照合できる実名が無いため、allowlist/
    allowlist_redactでは記録しない。
    """
    mode = "all" if record_all else get_goal_record_mode()

    if is_own_goal:
        if mode != "all":
            logger.info(
                "オウンゴールを検知しましたがGOAL_RECORD_MODE=allではないため記録しません: match_id=%d",
                match_id,
            )
            return None
        scorer_name = "オウンゴール"

    if not scorer_name:
        if not record_all:
            logger.info("ゴールを検知しましたが得点者名を読み取れなかったため記録しません: match_id=%d", match_id)
            return None
        # Issue #522: 専用部屋では、得点者名を読めなくてもゴール自体は残す(後から手で直せる
        # ようにするため。大会の体力制のルールではゴールが1件抜けると計算が合わなくなる)
        logger.info("得点者名を読み取れなかったゴールを、得点者なしで記録します: match_id=%d", match_id)
        scorer_name = None

    scorer_allowed = bool(scorer_name) and is_allowed_player(scorer_name)
    assist_allowed = bool(assist_name) and is_allowed_player(assist_name)

    if mode != "all" and not scorer_allowed and not assist_allowed:
        logger.info(
            "ゴールを検知しましたが得点者・アシスト者とも許可リストに無いため記録しません: match_id=%d",
            match_id,
        )
        return None

    if mode == "allowlist_redact":
        if not scorer_allowed:
            scorer_name = None
        if not assist_allowed:
            assist_name = None

    now = now_jst().isoformat()
    cursor = conn.execute(
        "INSERT INTO goals (match_id, detected_at, scorer_name, assist_name, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (match_id, detected_at.isoformat(), scorer_name, assist_name, now, now),
    )
    conn.commit()
    return cursor.lastrowid


def fetch_all_goals(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """保存済みのゴールを記録順(id昇順)ですべて取得する。"""
    return conn.execute("SELECT * FROM goals ORDER BY id").fetchall()


def fetch_goals_for_session(conn: sqlite3.Connection, session_id: int) -> list[sqlite3.Row]:
    """指定した配信セッションに属する試合のゴールを記録順(id昇順)で取得する。

    Issue #96(ゴール/アシスト統計、配信セッション単位のみ)向け。matches.session_id
    経由で絞り込む(goalsテーブル自体はsession_idを持たない)。
    """
    return conn.execute(
        "SELECT goals.* FROM goals "
        "JOIN matches ON goals.match_id = matches.id "
        "WHERE matches.session_id = ? "
        "ORDER BY goals.id",
        (session_id,),
    ).fetchall()


def save_vs_slot_ranks(
    conn: sqlite3.Connection,
    match_id: int,
    mine_ranks: list[SlotRank],
    opponent_ranks: list[SlotRank],
) -> list[int]:
    """VS画面確定時点の両チーム最大4人分のランクバッジをvs_slot_ranksテーブルに保存する。

    mine_ranks/opponent_ranksはそれぞれスロット0(カメラに最も近い位置、
    自チーム側は自分自身)〜3(最も奥)の順(detection.vs_rank.read_vs_screen_ranks
    の戻り値と対応させること)。読み取れなかったスロット(SlotRank(None, None))も
    rank_tier/rank_tier_labelがNULLの行としてそのまま保存する(goalsと異なり
    許可リストによるフィルタリングは行わない、モジュールdocstring参照)。
    挿入した各レコードのidをリストで返す。
    """
    now = now_jst().isoformat()
    inserted_ids = []
    for side, ranks in (("mine", mine_ranks), ("opponent", opponent_ranks)):
        for slot_index, slot_rank in enumerate(ranks):
            cursor = conn.execute(
                "INSERT INTO vs_slot_ranks "
                "(match_id, side, slot_index, rank_tier, rank_tier_label, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (match_id, side, slot_index, slot_rank.value, slot_rank.tier, now, now),
            )
            inserted_ids.append(cursor.lastrowid)
    conn.commit()
    refresh_rank_after_estimate(conn, match_id)
    return inserted_ids


def fetch_all_sessions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """配信セッションを開始順(id昇順)ですべて取得する(Issue #408)。

    健全性チェック一覧で、試合を配信セッションごとに区切って表示するために使う
    (どの配信のアーカイブを見に行けばよいか分かるようにするため)。
    """
    return conn.execute("SELECT * FROM sessions ORDER BY id").fetchall()


def fetch_next_match(conn: sqlite3.Connection, match_id: int) -> Optional[sqlite3.Row]:
    """指定した試合の次の試合(id昇順で直後の1件)を返す。無ければNone(Issue #407)。

    ランク入力値の検証ルールI(次の試合のVS画面で読んだ自分の帯と照合する)で使う。
    ランクを賭けたかどうかで絞り込まないのは、次の試合が「ランクを賭けない試合」
    だった場合もVS画面自体は表示され、自分のバッジが読めていれば照合に使えるため
    (読めていなければ呼び出し元がルールごとスキップする)。

    Issue #479: 記録対象外(excluded)の試合は飛ばす(試合そのものが無かったものとして扱うため)。
    """
    return conn.execute(
        "SELECT * FROM matches WHERE id > ? AND excluded = 0 ORDER BY id ASC LIMIT 1", (match_id,)
    ).fetchone()


def fetch_rank_warning_acks(conn: sqlite3.Connection, match_id: int) -> frozenset[str]:
    """指定した試合で「確認済み」にされている警告のルールコード集合を返す(Issue #407)。"""
    rows = conn.execute(
        "SELECT rule_code FROM match_rank_warning_acks WHERE match_id = ?", (match_id,)
    ).fetchall()
    return frozenset(row["rule_code"] for row in rows)


def save_rank_warning_ack(conn: sqlite3.Connection, match_id: int, rule_code: str) -> None:
    """警告1件を「確認済み」にする(Issue #407)。既に確認済みの場合は何もしない(冪等)。"""
    now = now_jst().isoformat()
    conn.execute(
        "INSERT OR IGNORE INTO match_rank_warning_acks "
        "(match_id, rule_code, acknowledged_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (match_id, rule_code, now, now, now),
    )
    conn.commit()


def delete_rank_warning_ack(conn: sqlite3.Connection, match_id: int, rule_code: str) -> None:
    """「確認済み」を取り消す(Issue #407)。誤って押した場合に戻せるようにするため。"""
    conn.execute(
        "DELETE FROM match_rank_warning_acks WHERE match_id = ? AND rule_code = ?", (match_id, rule_code)
    )
    conn.commit()


def clear_rank_warning_acks(conn: sqlite3.Connection, match_id: int) -> int:
    """指定した試合の「確認済み」をすべて取り消し、削除件数を返す(Issue #407)。

    rank_afterが修正されると警告の前提そのものが変わるため、
    save_manual_rank_after()の修正パスから呼ぶ。
    """
    cursor = conn.execute("DELETE FROM match_rank_warning_acks WHERE match_id = ?", (match_id,))
    conn.commit()
    return cursor.rowcount


def fetch_vs_slot_ranks(conn: sqlite3.Connection, match_id: int) -> list[sqlite3.Row]:
    """指定した試合のVSスロットランクをside, slot_index順ですべて取得する。"""
    return conn.execute(
        "SELECT * FROM vs_slot_ranks WHERE match_id = ? ORDER BY side, slot_index",
        (match_id,),
    ).fetchall()


def save_vs_rank_snapshot(
    conn: sqlite3.Connection,
    session_id: Optional[int],
    mine_ranks: list[SlotRank],
    opponent_ranks: list[SlotRank],
    mine_team_color: Optional[str],
    opponent_team_color: Optional[str],
    detected_at: datetime,
) -> int:
    """対戦相手ランク比較ウィジェット向けの「直近VS画面スナップショット」を1件保存する(Issue #145)。

    試合結果確定(save_match_result/save_vs_slot_ranks)を待たず、VS画面確定を
    検知した瞬間に呼ぶ想定(モジュールdocstring参照)。mine_ranks/opponent_ranks
    が両方空リストの場合(VS画面を見逃した試合が終了した際のリセット用)は
    スロット行を1件も作らず、ヘッダー行のみ保存する。挿入したヘッダー行のidを返す。
    """
    now = now_jst().isoformat()
    cursor = conn.execute(
        "INSERT INTO vs_rank_snapshots "
        "(session_id, detected_at, mine_team_color, opponent_team_color, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (session_id, detected_at.isoformat(), mine_team_color, opponent_team_color, now, now),
    )
    snapshot_id = cursor.lastrowid
    for side, ranks in (("mine", mine_ranks), ("opponent", opponent_ranks)):
        for slot_index, slot_rank in enumerate(ranks):
            conn.execute(
                "INSERT INTO vs_rank_snapshot_slots "
                "(snapshot_id, side, slot_index, rank_tier, rank_tier_label, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (snapshot_id, side, slot_index, slot_rank.value, slot_rank.tier, now, now),
            )
    conn.commit()
    return snapshot_id


def fetch_latest_vs_rank_snapshot(
    conn: sqlite3.Connection, session_id: Optional[int] = None
) -> Optional[sqlite3.Row]:
    """直近VS画面スナップショットのヘッダー行を返す。1件も無い場合はNone。

    Issue #359: session_idを指定すると、そのセッションのスナップショットのみを
    対象にする(配信セッション開始直後、前回配信分の値が初期表示として残らない
    ようにするため、_fetch_matches_countと同じパターン)。省略時は全期間から
    最新1件を返す従来通りの挙動。
    """
    query = "SELECT * FROM vs_rank_snapshots"
    params: tuple = ()
    if session_id is not None:
        query += " WHERE session_id = ?"
        params = (session_id,)
    query += " ORDER BY id DESC LIMIT 1"
    return conn.execute(query, params).fetchone()


def fetch_vs_rank_snapshot_slots(conn: sqlite3.Connection, snapshot_id: int) -> list[sqlite3.Row]:
    """指定したスナップショットのスロット行をside, slot_index順ですべて取得する。"""
    return conn.execute(
        "SELECT * FROM vs_rank_snapshot_slots WHERE snapshot_id = ? ORDER BY side, slot_index",
        (snapshot_id,),
    ).fetchall()


def backup_database(conn: sqlite3.Connection, dest_path: Path) -> Path:
    """DBの内容をそのままdest_pathへ複製する(SQLiteのオンラインバックアップAPI)。

    記録漏れ試合の手動追加(Issue #489)のように、試合IDの繰り下げを伴う書き込みの
    直前に取る。検知ループが別のコネクションで書き込んでいる最中でも一貫した内容を
    複製できる。
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    backup_conn = sqlite3.connect(dest_path)
    try:
        conn.backup(backup_conn)
    finally:
        backup_conn.close()
    return dest_path


@dataclass(frozen=True)
class ManualMatchPlan:
    """記録漏れ試合を追加したときに何が書き込まれ、何が変わるか(Issue #489)。

    確認画面の表示と、実際の書き込み(insert_manual_match)の両方がこれを使う。
    試合IDはすべて**追加前**のもの。
    """

    position: manual_match.InsertPosition
    # 引き継ぎ元(直前のランクを賭けた・記録対象の試合)と、そこから引き継ぐ試合前ランク
    previous_staked_id: int
    rank_before: float
    league_changed: Optional[str]
    # 試合IDが1つ後ろへずれる試合(追加前のID、昇順)
    shifted_match_ids: tuple[int, ...]
    # 試合前ランクが書き換わる後続の試合(直後のランクを賭けた・記録対象の試合)
    next_staked_id: Optional[int]
    next_staked_old_rank_before: Optional[float]
    next_staked_rank_after: Optional[float]
    # 過去の配信として追加する場合の、属するセッションの開始時刻の書き換え(Issue #491)。
    # 書き換えない場合はどちらもNone
    session_old_started_at: Optional[datetime] = None
    session_new_started_at: Optional[datetime] = None


def _parse_detected_at(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=JST)


def plan_manual_match_insert(
    conn: sqlite3.Connection, entry: manual_match.ManualMatchEntry, current_session_id: Optional[int]
) -> ManualMatchPlan:
    """記録漏れ試合をどこへ追加し、何が変わるかを求める(書き込みはしない、Issue #489)。

    条件を満たさない場合は`manual_match.ManualMatchError`を送出する:

    - 挿入位置が決まらない(配信の途中に入る時刻等、`manual_match.decide_insert_position`参照)
    - 試合前ランクの引き継ぎ元(直前のランクを賭けた試合)が無い、または未確定
      (値を捏造しない。未確定なら先に`/rank-entry`で確定させてもらう)
    - 勝敗とランクの変化がゲーム仕様上ありえない(`manual_match.check_rank_change`)
    """
    refs = [
        manual_match.MatchRef(
            id=row["id"], detected_at=_parse_detected_at(row["detected_at"]), session_id=row["session_id"]
        )
        for row in conn.execute("SELECT id, detected_at, session_id FROM matches ORDER BY id")
    ]
    position = manual_match.decide_insert_position(entry.detected_at, refs, current_session_id)
    boundary = position.new_id

    query = "SELECT id, rank_after FROM matches WHERE rank_staked = 1 AND excluded = 0"
    params: tuple = ()
    if boundary is not None:
        query += " AND id < ?"
        params = (boundary,)
    previous_staked = conn.execute(query + " ORDER BY id DESC LIMIT 1", params).fetchone()
    if previous_staked is None:
        raise manual_match.ManualMatchError(
            "rank_after", "この試合より前にランクを賭けた試合が無いため、試合前のランクを決められません。"
        )
    if previous_staked["rank_after"] is None:
        raise manual_match.ManualMatchError(
            "rank_after",
            f"直前のランクを賭けた試合(id={previous_staked['id']})のランクがまだ確定していません。"
            "先にランク手動入力(/rank-entry)で確定させてください。",
        )
    rank_before = previous_staked["rank_after"]
    problems = manual_match.check_rank_change(entry.result, rank_before, entry.rank_after)
    if problems:
        raise manual_match.ManualMatchError("rank_after", " ".join(problems))

    shifted: tuple[int, ...] = ()
    next_staked = None
    if boundary is not None:
        shifted = tuple(
            row["id"] for row in conn.execute("SELECT id FROM matches WHERE id >= ? ORDER BY id", (boundary,))
        )
        next_staked = conn.execute(
            "SELECT id, rank_before, rank_after FROM matches "
            "WHERE id >= ? AND rank_staked = 1 AND excluded = 0 ORDER BY id ASC LIMIT 1",
            (boundary,),
        ).fetchone()

    session_old_started_at = None
    session_new_started_at = None
    session_row = conn.execute("SELECT started_at FROM sessions WHERE id = ?", (position.session_id,)).fetchone()
    if session_row is not None:
        started_at = _parse_detected_at(session_row["started_at"])
        session_new_started_at = manual_match.past_session_started_at(entry.detected_at, position, started_at)
        if session_new_started_at is not None:
            session_old_started_at = started_at
    return ManualMatchPlan(
        position=position,
        previous_staked_id=previous_staked["id"],
        rank_before=rank_before,
        league_changed=manual_match.league_change(rank_before, entry.rank_after),
        shifted_match_ids=shifted,
        next_staked_id=next_staked["id"] if next_staked is not None else None,
        next_staked_old_rank_before=next_staked["rank_before"] if next_staked is not None else None,
        next_staked_rank_after=next_staked["rank_after"] if next_staked is not None else None,
        session_old_started_at=session_old_started_at,
        session_new_started_at=session_new_started_at,
    )


# 試合IDを参照している列。IDを繰り下げるときはすべて揃えて動かす
# (vs_rank_snapshotsはセッション単位で試合IDを持たないため対象外、delete_matchと同じ)
_MATCH_ID_COLUMNS = (
    ("matches", "id"),
    ("goals", "match_id"),
    ("vs_slot_ranks", "match_id"),
    ("match_rank_warning_acks", "match_id"),
    # Issue #529: 試合ごとの出場者(UNIQUE(match_id, side, slot)等も2段階の更新でぶつからない)
    ("match_participants", "match_id"),
    ("match_side_entries", "match_id"),
)


def _shift_match_ids(conn: sqlite3.Connection, boundary: int) -> None:
    """boundary以上の試合IDを1つずつ後ろへずらす(参照している列も揃えて動かす)。

    `id = id + 1`を1回で行うと、更新途中で隣の行とID(主キー、および
    match_rank_warning_acksのUNIQUE制約)がぶつかるため、いったん負の値へ
    退避してから正に戻す2段階で行う。
    """
    # Issue #522: 大会固有のテーブル(tournament_<大会ID>_...)もmatch_id列を持つものは揃えて動かす
    tournament_columns = tuple((table, "match_id") for table in tournament_db.tables_with_match_id(conn))
    for table, column in _MATCH_ID_COLUMNS + tournament_columns:
        conn.execute(f"UPDATE {table} SET {column} = -({column} + 1) WHERE {column} >= ?", (boundary,))
        conn.execute(f"UPDATE {table} SET {column} = -{column} WHERE {column} < 0")
    # 繰り下げで最大IDが採番済みの値を超えた場合に、次に自動採番されるIDとぶつからないよう合わせる
    conn.execute(
        "UPDATE sqlite_sequence SET seq = (SELECT MAX(id) FROM matches) "
        "WHERE name = 'matches' AND seq < (SELECT MAX(id) FROM matches)"
    )


def insert_manual_match(
    conn: sqlite3.Connection,
    entry: manual_match.ManualMatchEntry,
    current_session_id: Optional[int],
    before_commit: Optional[Callable[[int], Callable[[], None]]] = None,
) -> tuple[int, ManualMatchPlan]:
    """記録漏れ試合を1件追加し、追加した試合のIDと実際に適用した計画を返す(Issue #489)。

    1つのトランザクションの中で、以下をまとめて行う(途中で失敗したらすべて取り消す):

    1. 挿入位置以降の試合IDを1つずつ後ろへずらす(時系列はすべてid順で表現されているため、
       過去に遡って入れるには末尾に追加できない)。goals/vs_slot_ranks/
       match_rank_warning_acksの試合IDも揃えて動かす
    2. 空いた位置に試合を追加する。ランクを賭けた野良の試合(rank_staked=1・room_type='random')
       として扱い、試合前ランクは直前のランクを賭けた試合のrank_afterを引き継ぐ。
       rank_before_ocr/rank_after_ocrは自動検知していないためNULLのまま
    3. VS画面のランクが1人でも分かっていれば8人分をvs_slot_ranksへ保存する
       (不明の人はsave_vs_slot_ranksと同じくNULLの行にする。全員不明なら保存しない)
    4. 直後のランクを賭けた試合の試合前ランクを、追加した試合のrank_afterで書き換える
       (_force_overwrite_next_rank_beforeと同じ扱い。確定済みならWARNINGを出す)
    5. 過去の配信として末尾に追加する場合(試合終了時刻が今のセッションの起動時刻より前)は、
       そのセッションの開始時刻を書き換える(`manual_match.past_session_started_at`、Issue #491)

    昇格演出/降格ラベル(league_change_label_detected)は、帯番号の変化と同じ値を入れる。
    人間が配信アーカイブで確かめた変化であり、空のままだと`/health-check`のルールCが
    毎回「演出を検知していない」と警告してしまうため。

    `before_commit`を渡すと、試合IDをずらした場合に限り、コミット直前に
    `before_commit(挿入位置のID)`を呼ぶ。クリップファイルの名前の付け替え等、DBの外で
    揃えて動かす必要があるものに使う(db.pyはファイルシステムに依存しない方針のため、
    呼び出し元が渡す)。戻り値は取り消し用の関数で、コミットに失敗した場合に呼ぶ。

    書き込み直前に条件をもう一度確かめるため、`plan_manual_match_insert`と同じ
    ManualMatchErrorを送出することがある(確認画面を開いてから状況が変わった場合)。
    """
    if conn.in_transaction:
        conn.commit()
    # 検知ループ(別コネクション)の書き込みと交互にならないよう、最初から書き込みロックを取る
    conn.execute("BEGIN IMMEDIATE")
    undo: Optional[Callable[[], None]] = None
    try:
        plan = plan_manual_match_insert(conn, entry, current_session_id)
        boundary = plan.position.new_id
        if boundary is not None:
            _shift_match_ids(conn, boundary)

        now = now_jst().isoformat()
        cursor = conn.execute(
            "INSERT INTO matches "
            "(id, session_id, detected_at, result, rank_before, rank_after, league_changed, room_type, "
            "league_change_label_detected, rank_staked, player_shortage, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'random', ?, 1, ?, ?, ?)",
            (
                boundary,
                plan.position.session_id,
                entry.detected_at.isoformat(),
                entry.result,
                plan.rank_before,
                _round_rank(entry.rank_after),
                plan.league_changed,
                plan.league_changed,
                1 if entry.player_shortage else 0,
                now,
                now,
            ),
        )
        new_id = cursor.lastrowid

        if entry.has_vs_ranks:
            for side, slots in (("mine", entry.vs_mine), ("opponent", entry.vs_opponent)):
                for slot_index, slot in enumerate(slots):
                    conn.execute(
                        "INSERT INTO vs_slot_ranks "
                        "(match_id, side, slot_index, rank_tier, rank_tier_label, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (new_id, side, slot_index, slot.value, slot.label, now, now),
                    )

        next_staked_new_id = plan.next_staked_id + 1 if plan.next_staked_id is not None else None
        if next_staked_new_id is not None:
            conn.execute(
                "UPDATE matches SET rank_before = ?, updated_at = ? WHERE id = ?",
                (_round_rank(entry.rank_after), now, next_staked_new_id),
            )

        if plan.session_new_started_at is not None:
            conn.execute(
                "UPDATE sessions SET started_at = ?, updated_at = ? WHERE id = ?",
                (plan.session_new_started_at.isoformat(), now, plan.position.session_id),
            )

        if before_commit is not None and boundary is not None:
            undo = before_commit(boundary)
        conn.commit()
    except Exception:
        conn.rollback()
        if undo is not None:
            undo()
        raise

    logger.info(
        "記録漏れ試合を手動で追加しました: matches.id=%d session_id=%s detected_at=%s result=%s "
        "rank=%s->%s league_changed=%s player_shortage=%s vs_mine=%s vs_opponent=%s "
        "(試合IDを繰り下げた試合: %s)",
        new_id,
        plan.position.session_id,
        entry.detected_at.isoformat(),
        entry.result,
        plan.rank_before,
        entry.rank_after,
        plan.league_changed,
        entry.player_shortage,
        [(s.label, s.value) for s in entry.vs_mine] if entry.has_vs_ranks else None,
        [(s.label, s.value) for s in entry.vs_opponent] if entry.has_vs_ranks else None,
        f"{len(plan.shifted_match_ids)}件(旧id={plan.shifted_match_ids[0]}〜)" if plan.shifted_match_ids else "なし",
    )
    refresh_rank_after_estimate(conn, new_id)
    if plan.session_new_started_at is not None:
        logger.info(
            "過去の配信として追加したため、sessions.id=%s の開始時刻を書き換えました(%s->%s)",
            plan.position.session_id,
            plan.session_old_started_at.isoformat(),
            plan.session_new_started_at.isoformat(),
        )
    if next_staked_new_id is not None:
        logger.info(
            "matches.id=%d のrank_beforeを、追加した試合(id=%d)のrank_after(%s)で連動更新しました(%s->%s)",
            next_staked_new_id,
            new_id,
            entry.rank_after,
            plan.next_staked_old_rank_before,
            _round_rank(entry.rank_after),
        )
        refresh_rank_after_estimate(conn, next_staked_new_id)
        if plan.next_staked_rank_after is not None:
            logger.warning(
                "matches.id=%d は既にrank_afterが確定済み(%s)のままrank_beforeのみ連動更新したため、"
                "league_changedの判定基準が古いrank_beforeのままになっている可能性があります(要手動確認)",
                next_staked_new_id,
                plan.next_staked_rank_after,
            )
    return new_id, plan
