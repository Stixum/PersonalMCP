"""
What a new chat sees first: the server's instructions, and the index with the start rule and
save dates. Also the log line per tool call. All content here is made up.
"""
import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from mcp.server.fastmcp.exceptions import ToolError

import server
from tests.test_handler import call, lambda_server  # noqa: F401 (lambda_server is a fixture)
from tests.test_lost_edits import KEY, NAME, FakeS3, read

RULES = "ai-assistant-instructions"
RULE = "## 1. At the start of every session\n\nFeed the *otter* first.\n\n- Then the heron.\n"
DAY = datetime(2026, 4, 7, 23, 30, tzinfo=timezone.utc)


class DatedS3(FakeS3):
    """Sends the save date the way S3 does: on a full answer, and on a 304 as a header."""

    def __init__(self, files):
        super().__init__(files)
        self.dates = dict.fromkeys(self.files, DAY)
        self.broken = {}

    def get_object(self, Bucket, Key, IfNoneMatch=None):
        if Key in self.broken:
            raise self.broken[Key]
        date = self.dates.get(Key)
        try:
            answer = super().get_object(Bucket, Key, IfNoneMatch)
        except ClientError as e:
            if date:
                e.response["ResponseMetadata"]["HTTPHeaders"] = {
                    "last-modified": date.strftime("%a, %d %b %Y %H:%M:%S GMT")}
            raise
        return answer | ({"LastModified": date} if date else {})


@pytest.fixture
def s3():
    files = {f"{n}.md": f"# {n}\n\ntext\n" for n in server.PORTFOLIO_FILES}
    files[KEY] = "# Rules\n\nAbout.\n\n## Apples\n\nred\n"
    files[f"{RULES}.md"] = f"# I\n\nAbout.\n\n{RULE}\n## 2. Later\n\nFeed the newt.\n"
    fake = DatedS3(files)
    with patch.dict(os.environ, {"S3_BUCKET": "test-bucket"}), \
         patch("server.s3_client", fake), patch("server.time.sleep"):
        server._cache.clear()
        yield fake
        server._cache.clear()


def use(tool, **args):
    return asyncio.run(server.mcp.call_tool(tool, args))


def entry(name):
    """The index's line for one file."""
    index = server.get_personal_context()
    return next(ln for ln in index.splitlines() if ln.startswith(f"### {name} "))


def rule_part():
    """The index's part with the start rule."""
    index = server.get_personal_context()
    return index[index.index("## At the start of every session"):index.index("## Available")]


# --- instructions ---------------------------------------------------------------------------

def test_a_client_gets_the_instructions_when_it_connects(lambda_server):
    options = lambda_server.mcp._mcp_server.create_initialization_options()
    assert options.instructions == server.INSTRUCTIONS


def test_the_instructions_do_not_rank_a_request_above_the_users_rules():
    """A session started by another session would read its brief as the request."""
    for word in ("conflict", "wins", "comes first", "override"):
        assert word not in server.INSTRUCTIONS


def test_the_instructions_name_the_first_call_and_fit_every_client():
    """Claude Code cuts instructions at 4,096 characters."""
    assert "get_personal_context" in server.INSTRUCTIONS
    assert len(server.INSTRUCTIONS) < 2000


# --- the start rule in the index ------------------------------------------------------------

def test_the_index_shows_the_start_rule(s3):
    part = rule_part()
    assert "Feed the *otter* first.\n\n- Then the heron." in part
    assert f"(from {RULES}#1-at-the-start-of-every-session; the user's own rule" in part
    assert "newt" not in part


def test_the_start_rule_comes_before_the_list_of_files(s3):
    index = server.get_personal_context()
    assert index.index("otter") < index.index("## Available sections")


@pytest.mark.parametrize("heading", [
    "## At the start of every session", "### 12. At the Start of Every Session",
])
def test_the_start_rule_is_found_with_any_number_or_level(s3, heading):
    s3.files[f"{RULES}.md"] = f"# I\n\n{heading}\n\nFeed the otter.\n".encode()
    assert "Feed the otter." in rule_part()


