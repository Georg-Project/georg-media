// SPDX-License-Identifier: AGPL-3.0-only
// Stop-when-idle (docs/deploy-aws.md): keep the host on while someone is listening or
// working in this tab, and warn a minute before the idle watchdog powers it off.
// Polling /idle-status does not count as activity; an untouched tab lets the host stop.
(function () {
  "use strict";
  var KEEPALIVE_MS = 60000, POLL_MS = 30000, WARNING_POLL_MS = 10000, WARN_S = 60;
  var csrf = document.querySelector('meta[name="csrf-token"]');
  if (!csrf || !window.fetch) return;
  var lastInput = 0, lastKeepalive = 0, deadline = null, missed = false, gone = false, banner, message;
  var lostEdits = false, restartTarget = "/", channel = null;

  // Sibling tabs tell each other Georg is still up so a "Georg turned off" tab can
  // revive itself instead of needlessly waking the host (docs/deploy-aws.md).
  try {
    if (window.BroadcastChannel) channel = new BroadcastChannel("georg-alive");
  } catch (e) {}
  function broadcastAlive() {
    if (gone) return;
    if (channel) {
      try { channel.postMessage("alive"); } catch (e) {}
    }
    try { localStorage.setItem("georg-alive", String(Date.now())); } catch (e) {}
  }
  function revive() {
    if (!lostEdits) {
      location.reload();
      return;
    }
    var reason = document.querySelector(".off-reason");
    var restart = document.querySelector("a.restart");
    if (reason) reason.textContent = "Georg is running again in another tab.";
    if (restart) restart.textContent = "Reload this page";
  }
  function aliveHeard() {
    if (gone) revive();
  }

  function playing() {
    return Array.prototype.some.call(document.querySelectorAll("audio"), function (a) {
      return !a.paused && !a.ended;
    });
  }
  function keepalive() {
    if (gone) return;
    hide();
    lastKeepalive = Date.now();
    fetch("/keepalive", { method: "POST", credentials: "same-origin", headers: { "X-CSRF-Token": csrf.content } })
      .then(function (r) { if (r.ok) broadcastAlive(); })
      .catch(function () {});
  }
  function hide() {
    deadline = null;
    missed = false;
    if (banner) banner.hidden = true;
  }
  function countdown() {
    if (deadline === null || gone) return;
    var left = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
    message.textContent = "Georg will shut down in " + left + " s because nothing is happening.";
  }
  function attribute(text) {
    return text.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;");
  }
  function restartUrl() {
    var method = document.querySelector('meta[name="georg-page-method"]');
    return method && method.content === "GET" ? location.href : "/";
  }
  // A rejected submission (an error response) shows its unsaved draft as the field defaults.
  function edited() {
    var rejected = !!document.querySelector('meta[name="georg-page-rejected"]');
    return Array.prototype.some.call(document.querySelectorAll("input, textarea, select"), function (el) {
      if (!el.name || el.type === "hidden") return false;
      if (rejected) return true;
      if (el.type === "checkbox" || el.type === "radio") return el.checked !== el.defaultChecked;
      if (el.tagName === "SELECT") {
        return Array.prototype.some.call(el.options, function (o) { return o.selected !== o.defaultSelected; });
      }
      return el.value.replace(/\r\n?/g, "\n") !== el.defaultValue.replace(/\r\n?/g, "\n");
    });
  }
  // Replace the page DOM rather than document.write() so this script (and its
  // BroadcastChannel/storage listeners) survives in the turned-off tab.
  function shutDown() {
    gone = true;
    lostEdits = edited();
    restartTarget = restartUrl();
    if (window.stop) window.stop();
    try {
      if (window.history && history.replaceState) history.replaceState(null, "", restartTarget);
    } catch (e) {}
    document.title = "Georg turned off";
    document.body.innerHTML = "<main><h1>Georg turned off</h1>" +
      '<p class="off-reason">Georg turned off because nothing was happening.</p>' +
      (lostEdits ? '<p class="off-unsaved"><strong>Unsaved changes on the previous page were not saved.</strong></p>' : "") +
      '<p><a class="restart" href="' + attribute(restartTarget) + '">Start Georg again</a></p>' +
      "</main>";
    document.body.style.margin = "0";
    document.body.style.font = "16px/1.5 system-ui,sans-serif";
    document.body.style.background = "#f8f5ef";
    document.body.style.color = "#25221c";
    var main = document.querySelector("main");
    var heading = document.querySelector("h1");
    var restart = document.querySelector(".restart");
    if (main) {
      main.style.boxSizing = "border-box";
      main.style.maxWidth = "36rem";
      main.style.margin = "15vh auto 0";
      main.style.padding = "2rem";
    }
    if (heading) {
      heading.style.marginTop = "0";
      heading.style.fontSize = "2rem";
    }
    if (restart) {
      restart.style.display = "inline-block";
      restart.style.marginTop = "1rem";
      restart.style.padding = ".65rem 1rem";
      restart.style.borderRadius = ".25rem";
      restart.style.background = "#235a9f";
      restart.style.color = "white";
      restart.style.textDecoration = "none";
    }
  }
  function poll() {
    var abort = window.AbortController ? new AbortController() : null;
    var timer = abort && setTimeout(function () { abort.abort(); }, 8000);
    fetch("/idle-status", {
      credentials: "same-origin", redirect: "manual", signal: abort && abort.signal,
      headers: { Accept: "application/json" },
    })
      .then(function (r) {
        if (r.type === "opaqueredirect") return null; // logged out: stop quietly
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (s) {
        if (s === null) return;
        missed = false;
        if (!gone) broadcastAlive();
        if (!s.enabled || s.busy || s.seconds_left === null || s.seconds_left > WARN_S) {
          hide();
        } else {
          deadline = Date.now() + s.seconds_left * 1000;
          countdown();
          banner.hidden = false;
        }
        schedule();
      })
      .catch(function () {
        if (deadline !== null && Date.now() >= deadline) {
          if (missed) {
            shutDown();
          } else {
            missed = true;
            setTimeout(poll, 1000);
          }
        } else {
          schedule();
        }
      })
      .then(function () { if (timer) clearTimeout(timer); });
  }
  function schedule() {
    if (!gone) setTimeout(poll, deadline === null ? POLL_MS : WARNING_POLL_MS);
  }

  document.addEventListener("DOMContentLoaded", function () {
    banner = document.getElementById("idle-banner");
    if (!banner) return;
    message = banner.querySelector(".idle-message");
    banner.querySelector(".idle-keep").addEventListener("click", function () { keepalive(); hide(); });
    if (channel) channel.addEventListener("message", aliveHeard);
    window.addEventListener("storage", function (event) {
      if (event.key === "georg-alive" && event.newValue) aliveHeard();
    });
    ["keydown", "pointerdown", "scroll", "input"].forEach(function (name) {
      document.addEventListener(name, function () { lastInput = Date.now(); }, { capture: true, passive: true });
    });
    setInterval(function () {
      var active = playing() || Date.now() - lastInput < KEEPALIVE_MS;
      if (active && Date.now() - lastKeepalive >= KEEPALIVE_MS) keepalive();
      countdown();
    }, 1000);
    poll();
  });
})();
