/* 残響の配信画面の枠(Issue #566、見た目はIssue #582)。時計と、/api/tournaments/zankyo_01/frameの
   内容の表示。部屋の区分(state.kind)で練習用と本番用を切り替える。 */
(function () {
  var config = JSON.parse(document.getElementById("zf-config").textContent);
  var byId = function (id) { return document.getElementById(id); };
  var SIDES = ["mine", "opponent"];
  var COLORS = { blue: "#0071dc", red: "#d22b2b" };
  var DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  var COLUMNS = 10; // 練習の表の、1段に並べる試合数
  var lastText = null;

  function element(name, className, content) {
    var node = document.createElement(name);
    if (className) node.className = className;
    [].concat(content === undefined || content === null ? [] : content).forEach(function (child) {
      node.append(child); // 文字はそのまま文字として入る(HTMLとして解釈しない)
    });
    return node;
  }

  /* 長い名前は横に縮めて収める。幅を測るため、画面に出してからfitAll()で縮める */
  function fitted(text, width) {
    var node = element("span", "zf-fit", text);
    node.dataset.width = width;
    return node;
  }
  function fitAll() {
    document.querySelectorAll(".zf-fit").forEach(function (node) {
      node.style.transform = node.style.margin = "";
      var max = Number(node.dataset.width);
      var width = node.offsetWidth;
      if (width > max) {
        node.style.transform = "scaleX(" + max / width + ")";
        node.style.margin = "0 " + (max - width) / 2 + "px";
      }
    });
  }

  function two(number) { return String(number).padStart(2, "0"); }
  function pair(values) { return values ? values[0] + " - " + values[1] : "–"; }

  function tick() {
    var now = new Date();
    byId("zf-time").textContent = two(now.getHours()) + ":" + two(now.getMinutes());
    byId("zf-seconds").textContent = ":" + two(now.getSeconds());
    byId("zf-date").textContent = two(now.getMonth() + 1) + "/" + two(now.getDate()) + " " + DAYS[now.getDay()];
    window.setTimeout(tick, 1000 - now.getMilliseconds());
  }

  // --- 練習 -----------------------------------------------------------------

  /* 試合番号・スコア・ダメージの3行。cellsは{number, match, now}の並び(試合の無い列はnull) */
  function matchRows(cells) {
    function row(title, numberRow, text) {
      return element("tr", "", [element("th", "", title)].concat(cells.map(function (cell) {
        if (!cell) return element("td", "zf-none");
        var lost = cell.match && cell.match.result === "lose";
        var className = cell.now ? "zf-now" : numberRow ? "zf-head" : lost ? "zf-lose" : "";
        return element("td", className, numberRow ? cell.number : cell.match ? text(cell.match) : "");
      })));
    }
    return [
      row("試合", true),
      row("スコア", false, function (match) { return pair(match.score); }),
      row("ダメージ", false, function (match) { return pair(match.damage); })
    ];
  }

  function showRecent(practice) {
    var first = Math.max(1, practice.current - COLUMNS + 1);
    var cells = [];
    for (var number = first; number < first + COLUMNS; number += 1) {
      cells.push({ number: number, match: practice.matches[number - 1], now: number === practice.current });
    }
    byId("zf-recent").replaceChildren.apply(byId("zf-recent"), matchRows(cells));
  }

  /* 全試合の表。10試合ごとに折り返し、段が増えたら行を低くして収める */
  function showAll(practice) {
    var blocks = Math.ceil(practice.matches.length / COLUMNS);
    var height = Math.min(84, Math.floor((800 - blocks * 26) / blocks / 3));
    var nodes = [element("div", "zf-all-title", "全" + practice.matches.length + "試合の結果")];
    for (var block = 0; block < blocks; block += 1) {
      var cells = [];
      for (var i = block * COLUMNS; i < (block + 1) * COLUMNS; i += 1) {
        cells.push(practice.matches[i] ? { number: i + 1, match: practice.matches[i] } : null);
      }
      var table = element("table", "zf-table", matchRows(cells));
      table.style.fontSize = Math.min(36, height - 6) + "px";
      Array.from(table.rows).forEach(function (row) { row.style.height = height + "px"; });
      nodes.push(table);
    }
    byId("zf-all").replaceChildren.apply(byId("zf-all"), nodes);
  }

  function showPractice(practice) {
    var rowCount = 0;
    SIDES.forEach(function (side) {
      var damage = practice.damage[side];
      var rows = damage.players.map(function (player) { return [player.name, player.damage]; });
      rows.push([side === "mine" ? "相手のOG" : "自チームのOG", damage.own_goal]);
      rowCount += rows.length;
      byId("zf-damage-" + side).textContent = damage.total;
      var table = byId("zf-players-" + side);
      table.replaceChildren.apply(table, rows.map(function (row) {
        return element("tr", "", [element("td", "", fitted(row[0], 160)), element("td", "", row[1])]);
      }));
    });
    byId("zf-damages").classList.toggle("zf-many", rowCount > 10);
    byId("zf-page").classList.toggle("zf-ended", practice.ended);
    byId("zf-all").hidden = !practice.ended;
    if (practice.ended) showAll(practice); else showRecent(practice);
    byId("zf-count").textContent = practice.ended ? practice.matches.length : practice.current;
    byId("zf-count-unit").textContent = practice.ended ? "試合" : "試合目";
    ["win", "lose", "draw"].forEach(function (result) { byId("zf-" + result).textContent = practice.record[result]; });
  }

  // --- 本番 -----------------------------------------------------------------

  /* アイテムの画像。手元に画像が無ければ名前を文字で出す */
  function itemMark(item, small) {
    var info = config.items[item];
    if (!info.image) return element(small ? "small" : "span", "", info.label);
    var image = element("img");
    image.src = info.image;
    image.alt = info.label;
    return image;
  }

  function showRound(state) {
    var round = byId("zf-round");
    var sudden = state.sudden_death && !state.winner;
    round.classList.toggle("zf-sudden", sudden);
    if (state.winner) {
      var name = element("span", "zf-" + state.winner, fitted(state.sides[state.winner].name, 272));
      round.replaceChildren(
        element("span", "zf-why", state.win_reason),
        element("span", "zf-won", [name, element("br"), "の勝ち"])
      );
      return;
    }
    round.replaceChildren(element("b", "", state.match), " 試合目");
    if (sudden) round.append(element("span", "zf-why", ["サドンデス", element("br"), "先に得点した方の勝ち"]));
  }

  function showRounds(state) {
    var table = byId("zf-rounds");
    var byNumber = {};
    state.rounds.forEach(function (round) { byNumber[round.number] = round; });
    var last = Math.max(config.maxMatches, state.match);
    var rows = [element("tr", "", [element("th"), element("th", "", "スコア"), element("th", "", "残りHP")])];
    rows[0].lastChild.colSpan = 2;
    // サドンデスは1試合だけの想定だが、さらに続いた場合は最後の6試合を出す
    for (var number = Math.max(1, last - config.maxMatches); number <= last; number += 1) {
      var round = byNumber[number];
      var now = !state.winner && number === state.match;
      var nowClass = now ? "zf-now" : "";
      var cells = [
        element("td", nowClass || "zf-head", number),
        element("td", nowClass + (round && round.live ? " zf-small" : ""), round && (round.live ? "試合中" : pair(round.score)))
      ];
      if (number > config.maxMatches) {
        cells.push(element("td", nowClass + " zf-small", "サドンデス"));
        cells[2].colSpan = 2;
      } else {
        SIDES.forEach(function (side) {
          var content = round ? [round.hp[side]] : [];
          if (round && round.items[side]) content.push(itemMark(round.items[side], true));
          cells.push(element("td", nowClass || "zf-" + side, content));
        });
      }
      rows.push(element("tr", "", cells));
    }
    table.classList.toggle("zf-six", last > config.maxMatches);
    table.replaceChildren.apply(table, rows);
  }

  function showSide(state, side) {
    var data = state.sides[side];
    var node = byId("zf-side-" + side);
    var used = state.used[side];
    var slot = node.querySelector(".zf-slot");
    var label = data.item || used ? config.items[data.item || used].label : "";
    node.querySelector(".zf-name").replaceChildren(fitted(data.name, 416));
    node.querySelector("b").textContent = data.hp;
    var width = Math.min(100, data.hp / config.initialHp * 100) + "%";
    node.querySelectorAll(".zf-hp i").forEach(function (bar) { bar.style.width = width; });
    slot.className = "zf-slot" + (data.item ? " zf-using" : used ? " zf-used" : "");
    slot.replaceChildren(label ? itemMark(data.item || used) : "アイテム\n使用前");
    // 試合の合間に入れたアイテムは、次の試合で使うもの
    node.querySelector(".zf-item").textContent =
      data.item ? (state.live ? label + "を使用中" : "次の試合で" + label + "を使用") : used ? label + "を使用済み" : "";
  }

  // --- 読み直し ---------------------------------------------------------------

  function show(state) {
    byId("zf-practice").hidden = !(state && state.practice);
    byId("zf-main").hidden = !state || Boolean(state.practice);
    if (!state) return;
    var style = byId("zf-page").style;
    SIDES.forEach(function (side) { style.setProperty("--" + side, COLORS[state.sides[side].color]); });
    if (state.practice) {
      showPractice(state.practice);
    } else {
      showRound(state);
      showRounds(state);
      SIDES.forEach(function (side) { showSide(state, side); });
    }
    fitAll();
  }

  function refresh() {
    fetch(config.url, { cache: "no-store" })
      .then(function (response) { return response.ok ? response.text() : Promise.reject(response.status); })
      .then(function (text) {
        if (text === lastText) return;
        show(JSON.parse(text).state);
        lastText = text;
      })
      .catch(function () {}) // アプリを止めている間は最後の表示のままにする
      .then(function () { window.setTimeout(refresh, config.intervalMs); });
  }

  tick();
  refresh();
  // 文字の幅はフォントを読み込むと変わる
  document.fonts.addEventListener("loadingdone", fitAll);
})();
