# SPDX-License-Identifier: AGPL-3.0-only
"""Pure-Python chunked inverted-index search for the static archive (ADR 0006 §9).

The build tokenizes transcript and metadata text, assigns each published sermon a
compact numeric document id, and writes postings into content-hashed immutable JSON
chunks selected by a stable hash of each term. The mutable short-TTL manifest at
`search/index.json` maps shard names to chunk keys plus a `vocabulary` lookup from
term to shard, so the client needs no SHA-256 implementation and old clients never
mix generations. The client downloads only the manifest and the chunks for its query
terms, intersects document ids locally, and ranks metadata matches above transcript
matches. There is no server-side component and no external dependency.
"""

import hashlib
import json
from typing import Any

from georg.modules.outputs.static_archive.render import tokenize

FIELD_METADATA = 1
"""Bit set on postings from title/preacher/series/scripture text."""
FIELD_TRANSCRIPT = 2
"""Bit set on postings from transcript/summary text."""

SEARCH_JS = r"""/* Georg static archive client-side search (vanilla JS, no dependencies). */
(function () {
  "use strict";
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
  var timer = null;
  function runSearch() {
    var query = terms(input.value);
    results.innerHTML = "";
    if (!query.length) return;
    Promise.all([manifest(), catalog()]).then(function (both) {
      var index = both[0], cat = both[1];
      if (!index || !cat) return;
      var vocab = index.vocabulary || {};
      var chunkKeys = {};
      query.forEach(function (t) {
        var shard = vocab[t];
        if (shard && index.chunks[shard]) chunkKeys[index.chunks[shard]] = true;
      });
      return Promise.all(Object.keys(chunkKeys).map(function (k) {
        return fetchJson(root + k);
      })).then(function (chunks) {
        var scores = {};
        var missing = false;
        var common = null;
        query.forEach(function (t) {
          var seen = {};
          chunks.forEach(function (chunk) {
            if (!chunk || !chunk.postings || !chunk.postings[t]) return;
            chunk.postings[t].forEach(function (p) {
              if (seen[p[0]]) return;
              seen[p[0]] = true;
              var weight = (p[1] & 1) ? 10 : 1;
              scores[p[0]] = (scores[p[0]] || 0) + weight;
            });
          });
          if (!Object.keys(seen).length) missing = true;
          /* AND semantics: a sermon must match every query term. */
          if (common === null) {
            common = seen;
          } else {
            Object.keys(common).forEach(function (doc) {
              if (!seen[doc]) delete common[doc];
            });
          }
        });
        if (missing) { results.innerHTML = "<li>No results.</li>"; return; }
        Object.keys(scores).forEach(function (doc) {
          if (!common || !common[doc]) delete scores[doc];
        });
        var docs = cat.sermons || [];
        var rows = Object.keys(scores).map(Number).sort(function (a, b) {
          return scores[b] - scores[a];
        }).slice(0, 20);
        if (!rows.length) { results.innerHTML = "<li>No results.</li>"; return; }
        results.innerHTML = rows.map(function (id) {
          var doc = docs[id];
          if (!doc) return "";
          var meta = [doc.service_date, doc.preacher].filter(Boolean).join(" · ");
          return '<li><a href="' + escapeHtml(doc.url) + '">' +
            escapeHtml(doc.title || "Untitled sermon") + "</a>" +
            (meta ? ' <span class="meta">' + escapeHtml(meta) + "</span>" : "") +
            "</li>";
        }).join("");
      });
    });
  }
  input.addEventListener("input", function () {
    if (timer) clearTimeout(timer);
    timer = setTimeout(runSearch, 200);
  });
})();
"""


def search_js() -> bytes:
    """The immutable client-side search script."""
    return SEARCH_JS.encode()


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
                meta.get("preacher") or "",
                meta.get("series") or "",
                meta.get("occasion") or "",
                " ".join(meta.get("scripture") or []),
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
