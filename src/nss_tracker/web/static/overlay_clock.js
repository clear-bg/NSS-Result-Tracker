/* 普段の配信画面の時計(Issue #584)。 */
(function () {
  var DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

  function two(number) { return String(number).padStart(2, "0"); }
  function show(id, text) { document.getElementById(id).textContent = text; }

  function tick() {
    var now = new Date();
    show("hour", two(now.getHours()));
    show("minute", two(now.getMinutes()));
    show("sec", ":" + two(now.getSeconds()));
    show("date", two(now.getMonth() + 1) + "/" + two(now.getDate()) + " " + DAYS[now.getDay()]);
    // 次の秒の変わり目に合わせる。早く呼ばれて同じ秒を2回出さないよう20msだけ遅らせる
    window.setTimeout(tick, 1000 - now.getMilliseconds() + 20);
  }

  tick();
})();
