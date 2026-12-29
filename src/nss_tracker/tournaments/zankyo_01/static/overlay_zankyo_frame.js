/* 残響の配信画面の枠(Issue #566)。時計・今の対戦の試合ごとの記録・波紋の動き。
   HPの読み直しと表示はoverlay_zankyo_hp.jsが行い、結果を"zankyo-state"で受け取る。 */
(function () {
  var script = document.currentScript;
  var view = script.dataset.view;
  var maxMatches = Number(script.dataset.maxMatches);
  var rounds = document.getElementById("zf-rounds");
  var list = document.getElementById("zf-list");
  var waves = document.getElementById("zf-waves");
  var lastRounds = null;
  var WAVE_COUNT = 3;
  var WAVE_RADIUS = 2100;
  var WAVE_INTERVAL_MS = 260;

  function element(name, className, text) {
    var node = document.createElement(name);
    if (className) {
      node.className = className;
    }
    if (text !== undefined) {
      node.textContent = text;
    }
    return node;
  }

  function two(number) {
    return String(number).padStart(2, "0");
  }

  function tick() {
    var now = new Date();
    document.getElementById("zf-time").textContent = two(now.getHours()) + ":" + two(now.getMinutes());
    document.getElementById("zf-seconds").textContent = ":" + two(now.getSeconds());
    var day = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][now.getDay()];
    document.getElementById("zf-date").textContent = two(now.getMonth() + 1) + "/" + two(now.getDate()) + " " + day;
    window.setTimeout(tick, 1000 - now.getMilliseconds());
  }

  function scoreCell(name, round) {
    if (!round) {
      return element(name, "zf-empty", "–");
    }
    if (round.live) {
      return element(name, "zf-live", "試合中");
    }
    return element(name, "", round.score ? round.score[0] + " - " + round.score[1] : "–");
  }

  function matchRow(number, round) {
    var row = element("li");
    row.appendChild(element("small", "", number + "試合目"));
    row.appendChild(scoreCell("b", round));
    if (round && !round.live) {
      var hp = element("div", "zf-hp-row zf-number");
      hp.appendChild(element("span", "zf-mine", round.hp.mine));
      hp.appendChild(element("span", "zf-opponent", round.hp.opponent));
      row.appendChild(hp);
    }
    return row;
  }

  function betweenRow(number, round) {
    var row = element("tr");
    row.appendChild(element("td", "", number + "試合目"));
    row.appendChild(scoreCell("td", round));
    var items = element("td");
    ["mine", "opponent"].forEach(function (side) {
      if (round && round.items[side]) {
        items.appendChild(element("span", "zf-item zf-" + side, round.items[side]));
      }
    });
    row.appendChild(items);
    ["mine", "opponent"].forEach(function (side) {
      row.appendChild(element("td", "zf-number zf-" + side, round && !round.live ? round.hp[side] : ""));
    });
    return row;
  }

  function renderRounds(state) {
    var key = JSON.stringify([state.bout, state.rounds]);
    if (key === lastRounds) {
      return;
    }
    lastRounds = key;
    document.getElementById("zf-bout").textContent = "第" + state.bout + "対戦";
    list.textContent = "";
    var byNumber = {};
    var count = maxMatches;
    state.rounds.forEach(function (round) {
      byNumber[round.number] = round;
      count = Math.max(count, round.number);
    });
    for (var number = 1; number <= count; number += 1) {
      list.appendChild((view === "match" ? matchRow : betweenRow)(number, byNumber[number]));
    }
  }

  function applyColors(state) {
    // 自チームが赤の部屋では、記録の数字の色も入れ替える
    var page = document.querySelector(".zf-page");
    var colors = { blue: "#6db8f5", red: "#f58a8a" };
    page.style.setProperty("--mine", colors[state.sides.mine.color]);
    page.style.setProperty("--opponent", colors[state.sides.opponent.color]);
  }

  function ripple(color) {
    for (var i = 0; i < WAVE_COUNT; i += 1) {
      var circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
      circle.setAttribute("cx", waves.dataset.cx);
      circle.setAttribute("cy", waves.dataset.cy);
      circle.setAttribute("r", WAVE_RADIUS);
      circle.setAttribute("class", "zf-wave zf-wave-" + color);
      circle.style.animationDelay = i * WAVE_INTERVAL_MS + "ms";
      circle.addEventListener("animationend", function (event) { event.target.remove(); });
      waves.appendChild(circle);
    }
  }

  document.addEventListener("zankyo-state", function (event) {
    var state = event.detail.state;
    rounds.hidden = !state;
    if (!state) {
      return;
    }
    applyColors(state);
    renderRounds(state);
    if (view === "between" && !state.live && !state.winner) {
      document.getElementById("zo-center").textContent = "次は\n" + (state.sudden_death ? "サドンデス" : state.match + "試合目");
    }
    event.detail.damaged.forEach(function (side) { ripple(state.sides[side].color); });
  });

  tick();
})();
