// SPDX-License-Identifier: AGPL-3.0-only
// Remembers the Settings page's "Show advanced settings" choice across saves and visits.
(function () {
  "use strict";
  var KEY = "georg.settings.advanced";
  document.addEventListener("DOMContentLoaded", function () {
    var toggle = document.getElementById("show-advanced");
    if (!toggle) return;
    try {
      toggle.checked = window.localStorage.getItem(KEY) === "1";
    } catch (e) { /* storage unavailable: start collapsed */ }
    toggle.addEventListener("change", function () {
      try {
        window.localStorage.setItem(KEY, toggle.checked ? "1" : "0");
      } catch (e) { /* ignore */ }
    });
  });
})();
