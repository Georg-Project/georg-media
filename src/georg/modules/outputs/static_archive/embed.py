# SPDX-License-Identifier: AGPL-3.0-only
"""Embeddable "Latest Sermon" widget and privacy-first playback activity tracking.

`embed/latest.js` is a light-DOM progressive widget any church website can include
with two lines of HTML; it inherits the host page's typography and colors instead of
imposing the archive theme. `embed/latest.html` is the self-contained iframe fallback
for site builders that block script tags. `assets/activity.js` is emitted only when
the archive configures an analytics provider: it uses no cookies, collects no PII,
and dispatches playback milestones to Umami, Plausible, or a custom beacon endpoint.

All three artifacts are generated deterministically at build time; untrusted sermon
metadata never appears inside them — the widget fetches `latest.json` at view time
and builds DOM nodes with `textContent` only.
"""

import json

from georg.modules.outputs.static_archive.options import StaticArchiveOptions

ACTIVITY_JS_KEY = "assets/activity.js"
"""Fixed mutable key of the activity tracker, stable so pages never break."""

LATEST_JS_KEY = "embed/latest.js"
LATEST_HTML_KEY = "embed/latest.html"

UMAMI_DEFAULT_HOST = "https://cloud.umami.is"
PLAUSIBLE_DEFAULT_HOST = "https://plausible.io"


def provider_script_url(options: StaticArchiveOptions) -> str | None:
    """The standard defer script URL of the configured hosted analytics provider."""
    if options.analytics_provider == "umami":
        host = (options.analytics_endpoint_url or UMAMI_DEFAULT_HOST).rstrip("/")
        return f"{host}/script.js"
    if options.analytics_provider == "plausible":
        host = (options.analytics_endpoint_url or PLAUSIBLE_DEFAULT_HOST).rstrip("/")
        return f"{host}/js/script.js"
    return None


def provider_script_attributes(options: StaticArchiveOptions) -> dict[str, str]:
    """The data attribute the provider script requires for site identification."""
    if options.analytics_provider == "umami" and options.analytics_site_id:
        return {"data-website-id": options.analytics_site_id}
    if options.analytics_provider == "plausible" and options.analytics_site_id:
        return {"data-domain": options.analytics_site_id}
    return {}


def activity_js(options: StaticArchiveOptions) -> bytes:
    """The cookieless, dependency-free playback milestone tracker.

    Events: `sermon_play` (first play per sermon per page load), `sermon_engaged`
    (30 cumulative seconds of active playback, measured from timeupdate deltas so
    seeking ahead never counts), and `sermon_milestone` at 25/50/75/100 percent of
    duration. Only elements carrying `data-georg-sermon-key` are tracked. Capturing
    listeners on the document cover dynamically inserted players such as the embed
    widget and the shared listing player.
    """
    if options.analytics_provider is None:
        raise ValueError("activity.js is only generated when analytics_provider is set")
    config = {
        "provider": options.analytics_provider,
        "endpoint": options.analytics_endpoint_url,
        "siteId": options.analytics_site_id,
        "scriptUrl": provider_script_url(options),
        "scriptAttrs": provider_script_attributes(options),
    }
    config_json = json.dumps(config, separators=(",", ":"), sort_keys=True)
    return (_ACTIVITY_JS_TEMPLATE.replace("__GEORG_ACTIVITY_CONFIG__", config_json)).encode()


def _json_script_literal(value: str) -> str:
    """Embed a string inside a JS string literal with no HTML-breaking sequences."""
    return json.dumps(value).replace("</", "<\\/")


def latest_widget_js(options: StaticArchiveOptions, *, tracking: bool) -> bytes:
    """The light-DOM progressive `embed/latest.js` widget.

    `base` is baked in at render time so the two-line embed snippet needs no
    configuration; a `data-src` attribute on the mount element overrides the
    `latest.json` URL. When tracking is enabled the widget loads the archive's
    `assets/activity.js` after rendering a player.
    """
    base_literal = _json_script_literal(options.base)
    activity_literal = (
        _json_script_literal(f"{options.base}/{ACTIVITY_JS_KEY}") if tracking else "null"
    )
    js = _LATEST_JS_TEMPLATE.replace("__GEORG_BASE__", base_literal)
    js = js.replace("__GEORG_ACTIVITY_URL__", activity_literal)
    return js.encode()


def latest_embed_html(options: StaticArchiveOptions, *, theme_css_href: str) -> bytes:
    """Self-contained iframe fallback shell at `embed/latest.html`.

    Uses the archive's discovered theme CSS so the iframe looks like the archive
    itself; `?variant=minimal&bg=transparent` query parameters adapt it to the
    embedding site.
    """
    html = _LATEST_HTML_TEMPLATE.replace("__THEME_CSS__", theme_css_href)
    html = html.replace("__ARCHIVE_TITLE__", _escape_html(options.archive_title))
    return html.encode()


