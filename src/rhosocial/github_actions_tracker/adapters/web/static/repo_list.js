/* src/rhosocial/github_actions_tracker/adapters/web/static/repo_list.js
 *
 * What this application adds to the framework's delegated page script: the
 * repository list and the action on a management window.
 *
 * The shared script answers in place and dispatches `delegated:settled` with
 * the sentence it showed and the server's whole answer. This file listens --
 * it does not submit, decide or repeat the message -- and then:
 *
 *   - writes the answer to the line above the list, which sits outside the
 *     region and therefore survives the redraw;
 *   - rebuilds the list from the names the answer carries, one row cloned from
 *     the page's own template, with `textContent` and never markup;
 *   - shows the form exactly while the operation is still possible, and the
 *     sentence that says why it is not otherwise. The mode comes from the
 *     page (`data-window-mode`), the state from the answer's `row`.
 *
 * There is no second request: the answer already carries the row and the
 * current list, so the page never re-reads this URL.
 *
 * No navigation, no reload, and the window stays on screen.
 */
(function () {
  "use strict";

  var REGION = "[data-repo-region]";
  var ITEM = "[data-repo-item]";
  var EMPTY = "[data-repo-empty]";
  var TEMPLATE = "template[data-repo-item-template]";
  var ACTION_FORM = "[data-action-form]";
  var ACTION_EMPTY = "[data-action-empty]";
  var STATUS = "[data-repo-status]";

  function region() {
    return document.querySelector(REGION);
  }

  function syncEmpty(target) {
    var empty = target.querySelector(EMPTY);
    if (!empty) { return; }
    empty.hidden = target.querySelectorAll(ITEM).length > 0;
  }

  function drawRows(target, names) {
    var list = target.querySelector("[data-repo-list]");
    var template = target.querySelector(TEMPLATE);
    if (!list || !template || !template.content.firstElementChild) { return; }
    Array.prototype.forEach.call(target.querySelectorAll(ITEM), function (item) {
      item.remove();
    });
    names.forEach(function (name) {
      var row = template.content.firstElementChild.cloneNode(true);
      row.setAttribute("data-repo-name", name);
      var label = row.querySelector(".mono");
      if (label) { label.textContent = name; }
      list.appendChild(row);
    });
    syncEmpty(target);
  }

  function setHidden(node, hidden) {
    if (node) { node.hidden = hidden; }
  }

  function syncAction(target, row) {
    if (!row || typeof row.registered !== "boolean") { return; }
    var form = target.querySelector(ACTION_FORM);
    var empty = target.querySelector(ACTION_EMPTY);
    if (!form || !empty) { return; }
    /* Register is possible while the repository is not registered; remove is
     * possible while it is. */
    var register = target.getAttribute("data-window-mode") === "register";
    var possible = register ? !row.registered : row.registered;
    setHidden(form, !possible);
    setHidden(empty, possible);
  }

  document.addEventListener("delegated:settled", function (event) {
    var detail = event.detail || {};
    var slot = document.querySelector(STATUS);
    if (slot) {
      slot.textContent = detail.message || "";
      if (detail.kind) {
        slot.setAttribute("data-kind", detail.kind);
      } else {
        slot.removeAttribute("data-kind");
      }
      slot.hidden = !detail.message;
    }
    if (detail.state !== "completed" || !detail.answer) { return; }
    var target = region();
    if (!target) { return; }
    if (detail.answer.repositories) {
      drawRows(target, detail.answer.repositories);
    }
    syncAction(target, detail.answer.row);
  });
})();