@pytest.mark.parametrize("text, says", [
    ("# I\n\n## 1. Session start\n\nFeed the otter.\n", "no heading"),
    ("# I\n\n## 1. Not at the start of every session\n\nFeed the otter.\n", "no heading"),
    (f"# I\n\n{RULE}\n## 2. At the start of every session\n\nx\n", "more than one heading"),
    ("# I\n\n## 1. At the start of every session\n\n## 2. Later\n\nFeed the otter.\n", "no text"),
    ("\n", "empty"),
])
def test_the_index_says_when_there_is_no_start_rule(s3, text, says):
    s3.files[f"{RULES}.md"] = text.encode()
    part = rule_part()
    assert says in part and "so no rule is shown" in part and "otter" not in part
    assert f"{NAME}#apples" in server.get_personal_context()


def test_the_index_says_when_the_start_rule_cannot_be_read(s3):
    s3.broken[f"{RULES}.md"] = ClientError({"Error": {"Code": "SlowDown"}}, "GetObject")
    part = rule_part()
    assert "could not be read: SlowDown, so no rule is shown" in part
    assert "no heading" not in part and "empty" not in part
    assert f"{NAME}#apples" in server.get_personal_context()


def test_a_long_start_rule_is_cut_at_a_line_and_says_so(s3):
    lines = "".join(f"- step {i} of the long rule\n" for i in range(500))
    s3.files[f"{RULES}.md"] = f"# I\n\n## 1. At the start of every session\n\n{lines}".encode()
    part = rule_part()
    assert len(part) < server.START_RULE_LIMIT + 400
    shown = [ln for ln in part.splitlines() if ln.startswith("- step")]
    assert shown == lines.splitlines()[:len(shown)] and len(shown) > 10
    assert f'get_personal_context("{RULES}#1-at-the-start-of-every-session")' in part


@pytest.mark.parametrize("length, cut", [(2000, False), (2001, True)])
def test_a_start_rule_is_cut_only_past_the_limit(s3, length, cut):
    rule = ("line\n" * 500)[:length - 1].ljust(length - 1, "x") + "y"
    s3.files[f"{RULES}.md"] = f"# I\n\n## At the start of every session\n\n{rule}\n".encode()
    part = rule_part()
    assert ("(cut here" in part) is cut and (rule in part) is not cut


@pytest.mark.parametrize("before, after", [
    ("```\n", "\n```\n"),
    ("````sh\n```\nx\n```\n", "\n````\n"),
    ("- one\n\n  ~~~\n", "\n  ~~~\n"),
])
def test_a_code_block_that_is_cut_gets_closed(s3, before, after):
    """Otherwise the rest of the index would be inside it."""
    rule = before + "  step\n" * 500 + after
    s3.files[f"{RULES}.md"] = f"# I\n\n## At the start of every session\n\n{rule}".encode()
    assert f"  step{after}\n(cut here" in rule_part()
    headings = [h[2] for h in server._headings(server.get_personal_context())]
    assert "Available sections" in headings


@pytest.mark.parametrize("opening", ["1. ```", "- ```sh", "  - ~~~"])
def test_a_code_block_that_opens_on_a_list_line_is_not_closed(s3, opening):
    """
    It ends with the list. With loosely indented text the list has ended already, and a
    closing line would open a new block around the rest of the index.
    """
    rule = f"Do this:\n\n{opening}\n" + "  step\n" * 500
    s3.files[f"{RULES}.md"] = f"# I\n\n## At the start of every session\n\n{rule}".encode()
    assert "  step\n\n(cut here" in rule_part()


def test_an_open_block_after_one_on_a_list_line_is_closed(s3):
    s3.files[f"{RULES}.md"] = (
        b"# I\n\n## At the start of every session\n\n- ```\n  a\n\nThen:\n\n~~~\nfeed otter\n")
    assert "~~~\nfeed otter\n~~~\n" in rule_part()


def test_a_code_block_that_never_closes_ends_with_the_start_rule(s3):
    s3.files[f"{RULES}.md"] = b"# I\n\n## At the start of every session\n\n```sh\nfeed otter\n"
    assert "```sh\nfeed otter\n```\n" in rule_part()


def test_whole_code_blocks_are_left_alone(s3):
    rule = "```\na\n```\n\n~~~sh\nb\n~~~"
    s3.files[f"{RULES}.md"] = f"# I\n\n## At the start of every session\n\n{rule}\n".encode()
    assert f"{rule}\n\n---" in rule_part()


def test_a_start_rule_of_one_endless_line_is_cut_too(s3):
    s3.files[f"{RULES}.md"] = b"# I\n\n## At the start of every session\n\n" + b"x" * 9000
    part = rule_part()
    assert len(part) < server.START_RULE_LIMIT + 400 and "xxx" in part and "cut" in part


