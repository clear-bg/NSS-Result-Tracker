/* アリーナの配信画面の枠(Issue #571)。時計と、/api/arena/overlayの内容の表示。 */
(function () {
  var script = document.currentScript;
  var interval = Number(script.dataset.intervalMs);
  var byId = function (id) { return document.getElementById(id); };
  var cells = byId("af-cells").children;
  var LABELS = { win: "勝", lose: "負", unknown: "–" };

  function two(number) { return String(number).padStart(2, "0"); }

  function tick() {
    var now = new Date();
    byId("af-clock").textContent = two(now.getHours()) + ":" + two(now.getMinutes());
    window.setTimeout(tick, 1000 - now.getMilliseconds());
  }

  function show(state) {
    byId("af-round").hidden = byId("af-cells").hidden = !state;
    byId("af-total").hidden = !state || state.wins === null; // 自分が誰か分からない間は数を出さない
    if (!state) return;
    byId("af-round").dataset.finished = String(state.current === null);
    byId("af-current").textContent = state.current === null ? "" : state.current;
    byId("af-wins").textContent = state.wins;
    byId("af-losses").textContent = state.losses;
    state.cells.forEach(function (cell, index) {
      cells[index].dataset.state = cell;
      cells[index].textContent = LABELS[cell] || index + 1;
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
