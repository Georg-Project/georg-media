// SPDX-License-Identifier: AGPL-3.0-only
// Boundary controls for the review page's main player (#seek-audio). Its
// data-origin-ms is the recording time of its first sample: 0 for the whole-recording
// preview, the service start for the service_hq fallback.
(function () {
  "use strict";
  function parseHms(text) {
    var m = /^(?:(?:(\d+):)?(\d{1,2}):)?(\d+(?:\.\d+)?)$/.exec(text.trim());
    if (!m) return null;
    return ((+(m[1] || 0)) * 3600 + (+(m[2] || 0)) * 60 + parseFloat(m[3])) * 1000;
  }
  function formatHms(ms) {
    var tenths = Math.max(0, Math.floor(ms / 100));
    var s = Math.floor(tenths / 10);
    var pad = function (n) { return (n < 10 ? "0" : "") + n; };
    return Math.floor(s / 3600) + ":" + pad(Math.floor(s / 60) % 60) + ":" + pad(s % 60) + "." + (tenths % 10);
  }
  function player() {
    var audio = document.getElementById("seek-audio");
    return audio && { audio: audio, origin: parseInt(audio.dataset.originMs || "0", 10) };
  }
  function positionMs(p) {
    return p.origin + p.audio.currentTime * 1000;
  }
  document.addEventListener("DOMContentLoaded", function () {
    var p = player();
    var readout = document.getElementById("player-position");
    if (!p || !readout) return;
    var update = function () { readout.textContent = formatHms(positionMs(p)); };
    ["timeupdate", "seeked", "loadedmetadata"].forEach(function (e) { p.audio.addEventListener(e, update); });
  });
  // Approve/publish only what is saved: compare every form field against the loaded
  // revision (its defaultValue) on each edit, so changing a field back re-enables them.
  function editableFields(form) {
    return Array.prototype.filter.call(form.elements, function (el) {
      return el.name && "defaultValue" in el && el.type !== "hidden";
    });
  }
  function normalized(text) { return text.replace(/\r\n?/g, "\n"); }
  function formIsDirty(form) {
    return editableFields(form).some(function (el) {
      return normalized(el.value) !== normalized(el.defaultValue);
    });
  }
  function trackUnsaved() {
    var form = document.getElementById("review-form");
    if (!form) return;
    var revert = document.getElementById("revert-form");
    var update = function () {
      var dirty = formIsDirty(form);
      var note = document.getElementById("unsaved-note");
      if (note) note.hidden = !dirty;
      if (revert) revert.disabled = !dirty;
      document.querySelectorAll("button[data-needs-saved]").forEach(function (button) {
        button.disabled = dirty || button.hasAttribute("data-busy");
      });
    };
    form.addEventListener("input", update);
    form.addEventListener("change", update);
    if (revert) revert.addEventListener("click", function () {
      // Computed at click time: fields added after load (reading rows) revert too.
      editableFields(form).forEach(function (el) { el.value = el.defaultValue; });
      update();
    });
    // The values a save submits, so edits typed while the request is in flight are not
    // mistaken for saved content when the response adopts new field baselines.
    var submitted = null;
    form.addEventListener("htmx:beforeRequest", function () {
      submitted = {};
      editableFields(form).forEach(function (el) { submitted[el.name] = el.value; });
    });
    document.body.addEventListener("htmx:afterSwap", function () {
      // A saved revision makes the submitted values the new baseline: adopt them as
      // each field's defaultValue so the form reads clean without a reload. Fields
      // edited after the request left keep their old baseline and stay dirty.
      var saved = document.querySelector("#review-feedback[data-revision-saved]");
      if (saved) {
        saved.removeAttribute("data-revision-saved");
        // The submitted snapshot is what the server saved: adopt it as the baseline
        // even for fields edited in flight, so those edits stay dirty but Revert
        // restores the saved revision rather than the outdated previous one.
        editableFields(form).forEach(function (el) {
          if (submitted && el.name in submitted) el.defaultValue = submitted[el.name];
        });
        form.querySelectorAll("[data-reading-row]").forEach(function (row) { row.hidden = false; });
      }
      update();
      var finished = document.querySelector("[data-reprocess-finished]");
      if (!finished) return;
      finished.removeAttribute("data-reprocess-finished");
      var method = document.querySelector('meta[name="georg-page-method"]');
      if ((!method || method.content === "GET") && !formIsDirty(form)) window.location.reload();
    });
    update();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", trackUnsaved);
  else trackUnsaved();
  // Advisory only: a title that merely restates the occasion/series suggests leaving it
  // blank. Non-blocking: the hint never prevents saving, and "Leave blank" is one click.
  function titleRepeatsOccasion(title, occasion, series) {
    var norm = title.trim().replace(/\s+/g, " ").toLowerCase();
    if (!norm) return false;
    return [occasion, series].some(function (ref) {
      var r = (ref || "").trim().replace(/\s+/g, " ").toLowerCase();
      return r && (norm === r || norm === "sermon for " + r || norm === "sermon on " + r);
    });
  }
  function titleRepeatHint() {
    var title = document.getElementById("f-title");
    var hint = document.getElementById("title-repeat-hint");
    var blank = document.getElementById("title-leave-blank");
    if (!title || !hint || !blank) return;
    var occasion = document.getElementById("f-occasion");
    var series = document.getElementById("f-series");
    var update = function () {
      hint.hidden = !titleRepeatsOccasion(
        title.value, occasion ? occasion.value : "", series ? series.value : ""
      );
    };
    [title, occasion, series].forEach(function (input) {
      if (input) input.addEventListener("input", update);
    });
    blank.addEventListener("click", function () {
      title.value = "";
      title.dispatchEvent(new Event("input", { bubbles: true }));
      title.focus();
    });
    update();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", titleRepeatHint);
  else titleRepeatHint();
  // Preacher dropdown: recent preachers, "More preachers…" for the rest, "New preacher…"
  // to type a name. The text input stays the submitted field; without JS it is all there is.
  var MORE = "\u0000more", NEW = "\u0000new";
  function preacherPicker() {
    var pick = document.getElementById("preacher-pick");
    var input = document.getElementById("f-preacher");
    if (!pick || !input) return;
    var recent = JSON.parse(pick.dataset.recent), others = JSON.parse(pick.dataset.others);
    var expanded, adding;
    function add(parent, value, text) {
      var o = document.createElement("option");
      o.value = value;
      o.textContent = text;
      parent.appendChild(o);
    }
    function group(label) {
      var g = document.createElement("optgroup");
      g.label = label;
      pick.appendChild(g);
      return g;
    }
    function build() {
      var current = input.value.trim();
      pick.textContent = "";
      var original = input.defaultValue.trim();
      var listed = recent.concat(expanded ? others : []);
      if (!current || !original) add(pick, "", "Choose the preacher…");
      [original, current].forEach(function (n, i) {
        if (n && listed.indexOf(n) < 0 && !(i && (adding || n === original))) add(pick, n, n);
      });
      var both = expanded && recent.length && others.length;
      recent.forEach(function (n) { add(both ? group("Recent") : pick, n, n); });
      if (expanded) {
        var rest = both ? group("Everyone else") : pick;
        others.forEach(function (n) { add(rest, n, n); });
      } else if (others.length) add(pick, MORE, "More preachers…");
      add(pick, NEW, "New preacher…");
      pick.value = adding ? NEW : current;
      input.hidden = !adding;
    }
    function reset() {
      var current = input.value.trim();
      adding = false;
      expanded = !recent.length || (recent.indexOf(current) < 0 && others.indexOf(current) >= 0);
      build();
    }
    pick.addEventListener("change", function (event) {
      event.stopPropagation();
      if (pick.value === MORE) {
        expanded = true;
        build();
        if (pick.showPicker) try { pick.showPicker(); } catch (e) { /* needs a user gesture */ }
        return;
      }
      adding = pick.value === NEW;
      if (!adding) input.value = pick.value;
      build();
      input.dispatchEvent(new Event("input", { bubbles: true }));
      if (adding) {
        input.placeholder = "The new preacher's full name";
        input.select();
      }
    });
    var revert = document.getElementById("revert-form");
    if (revert) revert.addEventListener("click", reset);
    pick.hidden = false;
    input.removeAttribute("list");
    reset();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", preacherPicker);
  else preacherPicker();
  // Scripture reading spans: rows are indexed reading_<n>_* inputs. "+ Add reading"
  // clones the trailing blank row with the next free index; "Remove" drops a row.
  // Without JS the server-rendered blank row still allows adding one reading, and
  // clearing a row's fields removes it on save.
  function readingRows() {
    var add = document.getElementById("reading-add");
    var list = document.getElementById("reading-rows");
    if (!add || !list) return;
    function nextIndex() {
      var highest = -1;
      list.querySelectorAll("input[name^='reading_']").forEach(function (input) {
        var m = /^reading_(\d+)_/.exec(input.name);
        if (m) highest = Math.max(highest, parseInt(m[1], 10));
      });
      return highest + 1;
    }
    function renumber(row, index) {
      row.querySelectorAll("input").forEach(function (input) {
        input.name = input.name.replace(/^reading_\d+_/, "reading_" + index + "_");
        input.id = input.id.replace(/^reading_\d+_/, "reading_" + index + "_");
      });
      row.querySelectorAll("button.play-from").forEach(function (button) {
        button.dataset.field = "reading_" + index + "_start";
      });
    }
    function ping() {
      var form = document.getElementById("review-form");
      if (form) form.dispatchEvent(new Event("input", { bubbles: true }));
    }
    add.addEventListener("click", function () {
      var blank = list.querySelector("[data-blank]");
      var clone = (blank || list.lastElementChild).cloneNode(true);
      clone.removeAttribute("data-blank");
      clone.hidden = false;
      clone.querySelectorAll("input").forEach(function (input) {
        input.value = "";
        input.defaultValue = "";
      });
      renumber(clone, nextIndex());
      list.appendChild(clone);
      ping();
    });
    list.addEventListener("click", function (event) {
      var button = event.target.closest("button.reading-remove");
      if (!button) return;
      var row = button.closest("[data-reading-row]");
      if (!row) return;
      // Clearing (rather than deleting) the row keeps the inputs in the form, so the
      // unsaved-changes tracking notices the edit; blank rows are skipped on save.
      row.querySelectorAll("input").forEach(function (input) {
        input.value = "";
        input.dispatchEvent(new Event("input", { bubbles: true }));
      });
      row.hidden = true;
      ping();
    });
    // Revert restores input values but not visibility: rows hidden by Remove must
    // come back with their restored values, or the revert silently loses readings.
    var revert = document.getElementById("revert-form");
    if (revert) revert.addEventListener("click", function () {
      list.querySelectorAll("[data-reading-row]").forEach(function (row) { row.hidden = false; });
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", readingRows);
  else readingRows();
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-copy-target]");
    if (!button) return;
    var input = document.querySelector(button.dataset.copyTarget);
    if (!input) return;
    var done = function () {
      button.textContent = "Copied";
      setTimeout(function () { button.textContent = "Copy link"; }, 1600);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(input.value).then(done);
    } else {
      input.select();
      document.execCommand("copy");
      done();
    }
  });
  // Media events don't bubble, so capture: one player at a time, including htmx-inserted ones.
  document.addEventListener("play", function (event) {
    document.querySelectorAll("audio, video").forEach(function (media) {
      if (media !== event.target && !media.paused) media.pause();
    });
  }, true);
  document.addEventListener("click", function (event) {
    var button = event.target.closest("button.play-from");
    if (!button) return;
    var p = player();
    var field = document.getElementById(button.dataset.field);
    if (!p || !field) return;
    var ms = parseHms(field.value);
    if (ms === null) return;
    p.audio.currentTime = Math.max(0, (ms - p.origin) / 1000);
    p.audio.play();
    p.audio.scrollIntoView({ block: "nearest" });
  });
})();