# --- save dates and long files in the index ---------------------------------------------------

def test_the_index_gives_each_file_its_save_date(s3):
    s3.dates[KEY] = datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc)
    assert "last saved 2026-12-23" in entry(NAME)
    assert "last saved 2026-04-07" in entry("goals-and-priorities")
    assert "(identity: last saved 2026-04-07)" in server.get_personal_context()


def test_a_cached_file_shows_the_date_s3_gives_now(s3):
    """Saving the same text again changes the date, but not the ETag."""
    assert "saved 2026-04-07" in entry(NAME)
    s3.dates[KEY] = datetime(2026, 12, 23, tzinfo=timezone.utc)
    assert "saved 2026-12-23" in entry(NAME)


def test_a_missing_date_is_called_unknown_not_an_old_one(s3):
    assert "saved 2026-04-07" in entry(NAME)
    s3.dates[KEY] = None
    for _ in ("cached", "fetched"):
        assert "save date unknown" in entry(NAME) and "2026" not in entry(NAME)
        server._cache.clear()


def test_an_odd_date_header_is_called_unknown(s3, monkeypatch):
    entry(NAME)
    real = s3.get_object

    def get_object(**kwargs):
        try:
            return real(**kwargs)
        except ClientError as e:
            e.response["ResponseMetadata"]["HTTPHeaders"] = {"last-modified": "soon"}
            raise
    monkeypatch.setattr(s3, "get_object", get_object)
    assert "save date unknown" in entry(NAME)


def test_a_file_that_cannot_be_read_gets_no_date(s3):
    entry(NAME)
    s3.broken[KEY] = ClientError({"Error": {"Code": "SlowDown"}}, "GetObject")
    line = entry(NAME)
    assert "could not be read: SlowDown" in line
    assert "saved" not in line and "empty" not in line and "chars" not in line


@pytest.mark.parametrize("answer, flagged", [(50_000, False), (50_001, True)])
def test_a_file_too_long_for_one_answer_says_to_read_it_by_heading(s3, answer, flagged):
    """Claude Code puts an answer of more than 50,000 characters in a file."""
    start = "# R\n\n## Apples\n\n"
    version_line = len(server._with_version(""))
    s3.files[KEY] = (start + "é" * (answer - version_line - len(start))).encode()
    assert len(server.get_personal_context(NAME)) == answer
    assert ("read this one by heading" in entry(NAME)) is flagged


# --- answers keep their shape -----------------------------------------------------------------

def test_every_tool_still_sends_a_structured_copy(lambda_server):
    """An app that is open during a deploy has the old tool list, and rejects a read without it."""
    assert all(t.outputSchema for t in asyncio.run(server.mcp.list_tools()))
    lambda_server.s3_client.files[KEY] = b'# R\n\nThe "blue" heron.\n'
    reply = call(lambda_server, name="get_personal_context", arguments={"section": NAME})
    result = json.loads(next(
        ln for ln in reply["body"].splitlines() if ln.startswith("data:"))[5:])["result"]
    [block] = result["content"]
    version = server._version('# R\n\nThe "blue" heron.\n')
    assert block["text"] == f'<!-- version: {version} -->\n# R\n\nThe "blue" heron.\n'
    assert result["structuredContent"] == {"result": block["text"]}


# --- one log line per call ------------------------------------------------------------------------

@pytest.fixture
def log(caplog):
    """The lines that get through where only warnings do by default, as on Lambda."""
    root = logging.getLogger()
    level = root.level
    root.setLevel(logging.WARNING)
    yield lambda: [r.getMessage() for r in caplog.records if "tool_call" in r.getMessage()]
    root.setLevel(level)


def test_a_read_is_logged_with_its_size(s3, log):
    use("get_personal_context", section=NAME)
    size = len(server.get_personal_context(NAME))
    assert log() == [f"tool_call tool=get_personal_context file={NAME} size={size} result=ok"]


def test_the_index_is_logged_as_the_index(s3, log):
    size = len(server.get_personal_context())
    use("get_personal_context")
    assert log() == [f"tool_call tool=get_personal_context file=index size={size} result=ok"]


def test_a_save_is_logged_with_the_size_that_was_sent(s3, log):
    use("append_to_context", name=NAME, content="seven c")
    assert log() == [f"tool_call tool=append_to_context file={NAME} size=7 result=ok"]


