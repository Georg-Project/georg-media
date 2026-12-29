# SPDX-License-Identifier: AGPL-3.0-only
"""Pure-Python chunked inverted-index search for the static archive (ADR 0006 §9).

The build tokenizes transcript and metadata text, assigns each published sermon a
compact numeric document id, and writes postings into content-hashed immutable JSON
chunks selected by a stable hash of each term. The mutable short-TTL manifest at
`search/index.json` maps shard names to chunk keys plus a `vocabulary` lookup from
term to shard, so the client needs no SHA-256 implementation and old clients never
mix generations. The client downloads only the manifest and the chunks for its query
terms, intersects document ids locally, and orders matching sermons newest first.
There is no server-side component and no external dependency.
"""

import hashlib
import json
from typing import Any

from georg.modules.outputs.static_archive.render import display_title, effective_occasion, tokenize
from georg.modules.outputs.static_archive.scripture import BOOK_NUMBERS

FIELD_METADATA = 1
"""Bit set on postings from title/preacher/occasion/scripture/topic text."""
FIELD_TRANSCRIPT = 2
"""Bit set on postings from transcript/summary text."""

SEARCH_JS_TEMPLATE = r"""/* Georg static archive client-side search and deferred audio playback. */
(function () {
  "use strict";

  if (
    window.location &&
    window.location.pathname &&
    window.location.pathname.endsWith("/index.html") &&
    (!window.location.protocol ||
      window.location.protocol === "http:" ||
      window.location.protocol === "https:") &&
    typeof fetch === "function"
  ) {
    var cleanPath = window.location.pathname.slice(0, -10);
    var search = window.location.search || "";
    var hash = window.location.hash || "";
    if (!hash && search && new URLSearchParams(search).has("q")) {
      hash = "#" + search.slice(1);
      search = "";
    }
    fetch(cleanPath, { method: "HEAD" })
      .then(function (resp) {
        if (resp && resp.ok) window.location.replace(cleanPath + search + hash);
      })
      .catch(function () {});
  }

  /* One shared audio element for every compact listing row. Its src is assigned
     only after an explicit Play click, so listing pages download no audio bytes. */
  var sharedAudio = null;
  var currentButton = null;
  function resetButton(button) {
    if (!button) return;
    button.classList.remove("playing");
    button.textContent = "Play";
    var base = button.getAttribute("data-base-label");
    if (base) button.setAttribute("aria-label", base);
  }
  function setPlayingButton(button) {
    if (!button) return;
    if (!button.getAttribute("data-base-label")) {
      button.setAttribute("data-base-label", button.getAttribute("aria-label") || "Play sermon");
    }
    currentButton = button;
    button.classList.add("playing");
    button.textContent = "Pause";
    button.setAttribute(
      "aria-label",
      (button.getAttribute("data-base-label") || "Play sermon").replace(/^Play/, "Pause")
    );
  }
  function syncPlayingButton() {
    if (!sharedAudio || sharedAudio.paused) return;
    var activeSrc = sharedAudio.getAttribute("src");
    if (!activeSrc) return;
    if (currentButton && document.contains(currentButton) &&
        currentButton.getAttribute("data-audio-src") === activeSrc) {
      setPlayingButton(currentButton);
      return;
    }
    var buttons = document.querySelectorAll(".play-button[data-audio-src]");
    for (var i = 0; i < buttons.length; i++) {
      if (buttons[i].getAttribute("data-audio-src") === activeSrc) {
        setPlayingButton(buttons[i]);
        return;
      }
    }
  }
  function player() {
    if (!sharedAudio) {
      sharedAudio = document.createElement("audio");
      sharedAudio.preload = "none";
      /* Inserted hidden so document-level activity tracking observes playback
         events; a detached element's events never reach document listeners. */
      sharedAudio.hidden = true;
      if (document.body) document.body.appendChild(sharedAudio);
      sharedAudio.addEventListener("ended", function () {
        if (sharedAudio.paused || sharedAudio.ended) {
          resetButton(currentButton);
          currentButton = null;
        }
      });
      sharedAudio.addEventListener("pause", function () {
        if (sharedAudio.paused) resetButton(currentButton);
      });
      sharedAudio.addEventListener("play", function () {
        syncPlayingButton();
      });
    }
    return sharedAudio;
  }
  document.addEventListener("click", function (event) {
    var target = event.target;
    if (target && target.nodeType === 3) target = target.parentNode;
    if (!target || !target.closest) return;
    var button = target.closest(".play-button[data-audio-src]");
    if (!button) return;
    event.preventDefault();
    var audio = player();
    var src = button.getAttribute("data-audio-src");
    var detachedActive = !currentButton || !document.contains(currentButton);
    if (
      !audio.paused &&
      (currentButton === button || (detachedActive && audio.getAttribute("src") === src))
    ) {
      audio.pause();
      resetButton(currentButton);
      resetButton(button);
      currentButton = null;
      return;
    }
    if (currentButton && currentButton !== button) {
      audio.pause();
      resetButton(currentButton);
    }
    if (audio.getAttribute("src") !== src) audio.setAttribute("src", src);
    var trackingAttrs = [
      "data-georg-sermon-key",
      "data-georg-sermon-title",
      "data-georg-sermon-date",
      "data-georg-source"
    ];
    for (var ai = 0; ai < trackingAttrs.length; ai++) {
      var attrValue = button.getAttribute(trackingAttrs[ai]);
      if (attrValue) audio.setAttribute(trackingAttrs[ai], attrValue);
    }
    setPlayingButton(button);
    var played = audio.play();
    if (played && played.catch) played.catch(function () {
      resetButton(button);
      currentButton = null;
    });
  });


  var BOOK_NUMBERS = __BOOK_NUMBERS__;
  var BOOK_KEYS = Object.keys(BOOK_NUMBERS).sort(function (a, b) { return b.length - a.length; });
  var SINGLE_CHAPTER_BOOKS = {31:true,57:true,63:true,64:true,65:true};
  function compactScripture(text) {
    return String(text)
      .replace(/(\d)\s*\.\s*(\d)/g, "$1:$2")
      .replace(/(\d)\s+(\d)/g, "$1:$2")
      .replace(/[\u2010\u2011\u2012\u2013\u2014\u2212]/g, "-")
      .toLowerCase()
      .replace(/[^a-z0-9:\-+,]/g, "");
  }
  function bookMatch(text) {
    var compact = compactScripture(text);
    for (var i = 0; i < BOOK_KEYS.length; i++) {
      var key = BOOK_KEYS[i];
      if (compact.indexOf(key) === 0) return [BOOK_NUMBERS[key], compact.slice(key.length)];
    }
    return null;
  }
  function startsWithBook(text) {
    var matched = bookMatch(text);
    return !!(matched && (!matched[1] || /^[0-9]/.test(matched[1])));
  }
  function isWholeBookQuery(text) {
    return Object.prototype.hasOwnProperty.call(
      BOOK_NUMBERS, compactScripture(String(text).trim())
    );
  }
  function splitReferenceText(text) {
    var references = [];
    String(text).split(";").forEach(function (semicolonPart) {
      var current = "";
      semicolonPart.split(",").forEach(function (rawPiece) {
        var piece = rawPiece.trim();
        if (!piece) return;
        if (current && startsWithBook(piece)) {
          references.push(current.trim());
          current = piece;
        } else {
          current = current ? current + ", " + piece : piece;
        }
      });
      if (current) references.push(current.trim());
    });
    return references;
  }
  function scriptureRange(book, startChapter, startVerse, endChapter, endVerse) {
    if (endChapter < startChapter ||
        (endChapter === startChapter && endVerse < startVerse)) return null;
    return [book * 1000000 + startChapter * 1000 + startVerse,
      book * 1000000 + endChapter * 1000 + endVerse];
  }
  function validChapter(value) {
    return value >= 1 && value <= 999;
  }
  function validVerse(value) {
    return value >= 0 && value <= 999;
  }
  function parseNumberedPart(book, rest) {
    if (!rest) return scriptureRange(book, 1, 1, 999, 999);
    var numbers = /^(\d+)(?::(\d+)[a-z]?)?(?:-(\d+)(?::(\d+)[a-z]?)?)?$/.exec(rest);
    if (!numbers) return null;
    var chapter = Number(numbers[1]);
    var verse = numbers[2] === undefined ? null : Number(numbers[2]);
    var endChapter = numbers[3] === undefined ? null : Number(numbers[3]);
    var endVerse = numbers[4] === undefined ? null : Number(numbers[4]);
    if (!validChapter(chapter)) return null;
    if (verse === null && endChapter === null) {
      if (SINGLE_CHAPTER_BOOKS[book] && chapter > 1) {
        return scriptureRange(book, 1, chapter, 1, chapter);
      }
      return scriptureRange(book, chapter, 1, chapter, 999);
    }
    if (verse !== null && endChapter === null) {
      if (!validVerse(verse)) return null;
      return scriptureRange(book, chapter, verse, chapter, verse);
    }
    if (endChapter === null) return null;
    if (verse === null && endVerse === null) {
      if (SINGLE_CHAPTER_BOOKS[book]) {
        if (!validVerse(endChapter)) return null;
        return scriptureRange(book, 1, chapter, 1, endChapter);
      }
      if (!validChapter(endChapter)) return null;
      return scriptureRange(book, chapter, 1, endChapter, 999);
    }
    if (verse !== null && endVerse === null) {
      if (!validVerse(verse) || !validVerse(endChapter)) return null;
      return scriptureRange(book, chapter, verse, chapter, endChapter);
    }
    if (!validChapter(endChapter)) return null;
    if (verse === null && endVerse !== null) {
      if (!validVerse(endVerse)) return null;
      return scriptureRange(book, chapter, 1, endChapter, endVerse);
    }
    if (!validVerse(verse) || !validVerse(endVerse)) return null;
    return scriptureRange(book, chapter, verse, endChapter, endVerse);
  }
  function encodedEndChapter(range) {
    return Math.floor((range[1] % 1000000) / 1000);
  }
  function parseReferenceParts(text) {
    var matched = bookMatch(String(text).trim());
    if (!matched) return [];
    var book = matched[0], segments = matched[1].split(",");
    var first = parseNumberedPart(book, segments[0]);
    if (!first) return [];
    var parsed = [first];
    var currentChapter = encodedEndChapter(first);
    for (var i = 1; i < segments.length; i++) {
      var segment = segments[i], continued = null;
      if (!segment) return [];
      if (segment.indexOf(":") !== -1) {
        continued = parseNumberedPart(book, segment);
      } else {
        var verseList = /^(\d+)[a-z]?(?:-(\d+)[a-z]?)?$/.exec(segment);
        if (!verseList) return [];
        var start = Number(verseList[1]);
        var end = verseList[2] === undefined ? start : Number(verseList[2]);
        if (!validVerse(start) || !validVerse(end)) return [];
        continued = scriptureRange(book, currentChapter, start, currentChapter, end);
      }
      if (!continued) return [];
      parsed.push(continued);
      currentChapter = encodedEndChapter(continued);
    }
    return parsed;
  }
  function parseReferences(text) {
    var parsed = [];
    splitReferenceText(text).forEach(function (reference) {
      parseReferenceParts(reference).forEach(function (value) { parsed.push(value); });
    });
    return parsed;
  }
  function rangesOverlap(a, b) {
    return a[0] <= b[1] && b[0] <= a[1];
  }
  function scriptureMatches(doc, references) {
    var ranges = doc.scripture_ranges || [];
    return references.some(function (wanted) {
      return ranges.some(function (actual) { return rangesOverlap(wanted, actual); });
    });
  }
  function newestFirst(ids, docs) {
    return ids.sort(function (a, b) {
      var da = docs[a] || {}, db = docs[b] || {};
      var dateA = da.service_date || "", dateB = db.service_date || "";
      if (dateA !== dateB) return dateB.localeCompare(dateA);
      return String(da.slug || "").localeCompare(String(db.slug || ""));
    });
  }

  var input = document.getElementById("search-input");
  var results = document.getElementById("search-results");
  if (!input || !results) return;
  var root = "../";
  var manifestPromise = null;
  var catalogPromise = null;
  function fetchJson(url) {
    return fetch(url).then(function (r) { return r.ok ? r.json() : null; });
  }
  function manifest() {
    if (!manifestPromise) manifestPromise = fetchJson(root + "search/index.json");
    return manifestPromise;
  }
  function catalog() {
    if (!catalogPromise) catalogPromise = fetchJson(root + "catalog.json");
    return catalogPromise;
  }
  function terms(query) {
    var normalized = query.normalize("NFKD").replace(/[̀-ͯ]/g, "").toLowerCase();
    return (normalized.match(/[a-z0-9]+/g) || []).slice(0, 8);
  }
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function link(url, label) {
    if (!url) return escapeHtml(label || "");
    return '<a href="' + escapeHtml(url) + '">' + escapeHtml(label || "") + '</a>';
  }
  function renderEntry(doc) {
    var title = doc.display_title || doc.title || doc.occasion || doc.service_date || "Sermon";
    var details = [];
    if (doc.service_date) details.push(link(doc.year_url, doc.service_date));
    if (doc.preacher) details.push(link(doc.preacher_url, doc.preacher));
    if (doc.occasion) details.push(link(doc.occasion_url, doc.occasion));
    (doc.scripture_links || []).forEach(function (ref) {
      details.push(link(ref.url, ref.label));
    });
    var tracking = "";
    if (doc.audio_url) {
      var sermonKey = doc.slug || doc.url || "";
      tracking = ' data-georg-sermon-key="' + escapeHtml(sermonKey) + '"' +
        ' data-georg-sermon-title="' + escapeHtml(title) + '"' +
        ' data-georg-sermon-date="' + escapeHtml(doc.service_date || "") + '"' +
        ' data-georg-source="archive"';
    }
    var play = doc.audio_url ?
      '<button type="button" class="play-button" data-audio-src="' +
      escapeHtml(doc.audio_url) + '"' +
      tracking + ' aria-label="Play ' + escapeHtml(title) + '">Play</button>' :
      '<span class="play-button-spacer" aria-hidden="true"></span>';
    var teaser = doc.teaser ? '<p class="teaser">' + escapeHtml(doc.teaser) + '</p>' : "";
    var topics = (doc.topic_links || []).map(function (topic) {
      return '<a class="topic-chip" href="' + escapeHtml(topic.url) + '">' +
        escapeHtml(topic.label) + '</a>';
    }).join("");
    return '<li class="sermon-entry"><div class="entry-main">' + play +
      '<div class="entry-text"><h2 class="entry-title">' + link(doc.url, title) + '</h2>' +
      (details.length ? '<p class="meta entry-meta">' + details.join(" · ") + '</p>' : "") +
      teaser + (topics ? '<p class="topic-chips">' + topics + '</p>' : "") +
      '</div></div></li>';
  }
  var timer = null;
  var searchSeq = 0;
  function runSearch() {
    var seq = ++searchSeq;
    var query = terms(input.value);
    if (!query.length) {
      results.innerHTML = "";
      return;
    }
    var scriptureQuery = parseReferences(input.value);
    Promise.all([manifest(), catalog()]).then(function (both) {
      if (seq !== searchSeq) return;
      var index = both[0], cat = both[1];
      if (!index || !cat) return;
      var docs = cat.sermons || [];
      var scriptureIds = [];
      if (scriptureQuery.length) {
        docs.forEach(function (doc, id) {
          if (scriptureMatches(doc, scriptureQuery)) scriptureIds.push(id);
        });
      }
      var vocab = index.vocabulary || {};
      var chunkKeys = {};
      query.forEach(function (t) {
        var shard = vocab[t];
        if (shard && index.chunks[shard]) chunkKeys[index.chunks[shard]] = true;
      });
      return Promise.all(Object.keys(chunkKeys).map(function (k) {
        return fetchJson(root + k);
      })).then(function (chunks) {
        if (seq !== searchSeq) return;
        var missing = false;
        var common = null;
        query.forEach(function (t) {
          var seen = {};
          chunks.forEach(function (chunk) {
            if (!chunk || !chunk.postings || !chunk.postings[t]) return;
            chunk.postings[t].forEach(function (p) { seen[p[0]] = true; });
          });
          if (!Object.keys(seen).length) missing = true;
          if (common === null) {
            common = seen;
          } else {
            Object.keys(common).forEach(function (doc) {
              if (!seen[doc]) delete common[doc];
            });
          }
        });
        var combined = {};
        scriptureIds.forEach(function (id) { combined[id] = true; });
        var includeKeywords = !scriptureQuery.length || isWholeBookQuery(input.value);
        if (!missing && includeKeywords) {
          Object.keys(common || {}).forEach(function (id) { combined[id] = true; });
        }
        var rows = newestFirst(Object.keys(combined).map(Number), docs);
        if (!scriptureQuery.length) rows = rows.slice(0, 20);
        if (!rows.length) { results.innerHTML = "<li>No results.</li>"; return; }
        results.innerHTML = rows.map(function (id) {
          return docs[id] ? renderEntry(docs[id]) : "";
        }).join("");
        syncPlayingButton();
      });
    });
  }
  input.addEventListener("input", function () {
    if (timer) clearTimeout(timer);
    timer = setTimeout(runSearch, 200);
  });
  function readQueryParam() {
    var hash = window.location.hash ? window.location.hash.slice(1) : "";
    return new URLSearchParams(hash).get("q")
      || new URLSearchParams(window.location.search).get("q")
      || "";
  }
  var initialQuery = readQueryParam();
  if (initialQuery) {
    input.value = initialQuery;
    runSearch();
  }
  if (window.addEventListener) {
    window.addEventListener("hashchange", function () {
      var q = readQueryParam();
      if (q !== input.value) {
        input.value = q;
        runSearch();
      }
    });
  }
})();
"""


