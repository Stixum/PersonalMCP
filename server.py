"""
Personal MCP Server — Lambda handler

Serves 10 personal context portfolio files from S3 as MCP tools.
Auth is handled by BearerAuthMiddleware (custom ASGI, constant-time compare).
Transport: Streamable HTTP via Mangum (BUFFERED Lambda Function URL).

Environment variables required:
  MCP_BEARER_TOKEN  - bearer token for all MCP clients
  S3_BUCKET         - S3 bucket name containing the 10 .md files
"""

import asyncio
import hashlib
import logging
import os
import random
import re
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.utils import parsedate_to_datetime

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import ValidationError, model_validator

from auth import BearerAuthMiddleware

PORTFOLIO_FILES = [
    "identity",
    "role-and-responsibilities",
    "goals-and-priorities",
    "domain-knowledge",
    "communication-style",
    "preferences-and-constraints",
    "operational-rules",
    "ai-assistant-instructions",
    "tools-and-systems",
    "current-projects",
]

# The most characters each file should have. A save that goes over still works, and its reply
# says so. Rules add up over time, so the two files that hold them get more room. Every budget
# is under _LONGEST_ANSWER.
RULE_FILES = ("operational-rules", "ai-assistant-instructions")
SIZE_BUDGETS = dict.fromkeys(PORTFOLIO_FILES, 20_000) | dict.fromkeys(RULE_FILES, 45_000)

# Sent to every client when it connects. Claude Code shows it at the start of each session,
# before any tool is loaded, and cuts it at 4,096 characters. This repo is public: generic
# words only.
INSTRUCTIONS = """\
This server holds the user's own standing context and instructions: who they are, how they want \
answers and text written, their rules for AI assistants, and their tools, goals, and current \
projects.

At the start of a session, before you answer or act, call get_personal_context with no \
arguments. It returns a short index with the user's rule for starting a session. Do this for \
anything you make or decide for them (writing, code, plans, research, advice), even when the \
request looks small and doesn't ask for it. Then read only the parts the task needs.

Skip it if another session started you and its brief already gives the user's preferences \
for this task, if you are a subagent started for one small search or check, or for a quick \
factual question.
"""