def save(tool, **args):
    return tool, {"name": NAME, **args}


FULL = "# Rules\n\nAbout.\n\n## Apples\n\nred\n"


@pytest.mark.parametrize("tool, args, kind", [
    ("get_personal_context", {"section": f"{NAME}#zebra"}, "no-heading"),
    ("get_personal_context", {"section": f"{NAME}#p"}, "ambiguous"),
    ("get_personal_context", {"section": NAME, "zebra": 1}, "bad-setting"),
    (*save("append_to_context", content=" "), "empty"),
    (*save("append_to_context", content="```\nx"), "code-block"),
    (*save("append_to_context", content="## New", separator=""), "separator"),
    (*save("append_to_context"), "bad-setting"),
    (*save("update_context", content=FULL), "no-version"),
    (*save("update_context", content=FULL, expected_version="0a1b2c3d4e5f"), "old-version"),
    (*save("update_context", content="# Rules\n", expected_version="NOW"), "removal"),
    (*save("update_context", content="# Rules\n## Apples\n## Pears\n",
           expected_version="NOW"), "shrink"),
    (*save("update_subsection", heading="apples", content="x",
           expected_version="NOW"), "wrong-heading"),
    (*save("update_subsection", heading="apples", content="## Apples\n\n## Apples",
           expected_version="NOW"), "same-heading"),
    (*save("update_subsection", heading="apples", content="## Apples\n\n## Figs",
           expected_version="0a1b2c3d4e5f"), "old-version"),
])
def test_a_refusal_is_logged_by_its_kind(s3, log, tool, args, kind):
    s3.files[KEY] = (FULL + "\n## Pears\n\n" + "green " * 20).encode()
    if args.get("expected_version") == "NOW":
        args = args | {"expected_version": read(NAME)[0]}
    with pytest.raises(ToolError):
        use(tool, **args)
    size = len(args.get("content", ""))
    assert log() == [f"tool_call tool={tool} file={NAME} size={size} result={kind}"]


def test_trouble_with_s3_is_logged_by_its_code(s3, log):
    s3.broken[KEY] = ClientError({"Error": {"Code": "SlowDown", "Message": "zebra"}}, "GetObject")
    with pytest.raises(ToolError):
        use("get_personal_context", section=NAME)
    assert log() == [f"tool_call tool=get_personal_context file={NAME} size=0 result=s3-SlowDown"]


def test_a_save_that_may_have_landed_is_logged_as_that(s3, log, monkeypatch):
    def put_object(**kwargs):
        raise TimeoutError("zebra")
    monkeypatch.setattr(s3, "put_object", put_object)
    with pytest.raises(ToolError, match="may or may not"):
        use("append_to_context", name=NAME, content="x")
    assert log() == [f"tool_call tool=append_to_context file={NAME} size=1 result=maybe-saved"]


def test_a_save_that_kept_clashing_is_logged_as_busy(s3, log):
    def other_save():
        s3.files[KEY] += b"y"
    s3.before_put = [other_save] * 6
    with pytest.raises(ToolError, match="kept changing"):
        use("append_to_context", name=NAME, content="x")
    assert log() == [f"tool_call tool=append_to_context file={NAME} size=1 result=busy"]


@pytest.mark.parametrize("tool, args", [
    ("get_personal_context", {"section": "zebra"}),
    ("get_personal_context", {"section": "zebra\nfake line#zebra"}),
    ("get_personal_context", {"section": f"{NAME}#zebra"}),
    ("get_personal_context", {"section": ["zebra"]}),
    ("get_personal_context", {"zebra": "zebra"}),
    ("append_to_context", {"name": "zebra", "content": "zebra"}),
    ("append_to_context", {"name": NAME, "content": ["zebra"]}),
    ("update_subsection", {"name": NAME, "heading": "zebra", "content": "## Zebra"}),
    ("zebra", {"name": "zebra"}),
])
def test_the_log_never_holds_what_the_client_sent(s3, log, tool, args):
    with pytest.raises(ToolError):
        use(tool, **args)
    [line] = log()
    assert "zebra" not in line.lower() and "\n" not in line and "result=ok" not in line


