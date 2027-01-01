"""
A save must not remove more than the client said it would.

Same in-memory S3 as test_lost_edits.py. All content here is made up.
"""
import asyncio
import time

import pytest
from mcp.server.fastmcp.exceptions import ToolError

import server
from tests.test_lost_edits import KEY, NAME, read, s3  # noqa: F401 (s3 is a fixture)

FAMILY = (
    "# Rules\n\nIntro.\n\n## Fruit\n\nAbout fruit.\n\n### Apples\n\nred\n\n"
    "### Pears\n\ngreen\n\n## Tools\n\nhammer\n"
)
CODE = (
    "# Rules\n\n## Build\n\nRun this:\n\n```bash\n# build it\nmake\n\n## not a heading\n```\n\n"
    "Then ship.\n\n## Tools\n\nhammer\n"
)


def store(s3, text):
    s3.files[KEY] = text.encode()


# --- headings that would vanish ------------------------------------------------

def test_new_intro_for_a_parent_does_not_delete_its_children(s3):
    store(s3, FAMILY)
    version, _ = read(f"{NAME}#fruit")
    with pytest.raises(ValueError, match="allow_removal.*") as e:
        server.update_subsection(NAME, "fruit", "## Fruit\n\nNew intro.", version)
    assert "apples" in str(e.value) and "pears" in str(e.value)
    assert "tools" not in str(e.value)
    assert s3.text() == FAMILY


def test_the_top_title_does_not_replace_the_whole_file(s3):
    store(s3, FAMILY)
    with pytest.raises(ValueError, match="allow_removal"):
        server.update_subsection(NAME, "rules", "# Rules\n\nx", read(f"{NAME}#rules")[0])
    assert s3.text() == FAMILY


def test_children_go_when_the_client_says_so(s3):
    store(s3, FAMILY)
    version, _ = read(f"{NAME}#fruit")
    server.update_subsection(NAME, "fruit", "## Fruit\n\nNew.", version, allow_removal=True)
    assert s3.text() == "# Rules\n\nIntro.\n\n## Fruit\n\nNew.\n\n## Tools\n\nhammer\n"


def test_children_sent_back_need_no_permission(s3):
    store(s3, FAMILY)
    version, text = read(f"{NAME}#fruit")
    server.update_subsection(NAME, "fruit", text.replace("About", "All about"), version)
    assert s3.text() == FAMILY.replace("About", "All about")


def test_one_of_two_headings_with_the_same_name_counts_as_removed(s3):
    text = "# Rules\n\n## Fruit\n\n### Notes\n\none\n\n### Notes\n\ntwo\n"
    store(s3, text)
    with pytest.raises(ValueError, match="notes"):
        server.update_subsection(
            NAME, "fruit", "## Fruit\n\n### Notes\n\none", read(f"{NAME}#fruit")[0])
    assert s3.text() == text


def test_a_heading_without_latin_letters_is_named_as_written(s3):
    text = "# Rules\n\n## Fruit\n\n### 日本語\n\none\n"
    store(s3, text)
    with pytest.raises(ValueError, match="日本語"):
        server.update_subsection(NAME, "fruit", "## Fruit\n\nx", read(f"{NAME}#fruit")[0])


def test_whole_file_write_that_loses_a_heading_is_refused(s3):
    store(s3, FAMILY)
    version, text = read(NAME)
    cut = text[: text.index("## Tools")]
    with pytest.raises(ValueError, match="tools") as e:
        server.update_context(NAME, cut, version)
    assert "apples" not in str(e.value)
    assert s3.text() == FAMILY
    server.update_context(NAME, cut, version, allow_removal=True)
    assert s3.text() == cut


def test_an_old_copy_is_called_old_before_anything_else(s3):
    store(s3, FAMILY)
    version, _ = read(NAME)
    store(s3, FAMILY.replace("hammer", "saw"))
    with pytest.raises(ValueError, match="changed since"):
        server.update_context(NAME, "# Rules\n", version)


def test_allow_removal_does_not_cover_text_the_client_never_saw(s3):
    """Another client adds a child between our read and our save."""
    store(s3, FAMILY)
    version, text = read(NAME)
    s3.before_put = [lambda: store(s3, FAMILY + "\n## New\n\nx\n")]
    with pytest.raises(ValueError, match="changed since"):
        server.update_context(NAME, text, version, allow_removal=True)
    assert "## New" in s3.text()


# --- cut-off text -------------------------------------------------------------------

