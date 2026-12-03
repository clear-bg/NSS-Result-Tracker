// Issue #518: 大会のページで共通に使う動き(本番の日程の行の追加・削除、削除前の確認)
(function () {
  document.querySelectorAll("[data-add-day]").forEach(function (button) {
    var days = button.parentElement.querySelector("[data-days]");
    button.addEventListener("click", function () {
      var template = days.querySelector(".tn-day");
      var row = template.cloneNode(true);
      row.querySelector("input").value = "";
      days.appendChild(row);
      row.querySelector("input").focus();
    });
  });
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-remove-day]");
    if (!button) {
      return;
    }
    var row = button.closest(".tn-day");
    var days = row.parentElement;
    if (days.querySelectorAll(".tn-day").length > 1) {
      row.remove();
    } else {
      row.querySelector("input").value = "";
    }
  });
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (!window.confirm(form.dataset.confirm)) {
        event.preventDefault();
      }
    });
  });
})();
