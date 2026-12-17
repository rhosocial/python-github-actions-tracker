/* src/rhosocial/github_actions_tracker/adapters/web/static/delegated.js
 *
 * One confirmation page, one submission.
 *
 * A delegated link is redeemable once, and the redemption happens in the POST.
 * Navigating after that POST would reopen a consumed URL and show "this link
 * has expired", so the submission is answered in place: controls are disabled
 * while the request is in flight, the server's own sentence is shown, and the
 * page never reloads. The only navigation this script performs is a step-up
 * redirect the server explicitly asked for.
 *
 * A session-window page is reusable, so its answer also says what the list now
 * holds. That answer is applied here without leaving the URL: rows the server
 * no longer reports are dropped at once, and the list region is re-read from
 * the same URL so a newly registered repository appears with the form only the
 * server can render. Nothing about the decision, the CSRF token or the link's
 * lifetime lives here.
 *
 * Without this file the forms keep their plain POST behaviour (the no-JS
 * fallback).
 *
 * The body is a plain ``FormData`` built from the form, so an
 * ``<input type="file">`` added later is uploaded the same way without a second
 * code path.
 */
(function () {
  "use strict";

  var TERMINAL = ["approved", "denied", "completed", "failed", "expired", "invalid"];
  /* A session_window form is reusable: a completed use leaves it enabled,
   * and only expiry/invalidity ends the page. */
  var WINDOW_TERMINAL = ["expired", "invalid"];
  var KIND = {
    approved: "ok",
    completed: "ok",
    denied: "muted",
    failed: "danger",
    expired: "danger",
    invalid: "danger"
  };

  var forms = document.querySelectorAll("form[data-delegated-form]");
  if (!forms.length || typeof window.fetch !== "function") { return; }

  var messages = {};
  var template = document.querySelector("template[data-delegated-messages]");
  if (template) {
    Array.prototype.forEach.call(template.content.querySelectorAll("[data-key]"), function (node) {
      messages[node.getAttribute("data-key")] = node.textContent.trim();
    });
  }

  function setBusy(form, busy) {
    Array.prototype.forEach.call(form.querySelectorAll("button, input, select, textarea"), function (item) {
      item.disabled = busy;
    });
  }

  function show(form, text, kind) {
    var slot = form.querySelector("[data-delegated-status]");
    if (!slot) { return; }
    slot.textContent = text || "";
    if (kind) {
      slot.setAttribute("data-kind", kind);
    } else {
      slot.removeAttribute("data-kind");
    }
    slot.hidden = !text;
  }

  function showResult(form, value) {
    var slot = form.querySelector("[data-delegated-result]");
    if (!slot || value === undefined || value === null) { return; }
    slot.textContent = typeof value === "string" ? value : JSON.stringify(value, null, 2);
    slot.hidden = false;
  }

  /* -- the reusable window page ------------------------------------------ */

  function syncEmpty(region) {
    var empty = region.querySelector("[data-repo-empty]");
    if (!empty) { return; }
    empty.hidden = region.querySelectorAll("[data-repo-item]").length > 0;
  }

  /* The server's own names decide what is on the list: a row it no longer
   * reports is gone, whether or not the re-read below arrives. */
  function removeStaleRows(region, names) {
    Array.prototype.forEach.call(region.querySelectorAll("[data-repo-item]"), function (item) {
      if (names.indexOf(item.getAttribute("data-repo-name")) === -1) { item.remove(); }
    });
    syncEmpty(region);
  }

  function refreshRepositories(form, names) {
    var region = document.querySelector("[data-repo-region]");
    if (!region) { return; }
    if (names) { removeStaleRows(region, names); }
    /* A registered repository needs a row that carries its own unregister
     * form; only the server renders that markup. Reading the same URL again
     * and swapping this one region keeps the window on screen: no navigation,
     * no reload, and every new row arrives already wired. */
    fetch(form.action, {
      method: "GET",
      credentials: "same-origin",
      headers: {"Accept": "text/html"}
    }).then(function (response) {
      return response.ok ? response.text() : null;
    }).then(function (html) {
      if (!html) { return; }
      var fresh = new DOMParser().parseFromString(html, "text/html")
        .querySelector("[data-repo-region]");
      if (!fresh) { return; }
      region.innerHTML = fresh.innerHTML;
      Array.prototype.forEach.call(region.querySelectorAll("form[data-delegated-form]"), bind);
    }).catch(function () {
      /* The answer already reported the operation; the list keeps the rows the
       * server still reports rather than inventing any. */
    });
  }

  /* A removal's answer cannot live in the row's own status slot: the row is
   * replaced with the re-read list, taking its status paragraph with it. The
   * region's own line outlives that swap. */
  function showRegion(form, text, kind) {
    if (!form.closest("[data-repo-region]")) { return false; }
    var slot = document.querySelector("[data-repo-status]");
    if (!slot) { return false; }
    slot.textContent = text || "";
    if (kind) {
      slot.setAttribute("data-kind", kind);
    } else {
      slot.removeAttribute("data-kind");
    }
    slot.hidden = !text;
    return true;
  }

  function settle(form, data) {
    var message = data.error_message || messages[data.state] || messages.failed;
    var kind = KIND[data.state] || "danger";
    if (showRegion(form, message, kind)) {
      show(form, "", null);
    } else {
      show(form, message, kind);
    }
    showResult(form, data.result);
    var windowForm = form.hasAttribute("data-window");
    var terminal = windowForm ? WINDOW_TERMINAL : TERMINAL;
    if (terminal.indexOf(data.state) === -1) {
      var note = document.querySelector("[data-delegated-remaining]");
      if (note) {
        note.textContent = data.note || "";
        note.hidden = !data.note;
      }
      /* Only a completed use changed anything the list should show. */
      if (windowForm && data.state === "completed") {
        refreshRepositories(form, data.repositories);
      }
      setBusy(form, false);
      return;
    }
    /* The link is spent: no form on this page may be submitted again. */
    Array.prototype.forEach.call(document.querySelectorAll("form[data-delegated-form]"), function (item) {
      item.setAttribute("data-delegated-settled", "yes");
      setBusy(item, true);
    });
  }

  function submit(form, event) {
    var body = new FormData(form);
    var submitter = event && event.submitter;
    if (submitter && submitter.name) {
      /* A submit button's own name/value is not part of FormData. */
      body.append(submitter.name, submitter.value);
    }
    setBusy(form, true);
    show(form, messages.busy, "muted");
    fetch(form.getAttribute("action"), {
      method: "POST",
      body: body,
      credentials: "same-origin",
      headers: {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
    }).then(function (response) {
      return response.json().catch(function () { return null; });
    }).then(function (data) {
      if (!data) {
        show(form, messages.failed, "danger");
        setBusy(form, false);
        return;
      }
      if (data.redirect) {
        /* Step-up is the one navigation the server may ask for. */
        window.location.assign(data.redirect);
        return;
      }
      settle(form, data);
    }).catch(function () {
      show(form, messages.network, "danger");
      setBusy(form, false);
    });
  }

  function bind(form) {
    if (form.getAttribute("data-delegated-bound") === "yes") { return; }
    form.setAttribute("data-delegated-bound", "yes");
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (form.getAttribute("data-delegated-settled") === "yes") { return; }
      submit(form, event);
    });
  }

  Array.prototype.forEach.call(forms, bind);
})();
