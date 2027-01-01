"""
Reads that guessed, odd characters, and hints for clients. All content here is made up.
"""
import asyncio

import pytest
from botocore.exceptions import ClientError
from mcp.server.fastmcp.exceptions import ToolError

import server
from tests.test_lost_edits import KEY, NAME, FakeS3, read, s3  # noqa: F401 (s3 is a fixture)
from tests.test_safer_saves import store


# --- line breaks --------------------------------------------------------------------

ODD = ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r"]


@pytest.mark.parametrize("odd", ODD)
def test_a_heading_edit_leaves_odd_characters_elsewhere_alone(s3, odd):
    """Python counts these as line breaks. Markdown doesn't, and they became plain ones."""
    text = f"# R\n\none{odd}two\n\n## A\n\nred\n\n## B\n\nx{odd}y\n"
    store(s3, text)
    server.update_subsection(NAME, "a", f"## A\n\ngr{odd}een", read(f"{NAME}#a")[0])
    assert s3.files[KEY].decode() == text.replace("red", f"gr{odd}een")
    assert read(f"{NAME}#b")[1] == f"## B\n\nx{odd}y"


def test_an_odd_character_does_not_start_a_heading_or_a_code_block():
    assert server._headings("a\u2028# b\n\x0c## c\n") == []
    assert server._code_blocks("a\u2028```\n# x\n") == (set(), None)


@pytest.mark.parametrize("sent", ["## A\n\ngreen\nblue", "## A\r\n\r\ngreen\r\nblue\r\n"])
def test_a_heading_edit_keeps_windows_line_endings(s3, sent):
    text = "# R\r\n\r\n## A\r\n\r\nred\r\n\r\n## B\r\n\r\nb\r\n"
    s3.files[KEY] = text.encode()
    reply = server.update_subsection(NAME, "a", sent, read(f"{NAME}#a")[0])
    assert s3.files[KEY].decode() == text.replace("red", "green\r\nblue")
    assert read(f"{NAME}#a")[0] in reply


def test_a_heading_edit_does_not_bring_windows_line_endings_in(s3):
    server.update_subsection(
        NAME, "apples", "## Apples\r\n\r\ngreen\r\n", read(f"{NAME}#apples")[0])
    assert b"\r" not in s3.files[KEY]


def test_a_long_run_of_spaces_after_a_hash_is_fast():
    import time
    start = time.perf_counter()
    server._headings("#" + " " * 60_000 + "\n" + "# a" + " " * 60_000 + "b" + " " * 60_000)
    assert time.perf_counter() - start < 1


# --- addresses ------------------------------------------------------------------------

def test_headings_without_latin_letters_have_their_own_addresses(s3):
    store(s3, "# R\n\n## 日本語\n\none\n\n## 中文 話\n\ntwo\n\n## ???\n\nthree\n")
    assert read(f"{NAME}#中文-話")[1] == "## 中文 話\n\ntwo"
    assert read(f"{NAME}#日本語")[1] == "## 日本語\n\none"
    assert read(f"{NAME}#???")[1] == "## ???\n\nthree"
    index = server.get_personal_context()
    assert f"{NAME}#中文-話" in index and f"{NAME}#???" in index
    with pytest.raises(ValueError, match="must begin with the heading"):
        server.update_subsection(NAME, "日本語", "## 中文\n\nx", read(f"{NAME}#日本語")[0])
    server.update_subsection(NAME, "中文 話", "## 中文 話\n\nTWO", read(f"{NAME}#中文-話")[0])
    assert "TWO" in s3.text() and "one" in s3.text()


@pytest.mark.parametrize("text, slug", [
    ("7. Personal data — never", "7-personal-data-never"), ("Café", "caf"), ("日本語 API", "api"),
])
def test_addresses_with_latin_letters_stay_as_they_were(text, slug):
    assert server._slug(text) == slug


def test_a_partial_address_that_fits_two_headings_is_not_guessed(s3):
    store(s3, "# R\n\n## Old deployment notes\n\nold\n\n## Deploy steps\n\nnew\n\n## Tools\n\nx\n")
    with pytest.raises(ValueError, match="old-deployment-notes, deploy-steps") as e:
        read(f"{NAME}#deploy")
    assert "tools" not in str(e.value)
    assert read(f"{NAME}#steps")[1] == "## Deploy steps\n\nnew"


def test_two_headings_with_the_same_address_are_not_guessed(s3):
    store(s3, "# R\n\n## A\n\n### Notes\n\none\n\n## B\n\n### Notes\n\ntwo\n")
    with pytest.raises(ValueError, match="2 headings.*'notes'.*whole file"):
        read(f"{NAME}#notes")


# --- index ------------------------------------------------------------------------------

