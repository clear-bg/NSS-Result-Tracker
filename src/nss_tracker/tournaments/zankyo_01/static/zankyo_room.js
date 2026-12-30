/* 残響のHPページ(Issue #522)。試合の進行で変わる部分を一定間隔で読み直して差し替える。
   入力の途中(選んだがまだ保存していない・選択欄を開いている)の間は差し替えない。 */
(function () {
  var body = document.getElementById("zk-body");
  var message = document.getElementById("zk-message");
  var base = body.dataset.base;
  var lastHtml = null;
  var dirty = false;
  var sending = false;
  var requestNo = 0;

  function showMessage(text, ok) {
    message.textContent = text;
    message.classList.toggle("zk-ok", Boolean(ok));
    message.hidden = !text;
  }

  function isEditing() {
    var active = document.activeElement;
    return dirty || sending || Boolean(active && active.tagName === "SELECT" && body.contains(active));
  }

  function replaceBody(html) {
    var open = Array.from(body.querySelectorAll("details[open]")).map(function (d) { return d.id; });
    body.innerHTML = html;
    open.forEach(function (id) {
      var details = document.getElementById(id);
      if (details) {
        details.open = true;
      }
    });
    lastHtml = html;
    dirty = false;
  }

  function refresh(force) {
    var no = ++requestNo;
    return fetch(base + "/body", { cache: "no-store" })
      .then(function (response) {
        if (!response.ok) {
          throw new Error(String(response.status));
        }
        return response.text();
      })
      .then(function (html) {
        // 後から始めた読み直しがあれば、古い結果は捨てる
        if (no !== requestNo || (!force && isEditing())) {
          return;
        }
        if (html !== lastHtml) {
          replaceBody(html);
        }
      });
  }

  function send(form) {
    sending = true;
    showMessage("");
    fetch(base + "/" + form.dataset.action, { method: "POST", body: new URLSearchParams(new FormData(form)) })
      .then(function (response) {
        return response.json().then(function (result) {
          if (!response.ok) {
            throw new Error(result.error || result.detail || "保存できませんでした。");
          }
        });
      })
      .then(function () {
        if (document.activeElement) {
          document.activeElement.blur();
        }
        showMessage(form.dataset.done || "保存しました。", true);
        return refresh(true);
      })
      .catch(function (error) {
        showMessage(error.message);
        if (form.hasAttribute("data-autosave")) {
          // 選んだ値が保存されたように見えないよう、今の内容に戻す
          return refresh(true).catch(function () {});
        }
      })
      .finally(function () { sending = false; });
  }

  body.addEventListener("change", function (event) {
    var form = event.target.closest("form");
    if (form && form.hasAttribute("data-autosave")) {
      send(form);
    } else {
      dirty = true;
    }
  });

  body.addEventListener("submit", function (event) {
    event.preventDefault();
    var form = event.target;
    if (sending || (form.dataset.confirm && !window.confirm(form.dataset.confirm))) {
      return;
    }
    send(form);
  });

  window.setInterval(function () {
    if (!isEditing()) {
      refresh(false).catch(function () { /* アプリの終了中など。次の読み直しに任せる */ });
    }
  }, Number(body.dataset.intervalMs));
})();