@pytest.mark.parametrize("keep, ok", [(69, False), (71, True)])
def test_a_file_that_shrinks_by_over_30_percent_is_refused(s3, keep, ok):
    store(s3, "# R\n" + "x" * 96)
    version, text = read(NAME)
    if ok:
        server.update_context(NAME, text[:keep], version)
        assert len(s3.text()) == keep
    else:
        with pytest.raises(ValueError, match="100 to 69 characters.*allow_removal"):
            server.update_context(NAME, text[:keep], version)
        assert len(s3.text()) == 100
        server.update_context(NAME, text[:keep], version, allow_removal=True)
        assert len(s3.text()) == keep


def test_replies_give_the_old_and_new_size(s3):
    store(s3, FAMILY)
    version, text = read(NAME)
    new = text + "more\n"
    assert f"{len(text)} to {len(new)} characters" in server.update_context(NAME, new, version)
    version, old = read(f"{NAME}#apples")
    block = "### Apples\n\ncrimson"
    result = server.update_subsection(NAME, "apples", block, version)
    assert f"{len(old)} to {len(block)} characters" in result


CUT = "```bash\nmake"


def test_a_code_block_that_never_closes_is_refused(s3):
    """Cut off inside a code block, it would swallow the headings after it."""
    store(s3, CODE)
    with pytest.raises(ValueError, match="never closes"):
        server.update_subsection(
            NAME, "tools", f"## Tools\n\n{CUT}", read(f"{NAME}#tools")[0], allow_removal=True)
    with pytest.raises(ValueError, match="never closes"):
        server.update_context(NAME, f"{CODE}\n{CUT}", read(NAME)[0], allow_removal=True)
    with pytest.raises(ValueError, match="never closes"):
        server.append_to_context(NAME, CUT)
    assert s3.text() == CODE


@pytest.mark.parametrize("item", [
    "- ```sh\n  make\n  ```", "10. ```sh\n    make\n    ```", "```\n- ```\n```",
])
def test_a_code_block_opened_on_a_list_line_can_be_saved(s3, item):
    server.append_to_context(NAME, item)
    assert item in s3.text()


def test_the_refusal_points_at_the_block(s3):
    with pytest.raises(ValueError, match=r"line 3 \(```sh\)"):
        server.append_to_context(NAME, "## New\n\n```sh\nmake\n\n~~~\nsecond")


@pytest.mark.parametrize("text", [
    "## New1\n\n```sh\na\n\n## New2\n\n```sh\nb\n```",   # New1's closing line is missing
    "```markdown\n```bash\nx\n```\n```",                   # blocks of the same length, nested
])
def test_a_block_that_opens_inside_another_is_refused(s3, text):
    """The fences can still pair up, and then hide the headings between them."""
    with pytest.raises(ValueError, match="longer fence"):
        server.append_to_context(NAME, text)
    version, old = read(NAME)
    with pytest.raises(ValueError, match="longer fence"):
        server.update_context(NAME, f"{old}\n{text}", version, allow_removal=True)
    server.append_to_context(NAME, f"````markdown\n{text}\n````")
    assert text in s3.text()


def test_an_open_block_in_the_separator_is_refused(s3):
    before = s3.text()
    with pytest.raises(ValueError, match="never closes"):
        server.append_to_context(NAME, "text", separator="\n\n```\n")
    assert s3.text() == before


STRAY = "# R\n\n## A\n\n```\nopen\n\n## B\n\nplain\n\n## C\n\nc text\n"


def test_a_stray_fence_already_in_the_file_does_not_hide_headings(s3):
    store(s3, STRAY)
    version, _ = read(f"{NAME}#b")
    with pytest.raises(ValueError, match=r"line 5 \(```\).*[Nn]othing was saved"):
        server.update_subsection(NAME, "b", "## B\n\n```sh\nmake\n```", version)
    with pytest.raises(ValueError, match=r"line 5 \(```\).*[Nn]othing was saved"):
        server.append_to_context(NAME, "## New\n\n```sh\nx\n```")
    assert s3.text() == STRAY


def test_a_code_block_after_a_stray_fence_is_still_code(s3):
    """Or writing to "x" would delete everything after it, Kept included, unnoticed."""
    text = (
        "# R\n\n## A\n\n~~~\nopen\n\n## B\n\n```sh\n# x\n```\n\n"
        "## Kept\n\n- ```sh\n  y\n  ```\n"
    )
    store(s3, text)
    assert [h[2] for h in server._headings(text)] == ["R", "A", "B", "Kept"]
    with pytest.raises(ValueError, match="not found"):
        server.update_subsection(NAME, "x", "# x\n", read(NAME)[0])
    server.update_subsection(NAME, "b", "## B\n\nnew", read(f"{NAME}#b")[0])
    assert "## Kept" in s3.text()