def _broken(s3, monkeypatch, *names):
    real = s3.get_object

    def get_object(**kwargs):
        if kwargs["Key"] in [f"{n}.md" for n in names]:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "gone"}}, "GetObject")
        return real(**kwargs)
    monkeypatch.setattr(s3, "get_object", get_object)


def test_one_unreadable_file_does_not_break_the_index(s3, monkeypatch):
    _broken(s3, monkeypatch, "domain-knowledge")
    index = server.get_personal_context()
    line = next(ln for ln in index.splitlines() if "domain-knowledge" in ln)
    assert "could not be read" in line and "NoSuchKey" in line
    assert f"{NAME}#apples" in index


def test_the_index_says_when_identity_cannot_be_read(s3, monkeypatch):
    _broken(s3, monkeypatch, "identity")
    index = server.get_personal_context()
    assert "identity could not be read" in index and f"{NAME}#apples" in index


def test_the_index_fails_when_no_file_can_be_read(s3, monkeypatch):
    _broken(s3, monkeypatch, *server.PORTFOLIO_FILES)
    with pytest.raises(ClientError, match="NoSuchKey"):
        server.get_personal_context()


def test_the_index_says_when_a_file_is_empty(s3):
    store(s3, "\n")
    assert f"### {NAME}  (empty)" in server.get_personal_context()


# --- hints for clients --------------------------------------------------------------------

def test_clients_are_told_which_tools_only_read():
    hints = {t.name: t.annotations for t in asyncio.run(server.mcp.list_tools())}
    assert hints["get_personal_context"].readOnlyHint is True
    for tool in ("update_context", "update_subsection", "append_to_context"):
        assert hints[tool].readOnlyHint is False
        assert hints[tool].destructiveHint is (tool != "append_to_context")
    assert all(h.openWorldHint is False for h in hints.values())


def test_the_read_tool_refuses_unknown_settings_too(s3):
    with pytest.raises(ToolError, match="Unknown setting: heading. This tool has only section") as e:
        asyncio.run(server.mcp.call_tool(
            "get_personal_context", {"section": NAME, "heading": "apples"}))
    assert "saved" not in str(e.value) and "dry run" not in str(e.value)
    asyncio.run(server.mcp.call_tool("get_personal_context", {"section": NAME}))
    asyncio.run(server.mcp.call_tool("get_personal_context", {}))


def test_the_tool_definitions_keep_their_titles():
    for tool in asyncio.run(server.mcp.list_tools()):
        assert tool.inputSchema["title"] == f"{tool.name}Arguments"


# --- leftovers from the review of the safer saves -----------------------------------------------

@pytest.mark.parametrize("end, content, separator", [
    ("## Foo\n", "bar", ""), ("## Foo", "bar", " "), ("text\n", "## New", ""),
    ("text\n", "## New", "\n "), ("## A\n", "## A", ""),
])
def test_append_cannot_rename_or_swallow_a_heading(s3, end, content, separator):
    text = f"# R\n\n{end}"
    store(s3, text)
    with pytest.raises(ValueError, match="With this separator.*Nothing was saved"):
        server.append_to_context(NAME, content, separator=separator)
    assert s3.text() == text


def test_append_separators_that_change_no_heading_still_work(s3):
    store(s3, "# R\n\nend")
    server.append_to_context(NAME, "of line", separator=" ")
    server.append_to_context(NAME, "Friday\n\n## Last\n\nx", separator="\n\n## ")
    assert s3.text() == "# R\n\nend of line\n\n## Friday\n\n## Last\n\nx"


def test_append_to_an_empty_file_does_not_start_with_blank_lines(s3):
    store(s3, "\n")
    server.append_to_context(NAME, "# R\n\nx")
    assert s3.text() == "# R\n\nx"


def test_a_null_setting_means_the_default(s3):
    version = read(f"{NAME}#apples")[0]
    asyncio.run(server.mcp.call_tool("get_personal_context", {"section": None}))
    asyncio.run(server.mcp.call_tool("update_subsection", {
        "name": NAME, "heading": "apples", "content": "## Apples\n\nnew",
        "expected_version": version, "allow_removal": None}))
    assert "new" in s3.text()
    with pytest.raises(ToolError, match="content"):
        asyncio.run(server.mcp.call_tool("append_to_context", {"name": NAME, "content": None}))


def test_the_refusal_to_shrink_does_not_mention_headings(s3):
    store(s3, "# R\n\n" + "x" * 200)
    with pytest.raises(ValueError, match="allow_removal=true") as e:
        server.update_context(NAME, "# R\n\nx", read(NAME)[0])
    assert "heading" not in str(e.value) and "code block" not in str(e.value)


