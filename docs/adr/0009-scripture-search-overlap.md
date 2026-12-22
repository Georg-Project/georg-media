# 0009. Scripture overlap search replaces Scripture browse pages

**Status:** Accepted

**Provenance:** owner-approved, 2026-12-22, Xan's archive feedback requesting generated sermon headings, individually clickable Scripture references, overlap matching, and removal of the unhelpful Scripture index page.

## Context

ADR 0006 expected static Scripture index pages grouped by normalized references. In use, those pages were not helpful: combined references such as `Isaiah 40:1-11, Matthew 11:2-11` were treated as one entry, exact-reference grouping did not connect overlapping lectionary citations, and a bare alphabetical list of references gave visitors little useful orientation. Untitled sermons whose headings reused the liturgical occasion also hid the occasion link, making it impossible to browse other sermons for the same occasion.

## Decision

This record partially supersedes ADR 0006 §4 item 3 for Scripture browsing and discovery.

1. Missing or redundant sermon titles are rendered as descriptive generated headings such as `Sermon for Third Sunday in Advent`; the occasion remains a separate clickable metadata facet rather than being consumed by the heading.
2. Scripture metadata is split into independent references at semicolons and at commas followed by another Bible book, while same-book continuations such as `John 3:16, 18` remain one displayed reference.
3. Each displayed reference links to the archive search page with that reference as its query. The static catalog carries inclusive numeric verse spans for every parseable reference.
4. The browser search recognizes canonical Bible book names and common abbreviations for whole books, chapters, verses, same-chapter ranges, cross-chapter ranges, and single-chapter-book verse ranges. A Scripture query matches every sermon whose inclusive verse span overlaps the query span, rather than requiring exact equality.
5. The `/scripture/` browse axis and navigation entry are removed. The prefix remains inside the managed cleanup boundary so pages from prior generations are deleted on rebuild.
6. The main search page explicitly invites Scripture queries.

## Alternatives considered

- **Keep exact-reference browse pages.** Rejected: exact strings fragment overlapping lectionary citations and the owner found the resulting index unhelpful.
- **Expand references client-side into every individual verse token.** Rejected: it multiplies index size and still handles ranges less directly than inclusive numeric intervals.
- **Use an external Bible parser dependency.** Rejected: the archive needs a small deterministic canonical-66-book parser, and adding a runtime dependency is not justified for this narrow grammar.

## Consequences

Scripture discovery requires JavaScript because overlap matching happens in the client-side search. Pages remain useful without JavaScript, but Scripture links then navigate to the search page without executing the query. Malformed or unrecognized references still participate in ordinary text search but produce no numeric span. The parser is intentionally conservative and independent of processor modules, preserving the static archive output boundary.
