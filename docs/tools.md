# Tool reference

Four tools: one read, three writes. All operate on the ten portfolio files, addressed by
stem (no `.md`).

Valid names: `identity`, `role-and-responsibilities`, `goals-and-priorities`,
`domain-knowledge`, `communication-style`, `preferences-and-constraints`,
`operational-rules`, `ai-assistant-instructions`, `tools-and-systems`, `current-projects`.

An unknown name raises with the valid list. Empty content is rejected on every write.

The tools carry the standard MCP hints, so an app can tell them apart:
`get_personal_context` only reads, `append_to_context` only adds, and the other two replace
text.

The server also sends short instructions when an app connects: what this context is, when to
read it, and when to skip it. Claude Code puts them in front of the model at the start of a
session, before it loads any tool, and
[cuts them at 4,096 characters](https://code.claude.com/docs/en/mcp#for-mcp-server-authors).
They are `INSTRUCTIONS` in `server.py`. An app reads them, and the tool list, when it
connects. A session that is open during a deploy keeps the old ones until it is restarted.

---

## Addressing

Two address forms, used by both reads and writes:

| Address | Resolves to |
|---------|-------------|
| `identity` | The whole file |
| `operational-rules#deploy-only-from-a-clean-committed-source` | One subsection |

**Slugs** are derived from heading text: lowercased, every run of non-alphanumeric
characters collapsed to a single hyphen, ends trimmed. `### 4. Prod data mutations follow
dry-run → review → snapshot → apply` becomes
`4-prod-data-mutations-follow-dry-run-review-snapshot-apply`. You never compute these by
hand — the index lists them.

**A subsection** runs from its heading line to the next heading of equal-or-higher level,
or end of file. So an `##` section includes all its `###` children; addressing a `###`
gets just that child.

---

## `get_personal_context(section="")`

Three modes.

**No argument — the index.** Returns `identity` in full and the rule for starting a session,
plus for every other file: its size, the day it was last saved, a one-line summary, and every
addressable heading slug, nested by level. It does *not* return the portfolio; that's the
point. Start here, then pull what the task needs.

```
### operational-rules  (29.0K chars, last saved 2026-05-14)
Rules that shape how the operator works across projects. The Global Principles…
Subsections:
  - operational-rules#global-principles
    - operational-rules#1-deploy-only-from-a-clean-committed-source
    …
```

All ten files are fetched concurrently to build it. A file that is empty or can't be read is
listed as such, with the reason, and the rest of the index still works.

- **The start rule** is the text under the heading "At the start of every session" in
  `ai-assistant-instructions`, at any level and with or without a number in front. Keep it
  short: a longer one is cut at 2,000 characters, with a pointer to the rest. If the heading
  is missing, doubled, or has no text, or the file can't be read, the index says so.
- **The date** is the day (UTC) of the file's last save, as S3 gives it with that same read. If
  S3 gives none, it says `save date unknown`. Saving the same text again also changes the date.
- **`read this one by heading`** marks a file whose whole text would be over 50,000 characters.
  Claude Code puts an answer that long in a file instead of the chat.

The summary line is the first non-blank line that isn't a heading, blockquote, rule, or
table row — so the first sentence of each file is load-bearing. Open files with a plain
descriptive sentence rather than a bullet.

The other two modes start with a version line, described under [Versions](#versions).

**`section="<name>"`** — the whole file.

**`section="<name>#<heading>"`** — one subsection. Matching tries slug equality first,
then falls back to a slug *substring* match, so `operational-rules#deploy` finds the
deploy rule. If more than one heading fits, it raises rather than guess. A
miss raises with the available slugs listed, which makes recovery a one-shot retry.

A heading with no Latin letters or digits is addressed by its own text, with hyphens for
spaces: `## 日本語` is `#日本語`.

---

## Versions

Reading a file or a subsection returns one extra line at the top:

```
<!-- version: 1a2b3c4d5e6f -->
```

It is a fingerprint of the text below it, and it is not part of the file. The two
writes that replace text, `update_subsection` and `update_context`, need it back as
`expected_version`. If the text has changed since that read, the write raises and saves
nothing. Read again, redo the change on the new text, and send the new version.

- A subsection's version covers only that subsection, its child headings included. Edits
  elsewhere in the file don't get in the way.
- Each of those writes returns the new version, so a second edit needs no second read.
- A client whose tool list predates `expected_version` can leave the version line at the
  top of `content` instead. Writes take that one line off before saving. It is checked
  too, since old text sent with a fresh version is still old text.
- A version line anywhere below the first line is saved as ordinary text. When building
  content from several reads, leave their version lines out.
- If a file's own first line looks like a version line, take off only the line the read
  added, and send the version in `expected_version`.
- `append_to_context` takes the top line off only if it still matches the text below it,
  which means it was copied straight from a read. Otherwise it is saved as ordinary text.
  It also matches if the copy lost its last line break or got Windows line endings. It may
  not if the file itself has those, or starts or ends with blank lines.
- Not caught: a file whose own first line is the version line of an older state of that
  same file. An old copy sent with the newest version is then accepted.

---

## What a write refuses

Each of these raises and saves nothing:

- **Losing a heading.** `update_subsection` and `update_context` name the headings the new
  text would drop. A heading's section includes every smaller heading under it, so send
  those back too. To remove or rename one on purpose, pass `allow_removal=true`. The
  reply then names the headings that went.
- **Shrinking a file a lot.** `update_context` refuses to make a file over 30% shorter
  without `allow_removal=true`. It usually means the text was cut off.
- **A code block that never closes**, in any write, or one that another block opens in
  (a line such as ` ```sh `). Either one usually means a closing line is missing, which can
  hide the headings after it. The error gives the line. To show ` ``` ` lines inside a
  block, put a longer fence around it. `allow_removal` does not override this one.
- **Pairing up with an old stray fence.** If the file already has a block that never closes,
  new text with a code block could pair up with it and hide headings. The error gives the
  line to fix first.
- **Gluing text onto a fence or a heading.** `append_to_context` refuses a `separator` that
  would break a code block or change a heading where the two texts meet.
- **A second heading with the same address**, when `update_subsection` would add one to the
  section it replaces. Neither could be read or edited by its address afterwards. Two equal
  headings elsewhere in a file are allowed, and the reply says so.
- **A setting the tool doesn't have**, such as `dry_run`. There is no dry run. The read tool
  refuses these too.

Not caught: text that loses less than 30% and no heading. `update_subsection` has no size
check either, so its reply gives the old and new size. Look at it.

A `#` line inside a fenced code block is text, not a heading. Only headings that start with
`#` at the very start of the line count, so losing an indented or underlined one is not
noticed. Code blocks are found by simple rules that differ from full Markdown in rare cases,
such as a block that only its list item ends. A write may then be refused, or a `#` line
read as a heading when it is not, but no text is dropped without a word.

---

## Size budgets

Each file has a size budget, in characters: 45,000 for `operational-rules` and
`ai-assistant-instructions`, and 20,000 for every other file. They are set in `SIZE_BUDGETS`
in `server.py`.

A save that leaves a file over its budget still works. Its reply gives the size and the
budget. It asks the assistant to tell you once in the chat, to offer to shorten the file, and
to remove nothing without your yes. It also asks it to give you the text it cuts. The reply
comes with every save until the file is back under.

The budgets don't keep a file small, they only say when it isn't. A file within its budget is
under the 50,000 characters where the index says to read by heading.

---

## `update_subsection(name, heading, content, expected_version, allow_removal=false)`

Replaces one subsection in place. The write mirror of `get_personal_context("name#heading")`,
and **the write you should reach for by default**.

```python
update_subsection(
    name="operational-rules",
    heading="7-personal-data-never-enters-any-shared-git-host",
    content="### 7. Personal data never enters any shared git host\n\n...",
    expected_version="1a2b3c4d5e6f",
)
```

Five guards, all deliberate:

- **The version must be current.** See [Versions](#versions). The version of a whole-file
  read also works, as long as nothing in the file has changed. It is needed when the
  replacement adds another heading of the same or a higher level.
- **Exact slug match only.** No substring fallback. Convenient for reading, unacceptable
  for a destructive write.
- **Ambiguity raises.** If two headings share a slug, it refuses rather than picking one.
- **The replacement must open with the same heading** — same level, same slug. This
  catches the failure where a model returns just the body and silently deletes the
  heading, or re-levels it and breaks its address. To rename or re-level, use
  `update_context`.
- **No smaller heading may go missing** unless `allow_removal=true` says so. See
  [What a write refuses](#what-a-write-refuses).

Inter-section spacing is normalized to one blank line, so repeated writes are idempotent
rather than slowly accreting whitespace. Line endings in `content` are changed to
the ones the file uses.

---

## `update_context(name, content, expected_version, allow_removal=false)`

Full-file replace. Use for restructuring, renaming headings, or changing heading levels —
the things `update_subsection` refuses to do.

It replaces everything, with no merge and no diff. Read the file first: the write is
refused if anything in the file has changed since that read, or if the new text
[loses a heading or much of the file](#what-a-write-refuses). Renaming a heading counts as
losing one, so it needs `allow_removal=true`. Enable S3 bucket versioning; it's the only
undo.

---

## `append_to_context(name, content, separator="\n\n")`

Appends to the end of a file. Fetches, concatenates, writes back. Needs no version: if
another client writes at the same moment, it reads again and both entries are kept.

Useful for genuinely additive entries — a new project block, a new rule at the bottom of
a list. **Not** for revising something that already exists: appending a correction leaves
the file's bottom contradicting its top, and readers have to reconstruct current state
from a pile of dated updates. That's what `update_subsection` is for.

Rule of thumb: appending a heading that starts with "UPDATE:" means you wanted
`update_subsection`.

---

## Cache behavior

Reads go through a process-level `{key: (etag, content)}` cache that survives warm Lambda
invocations. Cached keys are re-fetched with `If-None-Match`; S3 answers unchanged objects
with a 304 (~5ms) instead of a body (~30ms).

All three writes invalidate the key they touch, so a read-after-write in the same or a
later invocation sees the new content. So does one in any other warm container, because every
read asks S3 first.

---

## Errors

| Condition | Behavior |
|---|---|
| Unknown section name | Raises, lists all ten valid names |
| Unknown heading | Raises, lists every available slug in that file |
| Heading that fits more than one | Raises; names them, or says to read the whole file |
| Replacement heading mismatch | Raises; states the required level and text |
| Empty content | Raises |
| No `expected_version` on a replacing write | Raises; nothing saved |
| Text changed since it was read | Raises; nothing saved. Read again and redo the change |
| File keeps changing during a write (6 tries), or S3 is slow (8s) | Raises; nothing saved |
| S3 gave no clear answer (timeout, 5xx, or a lost reply) | Raises if it can't settle it; says the write may or may not have been saved |
| Missing/wrong bearer token | HTTP 401 before any tool runs |
| `GET /mcp` | HTTP 405 — server-push is unsupported; clients use POST-only |
