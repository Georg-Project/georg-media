# Architecture Decision Records

Each significant decision gets a short record: `NNNN-title.md` with **Status**, **Context**, **Decision**, and **Consequences**. Records are not edited after acceptance; a later record supersedes an earlier one.

## Provenance rules (Architect Charter v1.4.0)

- Each record includes the **alternatives considered** and why each rejected alternative was rejected, not only the outcome.
- Rejected, withdrawn, and superseded records are **retained** in this directory; they are never deleted.
- IDs (`NNNN`) are **never reused**. When a proposal is folded into another record, its entry stays as a withdrawal pointing to the record that absorbed it. A later reversal links back to its predecessor.
- At the decision it governs, label each consequential decision `owner-approved` or `delegated`, with the authority, date, and durable source where available; missing provenance is marked `unknown`.
- Unresolved questions are tracked in [`../open-questions.md`](../open-questions.md) and linked to the governing decision once answered.

## Index

- [0001. Modular monolith](0001-modular-monolith.md)
- [0002. Licensing](0002-licensing.md)
- [0003. One instance per church](0003-one-instance-per-church.md)
- [0004. Configurable inputs & outputs](0004-configurable-inputs-outputs.md)
- [0005. UI-managed WordPress single sign-on (SSO)](0005-ui-managed-wordpress-sso.md)
- [0006. Static sermon archive](0006-static-sermon-archive.md)
- [0007. S3-compatible (R2) storage & legacy sermon import](0007-s3-compatible-r2-and-legacy-sermon-import.md)
- [0008. UI-managed OIDC sign-in (Georg Platform & custom IdPs)](0008-ui-managed-oidc-sign-in.md)
- [0009. Scripture overlap search replaces Scripture browse pages](0009-scripture-search-overlap.md)
- [0010. Dial-a-Sermon is a stateless static-manifest Lambda companion](0010-dial-a-sermon.md)
- [0011. Video archiving and BYO video publishing](0011-video-archiving-and-byo-publishing.md)
