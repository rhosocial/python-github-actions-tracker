/* src/rhosocial/github_actions_tracker/adapters/web/static/repo_list.js
 *
 * What this application adds to the framework's delegated page script: the
 * repository list on a management window.
 *
 * The shared script answers in place and dispatches `delegated:settled` with
 * the sentence it showed. This file listens -- it does not submit, decide or
 * repeat the message -- and then:
 *
 *   - writes the answer to the line above the list, which survives the redraw;
 *   - drops the rows the server no longer reports;
 *   - re-reads this same URL and swaps the region, because a newly registered
 *     repository needs the row only the server can render.
 *
 * No navigation, no reload, and the window stays on screen.
 */
(function () {
  "use strict";

  var REGION = "[data-repo-region]";
  var ITEM = "[data-repo-item]";
  var EMPTY = "[data-repo-empty]";

  function region() {
    return document.querySelector(REGION);
  }

  function syncEmpty(target) {
    var empty = target.querySelector(EMPTY);
    if (!empty) { return; }
    empty.hidden = target.querySelectorAll(ITEM).length > 0;
  }

  function dropStaleRows(target, names) {
    Array.prototype.forEach.call(target.querySelectorAll(ITEM), function (item) {
      if (names.indexOf(item.getAttribute("data-repo-name")) === -1) { item.remove(); }
    });
    syncEmpty(target);
  }

  function refresh(form, names) {
    var target = region();
    if (!target) { return; }
    if (names) { dropStaleRows(target, names); }
    fetch(form.getAttribute("action"), {
      method: "GET",
      credentials: "same-origin",
      headers: {"Accept": "text/html"}
    }).then(function (response) {
      return response.ok ? response.text() : null;
    }).then(function (html) {
      if (!html) { return; }
      var fresh = new DOMParser().parseFromString(html, "text/html")
        .querySelector(REGION);
      if (!fresh) { return; }
      target.innerHTML = fresh.innerHTML;
    }).catch(function () {
      /* The answer already reported the operation; the list keeps the rows the
       * server still reports rather than inventing any. */
    });
  }

  document.addEventListener("delegated:settled", function (event) {
    var detail = event.detail || {};
    var slot = document.querySelector("[data-repo-status]");
    if (slot) {
      slot.textContent = detail.message || "";
      if (detail.kind) {
        slot.setAttribute("data-kind", detail.kind);
      } else {
        slot.removeAttribute("data-kind");
      }
      slot.hidden = !detail.message;
    }
    if (detail.state === "completed" && detail.answer && detail.answer.repositories) {
      refresh(event.target, detail.answer.repositories);
    }
  });
})();
