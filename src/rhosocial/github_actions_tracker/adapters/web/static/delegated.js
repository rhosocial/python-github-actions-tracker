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
 * Without this file the forms keep their plain POST behaviour (the no-JS
 * fallback); nothing about the decision, the CSRF token or the link's
 * one-time property lives here.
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

  function settle(form, data) {
    show(form, data.error_message || messages[data.state] || messages.failed, KIND[data.state] || "danger");
    showResult(form, data.result);
    var windowForm = form.hasAttribute("data-window");
    var terminal = windowForm ? WINDOW_TERMINAL : TERMINAL;
    if (terminal.indexOf(data.state) === -1) {
      var note = form.querySelector("[data-delegated-remaining]");
      if (note && data.note) { note.textContent = data.note; }
      setBusy(form, false);
      return;
    }
    /* The link is spent: no form on this page may be submitted again. */
    Array.prototype.forEach.call(forms, function (item) {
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

  Array.prototype.forEach.call(forms, function (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (form.getAttribute("data-delegated-settled") === "yes") { return; }
      submit(form, event);
    });
  });
})();
