/* アリーナの配信画面の枠(Issue #571、見た目はIssue #578)。時計と、/api/arena/overlayの内容の表示。 */
(function () {
  var script = document.currentScript;
  var interval = Number(script.dataset.intervalMs);
  var byId = function (id) { return document.getElementById(id); };
  var numbers = byId("af-numbers").querySelectorAll("td");
  var cells = byId("af-cells").querySelectorAll("td");
  var rows = Array.prototype.slice.call(byId("af-standings").rows, 1);
  var MARKS = { win: "○", lose: "●", unknown: "–" };
  var DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  var BAR_WIDTH = 128; // 一番勝っている人の棒の長さ(px)

  function two(number) { return String(number).padStart(2, "0"); }
  function orDash(value) { return value === null || value === undefined ? "–" : value; }

  function tick() {
    var now = new Date();
    byId("af-hour").textContent = two(now.getHours());
    byId("af-minute").textContent = two(now.getMinutes());
    byId("af-second").textContent = ":" + two(now.getSeconds());
    byId("af-date").textContent = two(now.getMonth() + 1) + "/" + two(now.getDate()) + " " + DAYS[now.getDay()];
    window.setTimeout(tick, 1000 - now.getMilliseconds());
  }

  function show(state) {
    byId("af-state").hidden = !state;
    if (!state) return;
    // 自分が誰か分からない間・まだ1試合も決まっていない間は「–」にする
    byId("af-rank").textContent = orDash(state.rank);
    byId("af-wins").textContent = orDash(state.wins);
    byId("af-losses").textContent = orDash(state.losses);
    byId("af-round").dataset.finished = String(state.current === null);
    byId("af-current").textContent = state.current === null ? "" : state.current;
    state.cells.forEach(function (cell, index) {
      numbers[index].dataset.current = String(cell === "current");
      cells[index].dataset.state = cell;
      cells[index].textContent = MARKS[cell] || "";
    });
    var top = state.standings.length ? state.standings[0].wins : 0;
    rows.forEach(function (row, index) {
      var standing = state.standings[index] || {};
      row.dataset.own = String(Boolean(standing.own));
      row.cells[0].textContent = orDash(standing.rank);
      row.querySelector("i").style.width = (top ? Math.round(BAR_WIDTH * standing.wins / top) : 0) + "px";
      row.querySelector("span").textContent = orDash(standing.wins);
    });
  }

  function refresh() {
    fetch(script.dataset.url)
      .then(function (response) { return response.ok ? response.json() : Promise.reject(response.status); })
      .then(function (data) { show(data.state); })
      .catch(function () {}) // アプリを止めている間は最後の表示のままにする
      .then(function () { window.setTimeout(refresh, interval); });
  }

  tick();
  refresh();
})();
