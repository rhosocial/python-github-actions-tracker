/* src/rhosocial/github_actions_tracker/adapters/web/static/time_local.js
 *
 * The client half of the instant contract: the server renders every instant as
 * a UTC fallback inside <time datetime="...">, and this script turns it into
 * the reader's own zone -- with the zone named, because a reader who cannot
 * tell the zone will read the time wrong.
 *
 * It is the last step only. Nothing here feeds back into the data: the
 * attribute keeps the UTC instant, and `title` keeps it visible on hover.
 */
(function () {
  "use strict";

  var locale = document.documentElement.getAttribute("lang") || "en";
  /* `dateStyle`/`timeStyle` cannot be combined with `timeZoneName`; the
   * explicit fields can, and naming the zone is the point. */
  var format;
  try {
    format = new Intl.DateTimeFormat(locale, {
      year: "numeric",
      month: "short",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      timeZoneName: "short"
    });
  } catch (error) {
    return;
  }

  Array.prototype.forEach.call(document.querySelectorAll("time[datetime]"), function (node) {
    var at = new Date(node.getAttribute("datetime"));
    if (isNaN(at.getTime())) { return; }
    node.textContent = format.format(at);
    node.title = at.toISOString();
  });
})();
