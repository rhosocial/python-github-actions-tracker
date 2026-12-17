/* src/rhosocial/github_actions_tracker/adapters/web/static/locale.js
 *
 * The language switcher: choosing a language navigates to that language's URL.
 *
 * The navigation is a script because the page's policy forbids inline
 * handlers, so the top bar carries only the `data-locale-switch` hook. The
 * listener sits on the document, so it works for every page and needs nothing
 * rebound after a redraw.
 */
(function () {
  "use strict";

  var SELECT = "select[data-locale-switch]";

  function isSwitcher(node) {
    return Boolean(node) && typeof node.matches === "function" &&
      node.matches(SELECT);
  }

  document.addEventListener("change", function (event) {
    var select = event.target;
    if (!isSwitcher(select) || !select.value) { return; }
    window.location.assign(select.value);
  });
})();