@pytest.mark.parametrize("line", ["```a", "- ```a", "~~~", "````", "   ```a"])
def test_finding_code_blocks_is_fast_on_a_big_file(line):
    start = time.perf_counter()
    server._code_blocks("```\n" + f"{line}\n" * (65_000 // len(line)) + "x\n")
    assert time.perf_counter() - start < 2


def test_saves_without_a_code_block_still_work_next_to_a_stray_fence(s3):
    store(s3, STRAY)
    server.update_subsection(NAME, "b", "## B\n\nnew", read(f"{NAME}#b")[0])
    server.append_to_context(NAME, "## New\n\nx")
    assert [h[2] for h in server._headings(s3.text())] == ["R", "A", "B", "C", "New"]
    fixed = s3.text().replace("open\n", "open\n```\n")
    server.update_context(NAME, fixed, read(NAME)[0])
    assert s3.text() == fixed


# --- unknown settings ------------------------------------------------------------------

@pytest.mark.parametrize("tool, args", [
    ("update_context", {"content": "# Rules\n"}),
    ("append_to_context", {"content": "x"}),
    ("update_subsection", {"heading": "apples", "content": "## Apples\n\nx"}),
])
def test_an_unknown_setting_is_refused_not_ignored(s3, tool, args):
    before = s3.text()
    version = read(NAME)[0]
    if tool != "append_to_context":
        args = args | {"expected_version": version, "allow_removal": True}
    with pytest.raises(ToolError, match="dry_run"):
        asyncio.run(server.mcp.call_tool(tool, {"name": NAME, **args, "dry_run": True}))
    assert s3.text() == before
    asyncio.run(server.mcp.call_tool(tool, {"name": NAME, **args}))
    assert s3.text() != before


def test_clients_are_told_unknown_settings_are_refused():
    schemas = {t.name: t.inputSchema for t in asyncio.run(server.mcp.list_tools())}
    for tool in ("update_context", "append_to_context", "update_subsection"):
        assert schemas[tool]["additionalProperties"] is False
    assert "allow_removal" in schemas["update_subsection"]["properties"]


# --- code blocks -----------------------------------------------------------------------

def test_a_comment_in_a_code_block_is_not_a_heading(s3):
    store(s3, CODE)
    assert read(f"{NAME}#build")[1] == CODE[CODE.index("## Build"): CODE.index("\n\n## Tools")]
    with pytest.raises(ValueError, match="not found"):
        server.update_subsection(NAME, "build-it", "# build it\n\nx", read(NAME)[0])
    assert "build-it" not in server.get_personal_context()
    assert s3.text() == CODE


def test_editing_a_section_with_a_code_block_replaces_all_of_it(s3):
    store(s3, CODE)
    version, text = read(f"{NAME}#build")
    server.update_subsection(NAME, "build", text.replace("make", "make all"), version)
    assert s3.text() == CODE.replace("make", "make all")


@pytest.mark.parametrize("block, inside", [
    ("```\n# x\n```", True),
    ("~~~\n# x\n~~~", True),
    ("   ```sh\n# x\n   ```", True),
    ("````\n```\n# x\n````", True),          # a shorter fence does not close it
    ("```\n~~~\n# x\n```", True),             # nor does the other kind
    ("```\n```sh\n# x\n```", True),           # nor one with a language
    ("```\ny\n```\n# x", False),
    ("``` a`b\n# x\n```", False),             # inline code, not a fence
    ("    ```\n# x\n    ```", False),         # indented code, not a fence
    ("``\n# x\n``", False),
    ("```\n# x", False),                      # never closes: hide nothing
    ("```\r\n# x\r\n```\r\n", True),
    ("- ```sh\n# x\n  ```", True),             # opened on a list line
    ("10. ```sh\n# x\n    ```", True),
    ("```\n    ```\n# x\n```", True),         # indented too far to close it
    ("```\n- - ```\n# x\n      ```", True),    # a stray fence, then a real block
    ("- ```sh\n# x\n\t```\n# y", "x"),        # closed by a line that starts with a tab
])
def test_what_counts_as_a_code_block(block, inside):
    found = [text for _, _, text in server._headings(f"## A\n\n{block}\n\n## B\n")]
    if inside == "x":  # only x is inside; y comes after the block
        assert found == ["A", "y", "B"]
    else:
        assert found == (["A", "B"] if inside else ["A", "x", "B"])


# --- appending a copy of a read ---------------------------------------------------------------

@pytest.mark.parametrize("change", [
    lambda t: t, lambda t: t.rstrip("\n"), lambda t: t + "\n\n", lambda t: t.replace("\n", "\r\n"),
])
@pytest.mark.parametrize("address", [NAME, f"{NAME}#apples"])
def test_appending_a_copy_of_a_read_leaves_its_version_line_out(s3, address, change):
    server.append_to_context("identity", change(server.get_personal_context(address)))
    assert "version:" not in s3.text("identity.md")
