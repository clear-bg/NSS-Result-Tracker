/* 残響のHP表示(Issue #522)。値だけを書き換え、HPバーの動きはCSSのtransitionに任せる。 */
(function () {
  var script = document.currentScript;
  var widget = document.getElementById("zo-widget");
  var center = document.getElementById("zo-center");
  var previous = null;
  var loading = false;

  function tag(text, className) {
    var element = document.createElement("span");
    element.className = "zo-tag " + (className || "");
    element.textContent = text;
    return element;
  }

  function showChange(side, change) {
    var pop = side.querySelector(".zo-pop");
    pop.className = "zo-pop";
    pop.textContent = change > 0 ? "+" + change : String(change);
    void pop.offsetWidth; // 続けて変わったときも、アニメーションを最初から出す
    pop.classList.add(change > 0 ? "zo-heal" : "zo-damage", "zo-show");
  }

  function centerText(state) {
    if (state.winner) {
      return state.sides[state.winner].name + "\nの勝ち";
    }
    if (state.sudden_death) {
      return state.match + "試合目\nサドンデス";
    }
    return state.match + "試合目\n/ " + state.max_matches;
  }

  // 配信の枠(overlay_zankyo_frame.js、Issue #566)に、読み直した内容とHPが減った側を伝える
  function notify(state, damaged) {
    document.dispatchEvent(new CustomEvent("zankyo-state", { detail: { state: state, damaged: damaged } }));
  }

  function render(state) {
    widget.hidden = !state;
    if (!state) {
      previous = null;
      notify(null, []);
      return;
    }
    // 部屋・対戦が変わったときのHPの戻りは、増減として出さない
    var comparable = previous && previous.room_id === state.room_id && previous.bout === state.bout;
    var damaged = [];
    ["mine", "opponent"].forEach(function (key) {
      var data = state.sides[key];
      var side = document.getElementById("zo-" + key);
      side.className = "zo-side zo-" + key + " zo-" + data.color;
      side.querySelector(".zo-name").textContent = data.name;
      side.querySelector(".zo-value").textContent = data.hp;
      var width = Math.min(100, data.hp) + "%";
      side.querySelector(".zo-fill").style.width = width;
      side.querySelector(".zo-lag").style.width = width;
      var tags = side.querySelector(".zo-tags");
      tags.textContent = "";
      if (data.item_label) {
        tags.appendChild(tag(data.item_label, "zo-tag-" + data.item));
      }
      if (data.reduced) {
        tags.appendChild(tag("被ダメージ20%減"));
      }
      if (comparable && previous.sides[key].hp !== data.hp) {
        showChange(side, data.hp - previous.sides[key].hp);
        if (data.hp < previous.sides[key].hp) {
          damaged.push(key);
        }
      }
    });
    center.textContent = centerText(state);
    previous = state;
    notify(state, damaged);
  }

  function poll() {
    if (loading) {
      return;
    }
    loading = true;
    fetch(script.dataset.url, { cache: "no-store" })
      .then(function (response) {
        if (!response.ok) {
          throw new Error(String(response.status));
        }
        return response.json();
      })
      .then(function (result) { render(result.state); })
      .catch(function () { /* アプリの再起動中など。表示はそのまま残す */ })
      .finally(function () { loading = false; });
  }

  poll();
  window.setInterval(poll, Number(script.dataset.intervalMs));
})();