def search_js() -> bytes:
    """The immutable client-side search and deferred-audio script."""
    script = SEARCH_JS_TEMPLATE.replace(
        "__BOOK_NUMBERS__", json.dumps(BOOK_NUMBERS, sort_keys=True, separators=(",", ":"))
    )
    return script.encode()


def term_shard(term: str) -> str:
    """Stable shard key for a normalized term: first byte of its SHA-256."""
    return hashlib.sha256(term.encode()).hexdigest()[:2]


def build_chunks(
    states: list[dict[str, Any]],
) -> tuple[dict[str, tuple[bytes, str]], dict[str, str]]:
    """Build content-hashed search chunks for published states.

    Returns `(chunks, vocabulary)` where chunks maps shard name to
    `(chunk_bytes, sha256_hex)` and vocabulary maps each indexed term to its shard.
    Deterministic for fixed input.
    """
    ordered = sorted(states, key=lambda s: s.get("slug") or "")
    postings: dict[str, dict[int, int]] = {}
    for doc_id, state in enumerate(ordered):
        meta = state.get("metadata") or {}
        metadata_text = " ".join(
            str(part)
            for part in [
                meta.get("title") or "",
                display_title(state)[0],
                meta.get("preacher") or "",
                effective_occasion(meta) or "",
                " ".join(meta.get("scripture") or []),
                " ".join(meta.get("topics") or []),
            ]
        )
        transcript_text = " ".join(
            part for part in [state.get("summary") or "", state.get("transcript_markdown") or ""]
        )
        seen: dict[str, int] = {}
        for token in tokenize(metadata_text):
            seen[token] = seen.get(token, 0) | FIELD_METADATA
        for token in tokenize(transcript_text):
            seen[token] = seen.get(token, 0) | FIELD_TRANSCRIPT
        for token, fields in seen.items():
            postings.setdefault(token, {})[doc_id] = fields

    shards: dict[str, dict[str, list[list[int]]]] = {}
    for token in sorted(postings):
        shard = term_shard(token)
        entry = [[doc, fields] for doc, fields in sorted(postings[token].items())]
        shards.setdefault(shard, {})[token] = entry

    chunks: dict[str, tuple[bytes, str]] = {}
    vocabulary: dict[str, str] = {}
    for shard, terms in sorted(shards.items()):
        payload = {"schema": 1, "postings": terms}
        raw = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        chunks[shard] = (raw, hashlib.sha256(raw).hexdigest())
        for token in terms:
            vocabulary[token] = shard

    return chunks, vocabulary


def manifest_json(
    chunks: dict[str, tuple[bytes, str]],
    vocabulary: dict[str, str],
    document_count: int,
) -> bytes:
    """The mutable short-TTL manifest at `search/index.json`."""
    chunk_map = {
        shard: f"assets/search/{digest}.json" for shard, (_, digest) in sorted(chunks.items())
    }
    payload = {
        "schema": 1,
        "chunks": chunk_map,
        "documents": document_count,
        "vocabulary": {term: vocabulary[term] for term in sorted(vocabulary)},
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