def test_the_log_never_holds_the_text_or_headings_of_a_file(s3, log):
    use("get_personal_context", section=f"{NAME}#apples")
    use("update_subsection", name=NAME, heading="apples", content="## Apples\n\nred\n",
        expected_version=read(f"{NAME}#apples")[0])
    assert len(log()) == 2
    assert not any(word in line.lower() for line in log() for word in ("apples", "red\n", "about"))


def test_a_call_that_never_ends_is_not_logged_as_ok(s3, log, monkeypatch):
    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError
    monkeypatch.setattr(server.mcp._tool_manager, "call_tool", cancelled)
    with pytest.raises(asyncio.CancelledError):
        use("get_personal_context", section=NAME)
    assert log() == [f"tool_call tool=get_personal_context file={NAME} size=0 result=unfinished"]


def test_a_save_without_a_name_is_logged_as_unknown(s3, log):
    with pytest.raises(ToolError):
        use("append_to_context", content="seven c")
    assert log() == ["tool_call tool=append_to_context file=unknown size=7 result=bad-setting"]


def test_a_null_section_is_the_index_and_is_logged_as_that(s3, log):
    use("get_personal_context", section=None)
    assert "file=index" in log()[0] and "result=ok" in log()[0]


@pytest.mark.parametrize("section", [0, False, []])
def test_a_section_of_the_wrong_type_is_not_logged_as_the_index(s3, log, section):
    with pytest.raises(ToolError):
        use("get_personal_context", section=section)
    assert log() == ["tool_call tool=get_personal_context file=unknown size=0 result=bad-setting"]


# Nothing about the log may change what a call returns or raises. A save that landed and then
# looks failed gets sent again.

@pytest.fixture
def broken_log():
    class Broken(logging.Handler):
        def emit(self, record):
            raise OSError("log")
    handler = Broken()
    server._log.addHandler(handler)
    yield
    server._log.removeHandler(handler)


def test_a_log_that_fails_does_not_make_a_save_look_failed(s3, broken_log):
    answer, _ = use("append_to_context", name=NAME, content="- otter")
    assert answer[0].text.startswith("Appended")
    assert s3.files[KEY].endswith(b"- otter\n") or s3.files[KEY].endswith(b"- otter")


def test_a_log_that_fails_does_not_hide_a_refusal(s3, broken_log):
    with pytest.raises(ToolError, match="not found"):
        use("get_personal_context", section=f"{NAME}#figs")


def test_a_cancelled_call_stays_cancelled_when_the_log_fails(s3, broken_log, monkeypatch):
    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError
    monkeypatch.setattr(server.mcp._tool_manager, "call_tool", cancelled)
    with pytest.raises(asyncio.CancelledError):
        use("get_personal_context")


@pytest.mark.parametrize("annotations", [None, server.ToolAnnotations()])
def test_a_tool_without_hints_still_works_and_is_logged(s3, log, monkeypatch, annotations):
    monkeypatch.setattr(
        server.mcp._tool_manager.get_tool("append_to_context"), "annotations", annotations)
    use("append_to_context", name=NAME, content="seven c")
    assert log() == [f"tool_call tool=append_to_context file={NAME} size=7 result=ok"]


@pytest.mark.parametrize("arguments", [None, [], "zebra", 7])
def test_odd_arguments_fail_as_they_would_without_the_log(s3, log, arguments):
    def outcome(call_tool):
        try:
            return asyncio.run(call_tool("append_to_context", arguments))
        except Exception as e:
            return type(e), str(e)
    with_log = outcome(server.mcp.call_tool)
    assert with_log == outcome(lambda *a: server.FastMCP.call_tool(server.mcp, *a))
    [line] = log()
    assert "file=unknown size=0" in line and "zebra" not in line


@pytest.mark.parametrize("answer", [None, 7, [object()], server.PORTFOLIO_FILES, ([], {})])
def test_a_read_with_an_odd_answer_still_returns_it(s3, monkeypatch, answer):
    async def odd(*args, **kwargs):
        return answer
    monkeypatch.setattr(server.FastMCP, "call_tool", odd)
    assert use("get_personal_context") is answer


def test_calls_that_come_in_over_http_are_logged_once(lambda_server, log):
    call(lambda_server, name="get_personal_context", arguments={"section": "identity"})
    assert len(log()) == 1 and "file=identity" in log()[0]


def test_starting_the_server_logs_no_calls(log, monkeypatch):
    from tests.test_handler import load_server
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    load_server()
    assert log() == []