def _escape_html(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


_ACTIVITY_JS_TEMPLATE = r"""/* Georg static archive privacy-first playback activity tracking.
   No cookies, no PII, no third-party dependencies. */
(function () {
  "use strict";
  var CONFIG = __GEORG_ACTIVITY_CONFIG__;
  /* Progress is keyed by sermon, not by element: the shared listing player is one
     element reused for many sermons, and returning to a sermon must continue its
     own listening progress rather than restarting it. */
  var states = {};

  function injectProviderScript() {
    if (!CONFIG.scriptUrl) return;
    if (CONFIG.provider === "umami" && window.umami) return;
    if (CONFIG.provider === "plausible" && window.plausible) return;
    var existing = document.querySelector('script[src="' + CONFIG.scriptUrl + '"]');
    if (existing) return;
    var script = document.createElement("script");
    script.defer = true;
    script.src = CONFIG.scriptUrl;
    if (CONFIG.scriptAttrs) {
      for (var name in CONFIG.scriptAttrs) {
        if (Object.prototype.hasOwnProperty.call(CONFIG.scriptAttrs, name)) {
          script.setAttribute(name, CONFIG.scriptAttrs[name]);
        }
      }
    }
    document.head.appendChild(script);
  }

  function dispatch(eventName, payload) {
    try {
      if (CONFIG.provider === "umami") {
        if (window.umami && typeof window.umami.track === "function") {
          window.umami.track(eventName, payload);
        }
      } else if (CONFIG.provider === "plausible") {
        if (typeof window.plausible === "function") {
          window.plausible(eventName, { props: payload });
        }
      } else if (CONFIG.provider === "beacon") {
        /* Privacy: never send query strings or fragments — archive search pages
           encode the visitor's search terms in them. */
        var page = null;
        if (window.location) {
          page = window.location.origin + window.location.pathname;
        }
        var body = JSON.stringify({
          event: eventName,
          properties: payload,
          page: page
        });
        var blob = new Blob([body], { type: "application/json" });
        var sent = false;
        if (typeof navigator !== "undefined" && typeof navigator.sendBeacon === "function") {
          sent = navigator.sendBeacon(CONFIG.endpoint, blob);
        }
        if (!sent && typeof fetch === "function") {
          fetch(CONFIG.endpoint, {
            method: "POST",
            body: body,
            headers: { "Content-Type": "application/json" },
            keepalive: true
          }).catch(function () {});
        }
      }
    } catch (error) {
      /* Analytics must never break playback or the page. */
    }
  }

  function stateFor(element) {
    var key = element.getAttribute("data-georg-sermon-key");
    if (!key) return null;
    var state = states[key];
    if (!state) {
      state = { played: false, engaged: false, active: 0, last: null, milestones: {} };
      states[key] = state;
    }
    return state;
  }

  function payloadFor(element, extra) {
    var payload = {
      sermon_key: element.getAttribute("data-georg-sermon-key") || null,
      sermon_title: element.getAttribute("data-georg-sermon-title") || null,
      sermon_date: element.getAttribute("data-georg-sermon-date") || null,
      source: element.getAttribute("data-georg-source") || "archive"
    };
    if (extra) {
      for (var key in extra) {
        if (Object.prototype.hasOwnProperty.call(extra, key)) payload[key] = extra[key];
      }
    }
    return payload;
  }

  function tracked(element) {
    return (
      element &&
      element.nodeName &&
      (element.nodeName === "AUDIO" || element.nodeName === "VIDEO") &&
      element.getAttribute("data-georg-sermon-key")
    );
  }

  document.addEventListener(
    "play",
    function (event) {
      var element = event.target;
      if (!tracked(element)) return;
      var state = stateFor(element);
      if (!state) return;
      state.last = element.currentTime;
      if (!state.played) {
        state.played = true;
        dispatch("sermon_play", payloadFor(element));
      }
    },
    true
  );

  document.addEventListener(
    "timeupdate",
    function (event) {
      var element = event.target;
      if (!tracked(element)) return;
      var state = stateFor(element);
      if (!state) return;
      var now = element.currentTime;
      if (state.played && state.last !== null && !element.paused && !element.seeking) {
        var delta = now - state.last;
        /* Normal playback advances ~0.25s per timeupdate tick. Large positive
           jumps are seeks and never count toward engaged listening time. */
        if (delta > 0 && delta < 2) {
          state.active += delta;
        }
      }
      state.last = now;
      if (!state.played) return;
      if (!state.engaged && state.active >= 30) {
        state.engaged = true;
        dispatch("sermon_engaged", payloadFor(element));
      }
      var duration = element.duration;
      if (duration && isFinite(duration) && duration > 0) {
        var percent = (now / duration) * 100;
        var thresholds = [25, 50, 75];
        for (var i = 0; i < thresholds.length; i++) {
          var threshold = thresholds[i];
          if (percent >= threshold && !state.milestones[threshold]) {
            state.milestones[threshold] = true;
            dispatch("sermon_milestone", payloadFor(element, { percent: threshold }));
          }
        }
      }
    },
    true
  );

  document.addEventListener(
    "seeked",
    function (event) {
      var element = event.target;
      if (!tracked(element)) return;
      var state = stateFor(element);
      if (state) state.last = element.currentTime;
    },
    true
  );

  document.addEventListener(
    "ended",
    function (event) {
      var element = event.target;
      if (!tracked(element)) return;
      var state = stateFor(element);
      if (!state) return;
      if (!state.milestones[100]) {
        state.milestones[100] = true;
        dispatch("sermon_milestone", payloadFor(element, { percent: 100 }));
      }
    },
    true
  );

  if (CONFIG.provider === "umami" || CONFIG.provider === "plausible") {
    injectProviderScript();
  }
  if (CONFIG.provider === "beacon") {
    dispatch("page_view", {});
  }
})();
"""


_LATEST_JS_TEMPLATE = r"""/* Georg static archive embeddable "Latest Sermon" widget.
   Light-DOM progressive enhancement: inherits the host page typography and colors. */
(function () {
  "use strict";
  var BASE = __GEORG_BASE__;
  var ACTIVITY_URL = __GEORG_ACTIVITY_URL__;

  function safeUrl(url) {
    if (typeof url !== "string") return null;
    if (url.charAt(0) === "/" && url.charAt(1) !== "/") return url;
    if (url.indexOf("https://") === 0 || url.indexOf("http://") === 0) return url;
    return null;
  }

  function injectStyles() {
    if (document.getElementById("georg-latest-styles")) return;
    var style = document.createElement("style");
    style.id = "georg-latest-styles";
    style.textContent = [
      ".georg-latest{font-family:inherit;color:inherit;line-height:inherit;",
      "background:transparent;--georg-accent:currentColor;",
      "--georg-border:rgba(128,128,128,.35);--georg-surface:rgba(128,128,128,.08);",
      "--georg-radius:8px;max-width:36rem}",
      ".georg-latest-card{border:1px solid var(--georg-border);",
      "border-radius:var(--georg-radius);padding:1rem 1.25rem;",
      "background:var(--georg-surface)}",
      ".georg-latest-minimal{padding:0;border:none;background:transparent}",
      ".georg-latest-title{margin:0 0 .25rem;font-size:1.25em;line-height:1.3}",
      ".georg-latest-title a{color:inherit;text-decoration:none}",
      ".georg-latest-title a:hover{text-decoration:underline;color:var(--georg-accent)}",
      ".georg-latest-meta{margin:0 0 .5rem;font-size:.875em;opacity:.75}",
      ".georg-latest-audio{width:100%;margin:.5rem 0;display:block}",
      ".georg-latest-links{margin:.5rem 0 0;font-size:.875em}",
      ".georg-latest-links a{color:var(--georg-accent)}",
      ".georg-latest-empty{font-size:.875em;opacity:.7}"
    ].join("");
    var colorMixRule =
      "@supports (color: color-mix(in srgb, red 10%, transparent)){" +
      ".georg-latest{--georg-border:color-mix(in srgb, currentColor 14%, transparent);" +
      "--georg-surface:color-mix(in srgb, currentColor 5%, transparent)}}";
    style.textContent += colorMixRule;
    document.head.appendChild(style);
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function link(href, className, text) {
    var safe = safeUrl(href);
    if (!safe) return null;
    var anchor = el("a", className, text);
    anchor.href = safe;
    return anchor;
  }

  function formatDate(value) {
    if (typeof value !== "string" || value.length < 10) return value || null;
    var day = new Date(value.slice(0, 10) + "T00:00:00");
    if (isNaN(day.getTime())) return value;
    try {
      return day.toLocaleDateString(undefined, {
        year: "numeric",
        month: "long",
        day: "numeric"
      });
    } catch (error) {
      return value;
    }
  }

  function render(container, data) {
    container.textContent = "";
    var variant = container.getAttribute("data-variant") || "card";
    var article = el("article", "georg-latest");
    article.classList.add(variant === "minimal" ? "georg-latest-minimal" : "georg-latest-card");
    article.setAttribute("aria-label", "Latest sermon");

    var sermon = data && data.sermon;
    if (!sermon) {
      article.appendChild(el("p", "georg-latest-empty", "No sermon is available yet."));
      container.appendChild(article);
      return;
    }

    var heading = el("h2", "georg-latest-title");
    var titleText = sermon.display_title || sermon.title || "Latest sermon";
    var sermonHref = link(sermon.sermon_url, null, titleText);
    if (sermonHref) {
      heading.appendChild(sermonHref);
    } else {
      heading.textContent = titleText;
    }
    article.appendChild(heading);

    var metaParts = [];
    var dateText = formatDate(sermon.date);
    if (dateText) metaParts.push(dateText);
    if (sermon.preacher) metaParts.push(sermon.preacher);
    var refs = [];
    if (Array.isArray(sermon.scripture)) refs = refs.concat(sermon.scripture);
    if (sermon.occasion) metaParts.push(sermon.occasion);
    if (refs.length) metaParts.push(refs.join(", "));
    if (metaParts.length) {
      article.appendChild(el("p", "georg-latest-meta", metaParts.join(" · ")));
    }

    var audioUrl = safeUrl(
      sermon.audio_url || (sermon.audio && sermon.audio.url) || null
    );
    if (audioUrl) {
      var audio = el("audio", "georg-latest-audio");
      audio.controls = true;
      audio.preload = "metadata";
      audio.src = audioUrl;
      audio.setAttribute(
        "data-georg-sermon-key",
        String(sermon.publication_key || sermon.slug || sermon.sermon_url || "")
      );
      audio.setAttribute("data-georg-sermon-title", titleText);
      if (sermon.date) audio.setAttribute("data-georg-sermon-date", String(sermon.date));
      audio.setAttribute("data-georg-source", "embed");
      audio.setAttribute("aria-label", "Listen to " + titleText);
      article.appendChild(audio);
    }

    var links = el("p", "georg-latest-links");
    var appended = false;
    if (sermon.video_url) {
      var watch = link(sermon.sermon_url, null, "Watch video");
      if (watch) {
        links.appendChild(watch);
        appended = true;
      }
    }
    var bulletin = link(sermon.bulletin_url, null, "Download Bulletin (PDF)");
    if (bulletin) {
      if (appended) links.appendChild(document.createTextNode(" · "));
      links.appendChild(bulletin);
      appended = true;
    }
    var archiveHref = safeUrl(data.archive_url) || BASE;
    var more = link(archiveHref, null, "More sermons →");
    if (more) {
      if (appended) links.appendChild(document.createTextNode(" · "));
      links.appendChild(more);
      appended = true;
    }
    if (appended) article.appendChild(links);

    container.appendChild(article);

    if (ACTIVITY_URL && audioUrl && !document.querySelector('script[src="' + ACTIVITY_URL + '"]')) {
      var tracker = document.createElement("script");
      tracker.defer = true;
      tracker.src = ACTIVITY_URL;
      document.head.appendChild(tracker);
    }
  }

  function mount(container) {
    var src = container.getAttribute("data-src") || BASE + "/latest.json";
    if (!safeUrl(src)) return;
    fetch(src, { credentials: "omit" })
      .then(function (response) {
        if (!response.ok) throw new Error("latest.json HTTP " + response.status);
        return response.json();
      })
      .then(function (data) {
        render(container, data);
      })
      .catch(function () {
        container.textContent = "";
        var article = el("article", "georg-latest georg-latest-card");
        article.setAttribute("aria-label", "Latest sermon");
        article.appendChild(
          el("p", "georg-latest-empty", "The latest sermon could not be loaded.")
        );
        container.appendChild(article);
      });
  }

  function start() {
    injectStyles();
    var containers = document.querySelectorAll("[data-georg-latest]");
    if (!containers.length) {
      /* No explicit mount point: insert right after this script tag. */
      var scripts = document.querySelectorAll('script[src*="embed/latest.js"]');
      var self = scripts.length ? scripts[scripts.length - 1] : null;
      if (self && self.parentNode) {
        var container = document.createElement("div");
        container.setAttribute("data-georg-latest", "");
        self.parentNode.insertBefore(container, self.nextSibling);
        containers = [container];
      }
    }
    for (var i = 0; i < containers.length; i++) {
      if (!containers[i].getAttribute("data-georg-mounted")) {
        containers[i].setAttribute("data-georg-mounted", "1");
        mount(containers[i]);
      }
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
"""


_LATEST_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Latest sermon — __ARCHIVE_TITLE__</title>
<link rel="stylesheet" href="__THEME_CSS__">
<style>
html, body { margin: 0; padding: 0; background: transparent; }
body { padding: 0.5rem; }
body.georg-transparent { background: transparent !important; }
</style>
</head>
<body>
<div data-georg-latest></div>
<script>
(function () {
  var params = new URLSearchParams(window.location.search);
  var target = document.querySelector("[data-georg-latest]");
  if (params.get("variant") === "minimal") {
    target.setAttribute("data-variant", "minimal");
  }
  if (params.get("bg") === "transparent") {
    document.body.classList.add("georg-transparent");
    document.body.style.background = "transparent";
  }
})();
</script>
<script src="latest.js" defer></script>
</body>
</html>
"""
