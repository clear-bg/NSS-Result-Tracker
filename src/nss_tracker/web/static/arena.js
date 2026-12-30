// Issue #554: アリーナの集計ページ(/arena)と詳細ページ(/arena/sessions/N)の動き。
// - ラウンドごとの勝利チームのボタン(- → Blue → Org → -)と、表の勝ち印・Win・Rankの出し直し
// - 入力途中の内容をlocalStorageに残す(ページを閉じても14ラウンド分の入力が消えないように)
// - 表を画像としてコピー・保存する(元のアプリと同じく2倍の解像度)
// 勝数・順位の決め方はサーバー側(arena/core.py)と同じ。保存時はサーバーが計算し直す
(function () {
  "use strict";

  var table = document.getElementById("arena-table");
  if (!table) return;
  var form = document.getElementById("arena-form");
  var statusEl = document.getElementById("arena-status");
  var rows = Array.prototype.slice.call(table.querySelectorAll(".arena-row[data-slot]"));
  var DRAFT_KEY = "nss-arena-draft";
  var TEAM_LABELS = { 0: "-", 1: "Blue", 2: "Org" };

  function setStatus(text) {
    if (statusEl) statusEl.textContent = text;
  }

  function rowName(row) {
    var input = row.querySelector(".arena-name-input");
    if (input) return input.value.trim();
    return row.querySelector(".arena-name-text").textContent.trim();
  }

  // ===== 入力ページ =====
  if (form) {
    var buttons = Array.prototype.slice.call(form.querySelectorAll(".arena-round-btn"));
    var nameInputs = Array.prototype.slice.call(form.querySelectorAll(".arena-name-input"));
    var saveButton = document.getElementById("arena-save");
    var unknownEl = document.getElementById("arena-unknown");
    var knownNames = JSON.parse(document.getElementById("arena-known-names").textContent);
    // 保存した直後は、内容を変えるまで保存ボタンを押せないようにする(二重に保存しないため)
    var locked = form.dataset.justSaved === "true";
    var lastFocused = null;

    var nameKey = function (text) {
      return text.normalize("NFKC").trim().toLowerCase();
    };

    var winners = function () {
      return buttons.map(function (button) {
        return Number(button.dataset.winner) || 0;
      });
    };

    var setWinner = function (button, winner) {
      button.dataset.winner = String(winner);
      button.querySelector(".arena-round-btn-team").textContent = TEAM_LABELS[winner];
      form.elements["winner_" + button.dataset.round].value = String(winner);
    };

    var recalculate = function () {
      var current = winners();
      var wins = rows.map(function (row) {
        var count = 0;
        Array.prototype.forEach.call(row.querySelectorAll(".arena-cell"), function (cell, index) {
          var won = current[index] !== 0 && Number(cell.dataset.team) === current[index];
          cell.textContent = won ? "1" : "";
          if (won) count += 1;
        });
        return count;
      });
      rows.forEach(function (row, index) {
        row.querySelector(".arena-win > div").textContent = String(wins[index]);
        // 同じ勝数は同じ順位(自分より勝数の多い人の数 + 1)
        var rank = wins.filter(function (other) { return other > wins[index]; }).length + 1;
        row.querySelector(".arena-rank").textContent = String(rank);
      });
      var complete = current.every(function (winner) { return winner !== 0; });
      saveButton.disabled = locked || !complete;
    };

    var checkNames = function () {
      var unknown = [];
      nameInputs.forEach(function (input) {
        var name = input.value.trim();
        var isUnknown = name !== "" && knownNames.indexOf(nameKey(name)) === -1;
        input.classList.toggle("arena-name-unknown", isUnknown);
        if (isUnknown) unknown.push(name);
      });
      unknownEl.hidden = unknown.length === 0;
      unknownEl.textContent = unknown.length ? "プレイヤーDBに無い名前: " + unknown.join("、") : "";
    };

    // Issue #569: アリーナの部屋の途中のセッションは、localStorageではなくDBに残す。
    // 送信中に変わった分は、終わってから最新の内容をまとめて1回送る(順番が前後しないように)
    var roomId = form.dataset.room;
    var sending = false, pending = false;
    var sendRoomDraft = function () {
      if (sending) { pending = true; return; }
      sending = true;
      var body = new URLSearchParams();
      winners().forEach(function (winner, index) { body.set("winner_" + (index + 1), String(winner)); });
      body.set("held_at", document.getElementById("arena-held-at").value);
      body.set("memo", document.getElementById("arena-memo").value);
      fetch("/arena/rooms/" + roomId + "/draft", { method: "POST", body: body, keepalive: true }).then(
        function (response) { setStatus(response.ok ? "" : "入力した内容を残せませんでした(ページを読み込み直してください)"); },
        function () { setStatus("入力した内容を残せませんでした(システムが動いているか確認してください)"); }
      ).then(function () {
        sending = false;
        if (pending) { pending = false; sendRoomDraft(); }
      });
    };

    var saveDraft = function () {
      if (roomId) { sendRoomDraft(); return; }
      try {
        localStorage.setItem(DRAFT_KEY, JSON.stringify({
          names: nameInputs.map(function (input) { return input.value; }),
          winners: winners(),
          memo: document.getElementById("arena-memo").value,
        }));
      } catch (error) { /* localStorageが使えない環境では残さないだけ */ }
    };

    var changed = function () {
      locked = false;
      recalculate();
      checkNames();
      saveDraft();
    };

    // サーバーが内容を出していないとき(普通に開いたとき)だけ、入力途中の内容を戻す。
    // 保存直後は下書きを消す(保存した内容が次のセッションの下書きとして残らないように)
    try {
      if (form.dataset.justSaved === "true" && form.dataset.keepDraft !== "true") {
        localStorage.removeItem(DRAFT_KEY);
      } else if (form.dataset.fromServer !== "true") {
        var draft = JSON.parse(localStorage.getItem(DRAFT_KEY) || "null");
        if (draft) {
          nameInputs.forEach(function (input, index) { input.value = (draft.names || [])[index] || ""; });
          buttons.forEach(function (button, index) { setWinner(button, (draft.winners || [])[index] || 0); });
          document.getElementById("arena-memo").value = draft.memo || "";
        }
      }
    } catch (error) { /* 壊れた下書きは無視する */ }

    buttons.forEach(function (button) {
      setWinner(button, Number(button.dataset.winner) || 0);
      button.addEventListener("click", function () {
        setWinner(button, ((Number(button.dataset.winner) || 0) + 1) % 3);
        changed();
      });
    });

    document.getElementById("arena-reset").addEventListener("click", function () {
      buttons.forEach(function (button) { setWinner(button, 0); });
      changed();
    });

    nameInputs.forEach(function (input) {
      input.addEventListener("focus", function () { lastFocused = input; });
      input.addEventListener("input", changed);
      // EnterとEscapeは入力を終えるだけ(Enterでフォームを送信しない)
      input.addEventListener("keydown", function (event) {
        if (event.key === "Enter" || event.key === "Escape") {
          event.preventDefault();
          input.blur();
        }
      });
    });
    document.getElementById("arena-memo").addEventListener("input", saveDraft);
    if (roomId) document.getElementById("arena-held-at").addEventListener("change", saveDraft);
    document.getElementById("arena-memo").addEventListener("keydown", function (event) {
      if (event.key === "Enter") event.preventDefault();
    });

    // F2: 直前に触っていた名前の欄(無ければ最初の欄)へ戻る
    document.addEventListener("keydown", function (event) {
      if (event.key !== "F2") return;
      event.preventDefault();
      var target = lastFocused || nameInputs[0];
      target.focus();
      target.setSelectionRange(target.value.length, target.value.length);
    });

    form.addEventListener("submit", function (event) {
      var season = document.getElementById("arena-season").selectedOptions[0];
      var heldAt = document.getElementById("arena-held-at").value;
      if (season && heldAt && heldAt.slice(0, 10) < season.dataset.start) {
        var message = "開催日時がシーズン「" + season.textContent.trim() + "」の開始日より前です。\nこのまま保存しますか?";
        if (!window.confirm(message)) event.preventDefault();
      }
    });

    recalculate();
    checkNames();
  }

  Array.prototype.forEach.call(document.querySelectorAll(".arena-delete-form"), function (deleteForm) {
    deleteForm.addEventListener("submit", function (event) {
      var message = deleteForm.dataset.message || deleteForm.dataset.label + " のセッションを削除しますか?\n(元に戻せません。レートも計算し直されます)";
      if (!window.confirm(message)) event.preventDefault();
    });
  });

  // ===== 表を画像にする =====
  // 画面の表(arena.css)と同じ寸法・色でcanvasに描く。画面の白い枠の内側(表のまわりに
  // 縦横10pxの余白)を、元のアプリと同じく2倍の解像度で出す
  var FONT = 'Inter, "Segoe UI", "Yu Gothic UI", "Meiryo", sans-serif';
  var PAD_X = 10, PAD_Y = 10, NAME_W = 100, CELL_W = 40, CELL_H = 28, LINE = "#555555";

  function renderCanvas() {
    var rounds = rows[0].querySelectorAll(".arena-cell").length;
    var tableW = 3 + NAME_W + CELL_W * (rounds + 2) + 2;
    var tableH = 3 + CELL_H * (rows.length + 1) + 2;
    var scale = 2;
    var canvas = document.createElement("canvas");
    canvas.width = (tableW + PAD_X * 2) * scale;
    canvas.height = (tableH + PAD_Y * 2) * scale;
    var ctx = canvas.getContext("2d");
    ctx.scale(scale, scale);
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, tableW + PAD_X * 2, tableH + PAD_Y * 2);
    // 外枠(左・上3px、右・下2px)
    ctx.fillStyle = "#808080";
    ctx.fillRect(PAD_X, PAD_Y, tableW, tableH);
    var left = PAD_X + 3, top = PAD_Y + 3;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";

    // セル1つ。右・下に1pxの線、extraで内側のもう1本(二重線)を引く
    function cell(x, y, w, background, text, size, color, extra) {
      ctx.fillStyle = background;
      ctx.fillRect(x, y, w, CELL_H);
      ctx.fillStyle = LINE;
      ctx.fillRect(x + w - 1, y, 1, CELL_H);
      ctx.fillRect(x, y + CELL_H - 1, w, 1);
      if (extra.bottom) ctx.fillRect(x, y + CELL_H - 3, w - 1, 1);
      if (extra.right) ctx.fillRect(x + w - 3, y, 1, CELL_H - 1);
      if (extra.left) ctx.fillRect(x + 1, y, 1, CELL_H - 1);
      if (text) {
        ctx.fillStyle = color;
        ctx.font = "500 " + size + "px " + FONT;
        ctx.fillText(text, x + w / 2, y + CELL_H / 2 + 0.5, w - 6);
      }
    }

    var x = left;
    cell(x, top, NAME_W, "#bbbbbb", "Player", 12, "#333333", { bottom: true, right: true });
    x += NAME_W;
    for (var round = 1; round <= rounds; round++) {
      cell(x, top, CELL_W, "#bbbbbb", "R" + round, 11, "#555555", { bottom: true });
      x += CELL_W;
    }
    cell(x, top, CELL_W, "#bbbbbb", "Win", 12, "#2E7D32", { bottom: true, left: true });
    cell(x + CELL_W, top, CELL_W, "#bbbbbb", "Rank", 12, "#2E7D32", { bottom: true });

    rows.forEach(function (row, index) {
      var y = top + CELL_H * (index + 1);
      var cx = left;
      cell(cx, y, NAME_W, "#dbdbdb", rowName(row), 14, "#333333", { right: true });
      cx += NAME_W;
      Array.prototype.forEach.call(row.querySelectorAll(".arena-cell"), function (element) {
        var background = element.dataset.team === "1" ? "#9BC2E6" : "#F8CBAD";
        cell(cx, y, CELL_W, background, element.textContent.trim(), 14, "#000000", {});
        cx += CELL_W;
      });
      cell(cx, y, CELL_W, "#C6E0B4", row.querySelector(".arena-win").textContent.trim(), 14, "#333333", { left: true });
      cell(cx + CELL_W, y, CELL_W, "#C6E0B4", row.querySelector(".arena-rank").textContent.trim(), 14, "#333333", {});
    });
    return canvas;
  }

  // 同梱したInter(arena.cssの@font-face)を読み込み終えてから描く。読み込めなくても
  // PCに入っている文字で描く
  function renderBlob() {
    var loaded = document.fonts && document.fonts.load ? document.fonts.load('500 14px "Inter"') : Promise.resolve();
    var draw = function () {
      return new Promise(function (resolve) { renderCanvas().toBlob(resolve, "image/png"); });
    };
    return loaded.then(draw, draw);
  }

  var copyButton = document.getElementById("arena-copy");
  if (copyButton) {
    copyButton.addEventListener("click", function () {
      if (!navigator.clipboard || !window.ClipboardItem) {
        setStatus("このブラウザでは画像をコピーできません(「画像として保存」を使ってください)");
        return;
      }
      // Safari等でも動くよう、ClipboardItemにはPromiseのまま渡す
      navigator.clipboard.write([new ClipboardItem({ "image/png": renderBlob() })]).then(
        function () { setStatus("クリップボードにコピーしました"); },
        function () { setStatus("コピーに失敗しました"); }
      );
    });
  }

  var downloadButton = document.getElementById("arena-download");
  if (downloadButton) {
    downloadButton.addEventListener("click", function () {
      var name = downloadButton.dataset.filename;
      if (name === "ArenaTable") {
        // 元と同じ名前の付け方(ArenaTable_yyyyMMdd_HHmm.png)。入力ページでは今の時刻
        var now = new Date();
        var pad = function (value) { return String(value).padStart(2, "0"); };
        name += "_" + now.getFullYear() + pad(now.getMonth() + 1) + pad(now.getDate()) + "_" + pad(now.getHours()) + pad(now.getMinutes());
      }
      renderBlob().then(function (blob) {
        var link = document.createElement("a");
        link.href = URL.createObjectURL(blob);
        link.download = name + ".png";
        link.click();
        setTimeout(function () { URL.revokeObjectURL(link.href); }, 1000);
        setStatus("画像を保存しました");
      });
    });
  }
})();