class Refusal(ValueError):
    """An error for the client. `kind` goes in the log, where the message must not."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


_log = logging.getLogger("personal_context")
_log.setLevel(logging.INFO)  # Lambda's default lets only warnings through


def _result_kind(error: BaseException) -> str:
    """Name the kind of error in a few fixed words, never with text from the client or a file."""
    cause = error.__cause__ or error
    if isinstance(cause, Refusal):
        return cause.kind
    if isinstance(cause, ValidationError):
        return "bad-setting"
    if isinstance(cause, ClientError):
        return f"s3-{cause.response.get('Error', {}).get('Code')}"
    return type(cause).__name__


class _LoggedFastMCP(FastMCP):
    """
    Logs one line per tool call: tool, file, size, and result. No content or headings.

    Nothing about the log may change what a call returns or raises: a save that landed and
    then looks failed gets sent again.
    """

    async def call_tool(self, name, arguments):
        answer, outcome = None, "unfinished"
        try:
            answer = await super().call_tool(name, arguments)
            outcome = "ok"
            return answer
        except Exception as e:
            outcome = e
            raise
        finally:
            try:
                self._log_call(name, arguments, answer, outcome)
            except Exception:
                pass

    def _log_call(self, name, arguments, answer, outcome: str | Exception) -> None:
        known = self._tool_manager.get_tool(name)
        reads = bool(known and known.annotations and known.annotations.readOnlyHint)
        if not isinstance(arguments, dict):
            arguments = {}
        address = arguments.get("section", "") if reads else arguments.get("name")
        file = address.partition("#")[0] if isinstance(address, str) else "unknown"
        if file not in PORTFOLIO_FILES:
            file = "index" if reads and address in ("", None) else "unknown"
        text = arguments.get("content")
        if reads and outcome == "ok":
            text = answer[0][0].text  # the answer is (blocks, structured copy)
        _log.info("tool_call tool=%s file=%s size=%d result=%s",
                  name if known else "unknown", file, len(text) if isinstance(text, str) else 0,
                  outcome if isinstance(outcome, str) else _result_kind(outcome))


# DNS-rebinding protection is unnecessary for a Lambda deployment (no direct
# localhost exposure); disabling avoids 421 responses on non-localhost hosts.
mcp = _LoggedFastMCP(
    "personal-context", instructions=INSTRUCTIONS, stateless_http=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)
# boto3's defaults (60s timeouts, 5 tries) let one stuck call outlast the Lambda. See
# _SAVE_DEADLINE before changing these.
s3_client = boto3.client("s3", config=Config(
    connect_timeout=2, read_timeout=3, retries={"mode": "standard", "total_max_attempts": 2},
))


def _require_conditional_writes(client) -> None:
    """
    Refuse to start on a boto3 that cannot send IfMatch.

    boto3 comes from the Lambda runtime, not requirements.txt. Failing here fails the
    SnapStart init, so deploy.sh stops before moving the live alias.
    """
    put = client.meta.service_model.operation_model("PutObject")
    if "IfMatch" not in put.input_shape.members:
        raise RuntimeError(f"boto3 {boto3.__version__} does not support IfMatch on put_object")


_require_conditional_writes(s3_client)

# Process-level cache: persists across warm Lambda invocations.
# {key: (etag, decoded_content)}. ETag-conditional GETs let S3 short-circuit
# unchanged files with a 304 (~5ms vs ~30ms for a full body fetch).
_cache: dict[str, tuple[str, str]] = {}


def _header_date(error: ClientError) -> datetime | None:
    """Return the save date S3 sends along with a 304, or None."""
    headers = error.response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
    try:
        return parsedate_to_datetime(headers["last-modified"])
    except (KeyError, ValueError):
        return None


def _fetch_dated(key: str) -> tuple[str, datetime | None]:
    """
    Fetch an S3 object and the date it was last saved (None if S3 didn't say).

    Uses a cached copy when the ETag matches. The date always comes from this answer, not
    from the cache: saving the same text again changes the date but not the ETag.
    """
    bucket = os.environ["S3_BUCKET"]
    cached = _cache.get(key)
    kwargs = {"Bucket": bucket, "Key": key}
    if cached:
        kwargs["IfNoneMatch"] = cached[0]
    try:
        response = s3_client.get_object(**kwargs)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "304":
            return cached[1], _header_date(e)
        raise
    content = response["Body"].read().decode("utf-8")
    etag = response.get("ETag", "")
    if etag:
        _cache[key] = (etag, content)
    return content, response.get("LastModified")


def _fetch(key: str) -> str:
    """Fetch the text of an S3 object."""
    return _fetch_dated(key)[0]


# No S3 call in a save starts later than this many seconds in. A call that gets stuck
# after that still ends inside Lambda's 30s timeout (18s at worst with the limits above),
# so the caller gets a message saying what happened to the save. Not covered, because the
# limits count per step: a reply that trickles in, and several S3 addresses in a row that
# don't answer.
_SAVE_DEADLINE = 8


def _save_if_unchanged(key: str, build) -> str:
    """
    Save build(current text) to S3 only if the file is still the one that was read.

    On a clash (another writer got in between) the file is read again and `build` is
    called on the new text, so it must raise if its change no longer applies. Returns
    the saved text.
    """
    bucket = os.environ["S3_BUCKET"]
    deadline = time.monotonic() + _SAVE_DEADLINE
    unsure = Refusal(
        "maybe-saved",
        f"{key} may or may not have been saved: S3 gave no clear answer. Read it again "
        f"and check before retrying."
    )
    pending = None  # (text, etag it replaced) of a save that may have landed unseen
    try:
        for attempt in range(6):
            if attempt:
                time.sleep(random.uniform(0, 0.1 * attempt))
            if time.monotonic() > deadline:
                break
            response = s3_client.get_object(Bucket=bucket, Key=key)
            current, etag = response["Body"].read().decode("utf-8"), response["ETag"]
            if pending and current == pending[0]:
                _cache.pop(key, None)
                return current
            if pending and etag != pending[1]:
                raise unsure
            merged = build(current)
            body = merged.encode("utf-8")
            if time.monotonic() > deadline:
                break
            pending_before, pending = pending, (merged, etag)
            try:
                s3_client.put_object(
                    Bucket=bucket, Key=key, Body=body, IfMatch=etag
                )
            except ClientError as e:
                meta = e.response.get("ResponseMetadata", {})
                status = meta.get("HTTPStatusCode", 0)
                # Only a 3xx or 4xx on the one and only try is a clear "not saved". If boto3
                # re-sent the save by itself, its earlier try may have been saved, or
                # may still be on its way, whatever the last one was told.
                if 300 <= status < 500 and not meta.get("RetryAttempts"):
                    pending = pending_before
                if status not in (409, 412):
                    raise
            else:
                _cache.pop(key, None)
                return merged
    except Exception as e:
        if pending and e is not unsure:
            raise unsure from e
        raise
    if pending:
        raise unsure
    raise Refusal(
        "busy",
        f"{key} could not be saved in time: it kept changing, or S3 was slow. Nothing "
        f"was saved; try again."
    )


# Reads start with this line. Writes that replace text must send the version back, which
# proves the client saw the text it is replacing. It is taken off before saving.
_VERSION_LINE_RE = re.compile(r"\s*<!-- version: ([0-9a-f]{12}) -->[ \t]*(?:\r?\n|\Z)")


def _version(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _with_version(text: str) -> str:
    return f"<!-- version: {_version(text)} -->\n{text}"


def _split_version(content: str) -> tuple[str, str]:
    """
    Return (version on the first line or "", content without that line).

    Only the line on top comes from a read. One further down is the operator's own text.
    """
    top = _VERSION_LINE_RE.match(content)
    return (top.group(1), content[top.end():]) if top else ("", content)


def _check_version(address: str, expected: str, on_top: str, *current: str) -> None:
    """
    Raise unless the client saw one of the `current` texts.

    `on_top` is the version line left on the content, if any. It is checked as well as
    `expected`, because old text sent with a fresh version is still old text.
    """
    read_again = f'get_personal_context("{address}")'
    found = re.search(r"\b[0-9a-f]{12}\b", expected.lower())
    sent = [v for v in (found and found.group(), on_top) if v]
    if not sent:
        raise Refusal(
            "no-version",
            f"expected_version is required, and nothing was saved. Read {read_again}, make "
            f"your change to that text, and send the version from its first line (as "
            f"expected_version, or by leaving that line at the top of content)."
        )
    for version in sent:
        if version not in map(_version, current):
            raise Refusal(
                "old-version",
                f"{address} changed since version {version!r} was read, so nothing was "
                f"saved. Read {read_again} again, redo your change on the new text, and "
                f"send the new version."
            )


def _split_lines(text: str) -> list[str]:
    """
    Split into lines that keep their line ends, so joining them gives `text` back.

    str.splitlines also splits at characters like U+2028, which Markdown does not.
    """
    return re.findall(r"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+", text)


def _lines(text: str) -> list[str]:
    return [line.rstrip("\r\n") for line in _split_lines(text)]


# Matches ATX markdown headings ("## Heading"); group 1 = hashes, group 2 = text.
_HEADING_RE = re.compile(r"^(#{1,6})\s+(\S.*)$")


def _heading(line: str) -> tuple[int, str] | None:
    """Return (level, text) if the line is a heading."""
    m = _HEADING_RE.match(line)
    return (len(m[1]), m[2].rstrip()) if m else None


def _slug(text: str) -> str:
    """
    Lowercase, collapse non-alphanumerics to single hyphens (heading -> address).

    A heading with no Latin letters or digits keeps its own characters. They would all
    share one empty address otherwise.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "-".join(unicodedata.normalize("NFC", text).lower().split())


# First and last line of a fenced code block. The first may follow a list marker ("- ```").
# Groups: what is before the fence, the fence, and the rest of the line.
_FENCE_OPEN_RE = re.compile(r"^( {0,3}(?:(?:[-*+]|\d{1,9}[.)]) {1,4})*)(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^( *)(`{3,}|~{3,})(\s*)$")


def _opening_fence(line: str) -> tuple[str, int, str] | None:
    """Return (fence, its column, language) if a code block can open on this line."""
    m = _FENCE_OPEN_RE.match(line)
    if not m or (m[2][0] == "`" and "`" in m[3]):  # the second is inline code
        return None
    return m[2], len(m[1]), m[3].strip()


def _code_blocks(content: str) -> tuple[set[int], int | None]:
    """
    Return (line indexes inside fenced code blocks, line index of a broken block or None).

    A block is broken if it never closes. Its fence is then ignored, so it changes nothing
    about the text after it. A block is also broken if another one seems to open inside it
    ("```sh"), which usually means its own closing line is missing.
    """
    lines = [line.expandtabs(4) for line in _lines(content)]
    inside: set[int] = set()
    broken = None
    never_closes: list[tuple[str, int]] = []  # so a fence like it is not searched for again
    i = -1
    while (i := i + 1) < len(lines):
        opening = _opening_fence(lines[i])
        if not opening:
            continue
        fence, column, _ = opening
        end, holds_another = None, False
        if not any(fence.startswith(f) and column <= c for f, c in never_closes):
            for j in range(i + 1, len(lines)):
                m = _FENCE_CLOSE_RE.match(lines[j])
                if m and m[2].startswith(fence) and len(m[1]) <= column + 3:
                    end = j
                    break
                other = _opening_fence(lines[j])
                if other and other[0].startswith(fence) and other[2]:
                    holds_another = True
        if broken is None and (end is None or holds_another):
            broken = i
        if end is None:
            never_closes.append((fence, column))
        else:
            inside.update(range(i, end + 1))
            i = end
    return inside, broken


def _headings(content: str) -> list[tuple[int, int, str]]:
    """Return (line_index, level, text) for each ATX heading outside code blocks, in order."""
    out = []
    code, _ = _code_blocks(content)
    for i, line in enumerate(_lines(content)):
        found = _heading(line)
        if found and i not in code:
            out.append((i, *found))
    return out


def _check_closed(content: str) -> None:
    """Raise if a code block in `content` is broken, a sign that text is missing."""
    broken = _code_blocks(content)[1]
    if broken is not None:
        raise Refusal(
            "code-block",
            f"content has a code block that never closes, or that another one opens in: "
            f"line {broken + 1} ({_lines(content)[broken].strip()}). Nothing was "
            f"saved. If text was cut off, send all of it. If the closing line is missing, "
            f"add it. If the block is meant to hold ``` lines, put a longer fence (````) "
            f"around it."
        )


def _check_join(name: str, existing: str, *parts: str) -> None:
    """
    Raise if joining `parts` into the new file changes what counts as code in any of them.

    A broken code block already in the file can pair up with a fence in the new text, and
    a separator without a line break can glue two lines into a fence. Either one can hide
    headings, so they could no longer be read or edited.
    """
    expected: set[int] = set()
    merged = ""
    for part in parts:
        first = len(_lines(f"{merged}x")) - 1  # the line this part starts on
        expected.update(first + i for i in _code_blocks(part)[0])
        merged += part
    inside, broken = _code_blocks(merged)
    already_broken = _code_blocks(existing)[1]
    if already_broken is not None and inside != expected:
        raise Refusal(
            "code-block",
            f"{name} already has a code block that never closes, or that another one opens "
            f"in: line {already_broken + 1} ({_lines(existing)[already_broken].strip()}). "
            f"It would pair up with the new text and could hide headings, so nothing was "
            f"saved. Fix that block first: read the whole file, add the missing closing "
            f"line, and save it with update_context."
        )
    if already_broken is None and (inside != expected or broken is not None):
        raise Refusal(
            "separator",
            f"With this separator, content would join onto the last line of {name} and "
            f"break a code block. Nothing was saved. Use a separator that starts with a "
            f"line break."
        )


def _check_headings_kept(name: str, existing: str, content: str, merged: str) -> None:
    """Raise if appending glued text onto a heading, which would change its address."""
    def heads(text):
        return [h[1:] for h in _headings(text)]
    old, new, result = heads(existing), heads(content), heads(merged)
    added = result[len(old):]
    if result[:len(old)] != old or added[len(added) - len(new):] != new:
        raise Refusal(
            "separator",
            f"With this separator, a heading in content or at the end of {name} would "
            f"change. Nothing was saved. Use a separator made of line breaks, "
            f"like the default."
        )


def _check_removal(old: str, new: str, allowed: bool, *, whole_file: bool = False) -> str:
    """
    Raise if replacing `old` with `new` removes more than a client may have meant to.

    Returns a note for the reply that names the headings removed, or "" if none were.
    """
    def names(text):
        return Counter(_slug(h) for _, _, h in _headings(text))

    def names_even_in_code(lines):
        return Counter(_slug(h[1]) for h in map(_heading, lines) if h)
    missing = names(old) - names(new)
    broken = _code_blocks(old)[1]
    if broken is not None:
        # A block that never closes can make the headings after it look like code.
        missing |= names_even_in_code(_lines(old)[broken:]) - names_even_in_code(_lines(new))
    gone = ", ".join(missing.elements())
    if allowed:
        return f". Removed headings: {gone}" if gone else ""
    if gone:
        kind = "removal"
        problem = f"This would remove these headings and the text under them: {gone}."
        meant = (
            "If you mean to remove it or to rename a heading, or if it is only a # line in "
            "a code block that you are closing"
        )
    elif whole_file and len(new) * 10 < len(old) * 7:
        kind = "shrink"
        problem = f"This would shrink the file from {len(old)} to {len(new)} characters."
        meant = "If you mean to remove it"
    else:
        return ""
    raise Refusal(
        kind,
        f"{problem} Nothing was saved. If something was left out or cut off, send the full "
        f"text. {meant}, send allow_removal=true."
    )


def _note_shared(old: str, new: str) -> str:
    """Return a note for the reply if a save makes an address fit more than one heading."""
    before, after = (Counter(_slug(h[2]) for h in _headings(text)) for text in (old, new))
    shared = ", ".join(a for a, n in after.items() if n > 1 and n > before[a])
    return (
        f". More than one heading now has the address {shared}, so it can't be used to read "
        f"or edit them"
    ) if shared else ""


def _note_size(name: str, saved: str) -> str:
    """
    Return a note for the reply if the saved file is over its size budget.

    Runs after the save, so it must not raise: the client would send the save again.
    """
    size, budget = len(saved), SIZE_BUDGETS.get(name)
    if budget is None or size <= budget:
        return ""
    give = "Keep every rule, and give" if name in RULE_FILES else "Give"
    return (
        f". {name}.md is {size:,} characters, over its budget of {budget:,}. The save worked, "
        f"so don't send it again. Tell the user once in this chat, not after every save, and "
        f"offer to shorten the file. Don't remove anything without their yes. {give} them the "
        f"text you cut so they can keep it."
    )


def _summary(content: str) -> str:
    """First non-blank, non-heading, non-quote line, trimmed to one sentence-ish line."""
    for line in _lines(content):
        s = line.strip()
        if s and not s.startswith(("#", ">", "---", "|")):
            return s[:160] + ("…" if len(s) > 160 else "")
    return ""


def _locate_section(
    content: str, heading_query: str, *, exact_only: bool = False
) -> tuple[int, int, int, str]:
    """
    Locate the subsection under the heading matching `heading_query`.

    Returns (start, end, level, text): the slice runs from the matched heading line
    `start` up to (not including) `end` — the next heading of equal-or-higher level,
    or end-of-file.

    Matching is by slug equality first. With `exact_only=False` it falls back to a
    slug-substring match (retrieval convenience). Raises ValueError if 2+ headings match,
    rather than guess, and lists the available slugs when nothing matches.
    """
    target = _slug(heading_query)
    heads = _headings(content)
    found = [h for h in heads if _slug(h[2]) == target]
    if not found and target and not exact_only:
        found = [h for h in heads if target in _slug(h[2])]
        addresses = list(dict.fromkeys(_slug(h[2]) for h in found))
        if len(addresses) > 1:
            raise Refusal(
                "ambiguous",
                f"Heading {heading_query!r} is ambiguous. It is part of "
                f"{', '.join(addresses)}. Use the full address of one."
            )
        target = addresses[0] if addresses else target
    if len(found) > 1:
        raise Refusal(
            "ambiguous",
            f"Heading {heading_query!r} is ambiguous: {len(found)} headings share the "
            f"address {target!r}. Read the whole file to see them all. To change one, or to "
            f"give it a name of its own, use update_context."
        )
    if not found:
        avail = ", ".join(_slug(h[2]) for h in heads) or "(no headings in this section)"
        raise Refusal(
            "no-heading", f"Heading {heading_query!r} not found. Available headings: {avail}"
        )
    start, level, text = found[0]
    end = next(
        (i for (i, lvl, _) in heads if i > start and lvl <= level),
        len(_lines(content)),
    )
    return start, end, level, text


def _slice_section(content: str, heading_query: str) -> str:
    """Return the subsection text under the heading matching `heading_query`."""
    start, end, _, _ = _locate_section(content, heading_query)
    return "".join(_split_lines(content)[start:end]).strip()


# The heading in ai-assistant-instructions whose text the index shows, with or without a
# number in front, and the most of it that is shown.
_START_RULE_RE = re.compile(r"(\d+-)?at-the-start-of-every-session")
START_RULE_LIMIT = 2000

# Claude Code puts a longer answer in a file instead of the chat.
_LONGEST_ANSWER = 50_000


def _try_fetch(name: str) -> tuple[str, datetime | None] | Exception:
    try:
        return _fetch_dated(f"{name}.md")
    except Exception as e:
        return e


def _problem(file: tuple[str, datetime | None] | Exception) -> str:
    """Say why a file has nothing to show, or return ""."""
    if isinstance(file, Exception):
        code = isinstance(file, ClientError) and file.response["Error"].get("Code")
        return f"could not be read: {code or type(file).__name__}"
    return "" if file[0].strip() else "empty"


def _saved(date: datetime | None) -> str:
    return f"last saved {date:%Y-%m-%d}" if date else "save date unknown"


def _close_code(text: str) -> str:
    """
    Close a code block left open at the end, so that what follows `text` isn't inside it.

    A block that opens on a list line ("- ```") is left alone: it ends with the list, and a
    closing line could open a new block instead.
    """
    text = text.rstrip()
    closed, _ = _code_blocks(text)
    for i, line in enumerate(_lines(text)):
        opening = _opening_fence(line.expandtabs(4))
        if opening and i not in closed and line.lstrip().startswith(opening[0]):
            fence, column, _ = opening
            return f"{text}\n{' ' * column}{fence}"
    return text


def _start_rule(file: tuple[str, datetime | None] | Exception) -> str:
    """Return the text under the start rule's heading, or a note on why it isn't there."""
    name = "ai-assistant-instructions"
    bad = _problem(file)
    if bad:
        return f"({name} {'is empty' if bad == 'empty' else bad}, so no rule is shown)"
    content = file[0]
    found = [s for s in (_slug(h[2]) for h in _headings(content)) if _START_RULE_RE.fullmatch(s)]
    if len(found) != 1:
        many = "more than one heading" if found else "no heading"
        return f'({name} has {many} called "At the start of every session", so no rule is shown)'
    start, end, _, _ = _locate_section(content, found[0], exact_only=True)
    rule = "".join(_split_lines(content)[start + 1:end]).strip()
    address = f"{name}#{found[0]}"
    if not rule:
        return f"({address} has no text, so no rule is shown)"
    if len(rule) > START_RULE_LIMIT:
        cut = rule[:START_RULE_LIMIT]
        rule = _close_code(cut[:cut.rfind("\n")] if "\n" in cut else cut) + (
            f'\n\n(cut here; the rest is in get_personal_context("{address}"))')
    return f"(from {address}; the user's own rule for AI assistants)\n\n{_close_code(rule)}"


def _build_manifest(files: dict[str, tuple[str, datetime | None] | Exception]) -> str:
    """
    Build the lightweight index returned by a no-argument call.

    Includes `identity` in full (small and always relevant) and the rule for starting a
    session plus, for every other section, its size, save date, a one-line summary, and the
    addressable heading slugs. The caller uses this to pull only what a task needs instead
    of the whole portfolio. A section that is an exception is listed as unreadable, with
    the reason.
    """
    identity = files["identity"]
    bad = _problem(identity)
    parts = [
        "# Personal context — index",
        "",
        'Pull only what you need: call get_personal_context("<section>") for a '
        'whole section, or get_personal_context("<section>#<heading-slug>") for a '
        "single subsection. The addressable slugs are listed under each section "
        "below. (A no-argument call returns this index, not the full portfolio.) "
        "Each section shows the day it was last saved (UTC). If you rely on something that "
        "changes over time, such as a project's status, from one saved long ago, say it may be "
        "out of date.",
        "",
        "---",
        "",
        f"(identity {'is empty' if bad == 'empty' else bad})" if bad else (
            f"{identity[0].strip()}\n\n(identity: {_saved(identity[1])})"),
        "",
        "---",
        "",
        "## At the start of every session",
        "",
        _start_rule(files["ai-assistant-instructions"]),
        "",
        "---",
        "",
        "## Available sections",
    ]
    for name in PORTFOLIO_FILES:
        if name == "identity":
            continue
        if _problem(files[name]):
            parts += ["", f"### {name}  ({_problem(files[name])})"]
            continue
        content, date = files[name]
        size = len(content)
        size_str = f"{size / 1000:.1f}K chars" if size >= 1000 else f"{size} chars"
        parts.append("")
        too_long = len(_with_version(content)) > _LONGEST_ANSWER
        by_heading = ", read this one by heading" if too_long else ""
        parts.append(f"### {name}  ({size_str}, {_saved(date)}{by_heading})")
        summary = _summary(content)
        if summary:
            parts.append(summary)
        subs = [(lvl, text) for (_, lvl, text) in _headings(content) if lvl >= 2]
        if subs:
            parts.append("Subsections:")
            times = Counter(_slug(h[2]) for h in _headings(content))
            for lvl, text in subs:
                indent, n = "  " * (lvl - 2), times[_slug(text)]
                shared = f" (shared by {n} headings: read the whole file)" if n > 1 else ""
                parts.append(f"  {indent}- {name}#{_slug(text)}{shared}")
    return "\n".join(parts)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def get_personal_context(section: str = "") -> str:
    """
    Read the user's personal context from the portfolio.

    Three call modes:
      - No argument: returns a lightweight INDEX — `identity` in full, the user's rule
        for starting a session and, for every other section, its size, save date, a one-line
        summary, and the addressable heading slugs. Start here, then pull what you need.
        (It does NOT return the full portfolio; that is too large to load at once.)
      - section="<name>": returns that whole section.
      - section="<name>#<heading-slug>": returns just that subsection of the file
        (slugs come from the index, e.g. "operational-rules#deployment"). Part of a
        slug also works if it fits only one heading.

    The last two start with a line like "<!-- version: 1a2b3c4d5e6f -->". It is not part
    of the file. Pass that version as expected_version when writing the same text back.

    Available sections: identity, role-and-responsibilities, goals-and-priorities,
    domain-knowledge, communication-style, preferences-and-constraints,
    operational-rules, ai-assistant-instructions, tools-and-systems,
    current-projects
    """
    if "#" in section:
        name, _, heading = section.partition("#")
        if name not in PORTFOLIO_FILES:
            raise Refusal(
                "no-file",
                f"Unknown section {name!r}. Valid sections: {', '.join(PORTFOLIO_FILES)}"
            )
        return _with_version(_slice_section(_fetch(f"{name}.md"), heading))

    if section:
        if section not in PORTFOLIO_FILES:
            raise Refusal(
                "no-file",
                f"Unknown section {section!r}. Valid sections: {', '.join(PORTFOLIO_FILES)}"
            )
        return _with_version(_fetch(f"{section}.md"))

    with ThreadPoolExecutor(max_workers=len(PORTFOLIO_FILES)) as pool:
        files = list(pool.map(_try_fetch, PORTFOLIO_FILES))
    if all(isinstance(file, Exception) for file in files):
        raise files[0]
    return _build_manifest(dict(zip(PORTFOLIO_FILES, files)))


_REPLACES = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
_ADDS = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


@mcp.tool(annotations=_REPLACES)
def update_context(
    name: str, content: str, expected_version: str = "", allow_removal: bool = False
) -> str:
    """
    Write a portfolio context file to S3 (replaces entire file).

    Read the file first with get_personal_context("<name>"). If it has changed since that
    read, nothing is saved and this raises: read it again and redo the change.

    Args:
        name: Section name without .md extension. Must be one of:
            identity, role-and-responsibilities, goals-and-priorities,
            domain-knowledge, communication-style, preferences-and-constraints,
            operational-rules, ai-assistant-instructions, tools-and-systems,
            current-projects
        content: Full markdown content to write (replaces the file).
        expected_version: Required. The version from the first line of that read, or
            the one returned by your last write to this file.
        allow_removal: Set to true only if you mean to remove or rename a heading, or to
            make the file over 30% shorter. Otherwise such a write is refused, because it
            usually means that content was cut off.
    """
    on_top, text = _split_version(content)
    if name not in PORTFOLIO_FILES:
        raise Refusal(
            "no-file",
            f"Unknown context file: {name!r}. Valid names: {', '.join(PORTFOLIO_FILES)}"
        )
    if not text.strip():
        raise Refusal("empty", "content must be non-empty")
    _check_closed(text)
    old_size, notes = 0, ""

    def build(existing: str) -> str:
        nonlocal old_size, notes
        old_size = len(existing)
        if expected_version and on_top and on_top == _split_version(existing)[0]:
            # The file itself starts with this line, so it is the operator's own text.
            _check_version(name, expected_version, "", existing)
            new = content
        else:
            _check_version(name, expected_version, on_top, existing)
            new = text
        removed = _check_removal(existing, new, allow_removal, whole_file=True)
        notes = _note_shared(existing, new) + removed
        return new

    saved = _save_if_unchanged(f"{name}.md", build)
    return (
        f"Updated {name}.md ({old_size} to {len(saved)} characters, "
        f"version {_version(saved)}){notes}{_note_size(name, saved)}"
    )


@mcp.tool(annotations=_ADDS)
def append_to_context(name: str, content: str, separator: str = "\n\n") -> str:
    """
    Append content to an existing portfolio context file in S3.

    Use this for incremental additions (new entries, sub-sections) so the caller
    does not need to read, regenerate, and rewrite the whole file. The current
    file is fetched, the new content is concatenated with the separator, and the
    result is written back. Entries other clients add at the same time are kept.

    Args:
        name: Section name without .md extension (see update_context for the list).
        content: Markdown content to append.
        separator: String inserted between existing content and the appended
            content. Defaults to a blank line ("\\n\\n"). Not used if the file is empty.
    """
    on_top, text = _split_version(content)
    lf = text.replace("\r\n", "\n").strip()
    if on_top in map(_version, (text, lf, lf + "\n")):
        content = text  # copied from a read; any other such line is the operator's text
    if name not in PORTFOLIO_FILES:
        raise Refusal(
            "no-file",
            f"Unknown context file: {name!r}. Valid names: {', '.join(PORTFOLIO_FILES)}"
        )
    if not content.strip():
        raise Refusal("empty", "content must be non-empty")
    _check_closed(content)
    _check_closed(separator + content)

    note = ""

    def build(existing: str) -> str:
        nonlocal note
        kept = existing.rstrip()
        if not kept:
            return content
        _check_join(name, existing, kept, separator + content)
        merged = kept + separator + content
        _check_headings_kept(name, kept, content, merged)
        note = _note_shared(kept, merged)
        return merged

    saved = _save_if_unchanged(f"{name}.md", build)
    return f"Appended {len(content)} chars to {name}.md{note}{_note_size(name, saved)}"


@mcp.tool(annotations=_REPLACES)
def update_subsection(
    name: str, heading: str, content: str, expected_version: str = "",
    allow_removal: bool = False,
) -> str:
    """
    Replace a single subsection of a portfolio file in place, addressed by heading.

    This is the write counterpart to get_personal_context("<name>#<heading>"): it
    rewrites only the slice under the matched heading and leaves the rest of the file
    untouched — no need to read, regenerate, and rewrite the whole file. That slice
    includes every smaller heading under it, so send those back too.

    Read the subsection first with get_personal_context("<name>#<heading>"). If that
    subsection has changed since, nothing is saved and this raises: read it again and
    redo the change. Changes elsewhere in the file are kept and do not get in the way.

    Args:
        name: Section name without .md (one of the valid portfolio files).
        heading: The heading identifying the subsection — its slug or heading text,
            the same address used by get_personal_context("name#heading"). Must match
            exactly one heading (slug equality, no substring). An unknown heading raises
            with the available slugs, and one that fits two headings raises as well.
        content: The full replacement for that subsection, INCLUDING its heading line.
            The first non-blank line must be a heading whose level and slug match the
            target — this guards against silently dropping, renaming, or re-leveling
            the heading (which would change its address). To rename or restructure,
            use update_context for a full-file rewrite.
        expected_version: Required. The version from the first line of that read, or
            the one returned by your last write to this subsection. The version of a
            whole-file read also works while nothing in the file has changed, and is
            needed when content adds another heading of the same or a higher level.
        allow_removal: Set to true only if you mean to remove or rename a heading under
            this one. Otherwise leaving one out is refused.

    Inter-section spacing is normalized to a single blank line. Line endings in content are
    changed to the ones the file uses.
    """
    on_top, content = _split_version(content)
    if name not in PORTFOLIO_FILES:
        raise Refusal(
            "no-file",
            f"Unknown context file: {name!r}. Valid names: {', '.join(PORTFOLIO_FILES)}"
        )
    if not content.strip():
        raise Refusal("empty", "content must be non-empty")
    _check_closed(content)
    old_size, new_size, version, notes = 0, 0, "", ""

    def build(existing: str) -> str:
        nonlocal old_size, new_size, version, notes
        start, end, level, text = _locate_section(existing, heading, exact_only=True)
        newline = "\r\n" if existing.count("\r\n") * 2 > existing.count("\n") else "\n"
        new_block = re.sub(r"\r?\n", newline, content).strip("\r\n")
        first = next((ln for ln in _lines(new_block) if ln.strip()), "")
        found = _heading(first)
        if not found or found[0] != level or _slug(found[1]) != _slug(text):
            raise Refusal(
                "wrong-heading",
                f"Replacement for {name}#{_slug(text)} must begin with the heading "
                f"{'#' * level} {text!r} (matching level and slug); got {first!r}. "
                f"Use update_context to rename or restructure."
            )
        if sum(_slug(h) == _slug(text) for _, _, h in _headings(new_block)) > 1:
            raise Refusal(
                "same-heading",
                f"content has more than one heading with the address {_slug(text)!r}, so "
                f"none of them could be read or edited by it. Nothing was saved. Give the "
                f"others another name."
            )
        adds_heading = sum(lvl <= level for (_, lvl, _) in _headings(new_block)) > 1
        try:
            if adds_heading:
                # A section's version can't see a new neighbour, so sending the same
                # edit twice would add it twice.
                _check_version(name, expected_version, on_top, existing)
            else:
                _check_version(
                    f"{name}#{_slug(text)}", expected_version, on_top,
                    _slice_section(existing, heading), existing,
                )
        except Refusal as e:
            if adds_heading:
                raise Refusal(
                    e.kind,
                    f"content has another heading at level {level} or higher, so this "
                    f"needs the version of the whole file. {e}"
                ) from e
            raise
        old = _slice_section(existing, heading)
        old_size, new_size = len(old), len(new_block.strip())
        removed = _check_removal(old, new_block, allow_removal)
        lines = _split_lines(existing)
        before = "".join(lines[:start]).rstrip("\r\n")
        after = "".join(lines[end:]).strip("\r\n")
        parts = [p + newline * 2 for p in (before, new_block, after) if p]
        _check_join(name, existing, *parts)
        merged = "".join(parts).rstrip("\r\n") + newline
        # Worked out before the save, because a failure after it would hide that it worked.
        # Only the size note comes later, and it can't fail.
        version = _version(_slice_section(merged, heading))
        notes = _note_shared(existing, merged) + removed
        return merged

    saved = _save_if_unchanged(f"{name}.md", build)
    return (
        f"Replaced {name}#{_slug(heading)} ({old_size} to {new_size} characters, "
        f"version {version}){notes}{_note_size(name, saved)}"
    )


def _refuse_unknown_settings(*tools) -> None:
    """
    Make tools refuse arguments they don't have, and use the default for a null.

    FastMCP ignores them without a word, so a call with dry_run=true would write for real,
    and a read with heading="x" would return the whole file.
    It has no option for this, so each tool gets a stricter copy of its argument model.
    """
    for fn in tools:
        tool = mcp._tool_manager.get_tool(fn.__name__)
        args = tool.fn_metadata.arg_model
        reads = tool.annotations.readOnlyHint
        saved, no_dry_run = ("", "") if reads else (" Nothing was saved.", " There is no dry run.")

        class Strict(args, extra="forbid", hide_input_in_errors=True, title=args.__name__):
            @model_validator(mode="before")
            @classmethod
            def refuse_unknown(cls, data, saved=saved, no_dry_run=no_dry_run):
                unknown = [key for key in data if key not in cls.model_fields]
                if unknown:
                    raise ValueError(
                        f"Unknown setting: {', '.join(unknown)}.{saved} This tool has only "
                        f"{', '.join(cls.model_fields)}.{no_dry_run}"
                    )
                return {key: value for key, value in data.items() if value is not None}

        tool.fn_metadata.arg_model = Strict
        tool.parameters = Strict.model_json_schema(by_alias=True)


def _check_unknown_settings_are_refused(*tools) -> None:
    """
    Stop the server from starting if a tool would ignore an unknown argument.

    An upgrade of FastMCP could bypass the models above without an error. The file name in
    these calls doesn't exist either, so they can't reach S3.
    """
    for fn in tools:
        tool = mcp._tool_manager.get_tool(fn.__name__)
        names = tool.parameters.get("required") or tool.parameters["properties"]
        call = dict.fromkeys(names, "no-such-file")
        try:
            # In a thread of its own, because asyncio.run clears the caller's event loop.
            with ThreadPoolExecutor(max_workers=1) as pool:
                # FastMCP's own method, so that these calls aren't logged.
                pool.submit(
                    asyncio.run,
                    FastMCP.call_tool(mcp, fn.__name__, call | {"no_such_setting": True}),
                ).result()
        except Exception as e:
            if "no_such_setting" in str(e):
                continue
        raise RuntimeError(f"{fn.__name__} does not refuse unknown arguments")


_TOOLS = (get_personal_context, update_context, append_to_context, update_subsection)
_refuse_unknown_settings(*_TOOLS)
_check_unknown_settings_are_refused(*_TOOLS)


async def _reject_get_sse(scope, receive, send):
    """
    Return 405 for GET /mcp immediately.

    In stateless Lambda deployments, FastMCP's SSE stream for server-initiated
    events never closes — causing a 30s timeout and a 502. Returning 405 signals
    to clients (e.g. mcp-remote) that server-push is unsupported and they should
    use POST-only mode.
    """
    await send({"type": "http.response.start", "status": 405,
                "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body",
                "body": b'{"error": "Method Not Allowed"}', "more_body": False})


def create_app():
    """Return the ASGI app. Called per Lambda invocation (see handler below)."""
    asgi_app = mcp.streamable_http_app()

    async def routing_app(scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "GET":
            await _reject_get_sse(scope, receive, send)
            return
        await asgi_app(scope, receive, send)

    return BearerAuthMiddleware(routing_app)


# Lambda entry point — Mangum translates Lambda JSON event → ASGI
# FastMCP caches the StreamableHTTPSessionManager on mcp._session_manager, and
# that manager's .run() can only be called once per instance. On a warm Lambda
# invocation the same Python process reuses mcp, so we must reset the cached
# manager to None before each invocation so streamable_http_app() constructs a
# fresh one — allowing lifespan="auto" to succeed every time.
if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
    from mangum import Mangum

    def handler(event, context):
        mcp._session_manager = None  # force fresh StreamableHTTPSessionManager
        app = create_app()
        return Mangum(app, lifespan="auto")(event, context)