def test_an_edit_cannot_add_a_second_heading_with_its_own_address(s3):
    before = s3.text()
    with pytest.raises(ValueError, match="more than one heading.*'apples'.*Nothing was saved"):
        server.update_subsection(
            NAME, "apples", "## Apples\n\nx\n\n### Apples\n\ny", read(f"{NAME}#apples")[0])
    assert s3.text() == before


def test_an_address_without_latin_letters_ignores_case_and_how_accents_are_stored(s3):
    """A Mac can send "й" as two characters."""
    store(s3, "# R\n\n## Мой дом\n\none\n")
    for address in ("мой-дом", "Мой дом", "мои\u0306-дом"):
        assert read(f"{NAME}#{address}")[1] == "## Мой дом\n\none"


def test_an_empty_address_fits_no_heading(s3):
    with pytest.raises(ValueError, match="not found"):
        read(f"{NAME}#")


def test_a_lone_carriage_return_ends_a_line_as_in_markdown():
    assert server._headings("a\r## b  \r\n# c \n") == [(1, 2, "b"), (2, 1, "c")]


def test_one_windows_line_ending_does_not_change_the_rest(s3):
    store(s3, "# R\n\nx\r\ny\n\n## A\n\nred\n\n## B\n\nb\n")
    server.update_subsection(NAME, "a", "## A\n\ngreen", read(f"{NAME}#a")[0])
    assert s3.text() == "# R\n\nx\r\ny\n\n## A\n\ngreen\n\n## B\n\nb\n"


# --- from the independent review --------------------------------------------------------------

HIDDEN = "# R\n\n## A\n\n```sh\nrun\n\n## B\n\nb\n\n## C\n\n```sh\n# go\n```\n\n## D\n\nd\n"


def test_a_heading_edit_cannot_drop_sections_hidden_by_an_open_code_block(s3):
    """The open block in A pairs up with the one in C, so B and C look like code."""
    store(s3, HIDDEN)
    version = read(f"{NAME}#a")[0]
    fixed = "## A\n\n```sh\nrun\n```"
    with pytest.raises(ValueError, match="remove these headings.*b, c"):
        server.update_subsection(NAME, "a", fixed, version)
    assert s3.text() == HIDDEN
    assert "b, c" in server.update_subsection(NAME, "a", fixed, version, allow_removal=True)


def test_closing_an_open_code_block_is_not_taken_for_a_removal(s3):
    store(s3, HIDDEN)
    fixed = HIDDEN.replace("run\n", "run\n```\n", 1)
    assert "Removed" not in server.update_context(NAME, fixed, read(NAME)[0])
    assert s3.text() == fixed


def test_replies_say_when_an_address_stops_being_unique(s3):
    store(s3, "# R\n\n## A\n\na\n\n## B\n\n### Notes\n\nb\n")
    note = "More than one heading now has the address notes"
    edit = server.update_subsection(NAME, "a", "## A\n\n### Notes\n\nx", read(f"{NAME}#a")[0])
    assert note in edit
    assert f"{NAME}#notes (shared by 2 headings" in server.get_personal_context()
    assert note in server.append_to_context(NAME, "## Notes\n\ny")
    assert "More than one" not in server.append_to_context(NAME, "## New\n\ny")
    whole = server.update_context(NAME, s3.text() + "\n\n## New\n\nz", read(NAME)[0])
    assert "More than one heading now has the address new" in whole and "notes" not in whole


def test_a_partial_address_of_two_equal_headings_says_to_read_the_whole_file(s3):
    store(s3, "# R\n\n## A\n\n### Notes\n\none\n\n## B\n\n### Notes\n\ntwo\n")
    with pytest.raises(ValueError, match="2 headings.*'notes'.*whole file"):
        read(f"{NAME}#note")


def test_text_that_cannot_be_stored_is_not_reported_as_maybe_saved(s3):
    before = s3.text()
    with pytest.raises(ValueError) as e:
        server.append_to_context(NAME, "x", separator="\ud800")
    assert "may or may not" not in str(e.value) and s3.text() == before


def test_append_refuses_a_join_that_changes_which_lines_are_code(s3):
    """Nothing is left open here, but the first line of the block is glued to other text."""
    store(s3, "# R\n\nx")
    with pytest.raises(ValueError, match="break a code block"):
        server.append_to_context(NAME, "~~~~\n~~~\n~~~~", separator="")


def test_a_comment_in_a_closed_code_block_is_not_called_a_heading(s3):
    store(s3, "# R\n\n```sh\n# comment\n```\n\n" + HIDDEN)
    fixed = "# R\n\n```sh\nx\n```\n\n" + HIDDEN.replace("run\n", "run\n```\n", 1)
    assert "Removed" not in server.update_context(NAME, fixed, read(NAME)[0])
