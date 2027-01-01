"""
A save that leaves a file over its size budget still works, and the reply says so.
All content here is made up.
"""
import pytest

import server
from tests.test_lost_edits import KEY, NAME, START, read, s3  # noqa: F401 (s3 is a fixture)

BUDGET = server.SIZE_BUDGETS[NAME]
OTHER = "tools-and-systems"


def filled(size, start=START):
    """A file of exactly `size` characters."""
    return start + "x" * (size - len(start) - 1) + "\n"


def replace_file(text, name=NAME):
    return server.update_context(name, text, read(name)[0], allow_removal=True)


def append(text, name=NAME):
    return server.append_to_context(name, text)


def replace_part(text):
    return server.update_subsection(NAME, "apples", text, read(f"{NAME}#apples")[0])


# Each tool, with a save that takes a file of a few characters over the budget.
SAVES = {
    "update_context": lambda: replace_file(filled(BUDGET + 500)),
    "append_to_context": lambda: append("x" * (BUDGET + 500)),
    "update_subsection": lambda: replace_part("## Apples\n\n" + "x" * (BUDGET + 500)),
}


@pytest.mark.parametrize("tool", SAVES)
def test_a_save_over_the_budget_is_saved_and_the_reply_says_so(s3, tool):
    reply = SAVES[tool]()
    size = len(s3.text())
    assert size > BUDGET and s3.puts == 1
    assert reply.endswith(
        f". {NAME}.md is {size:,} characters, over its budget of {BUDGET:,}. The save worked, "
        f"so don't send it again. Tell the user once in this chat, not after every save, and "
        f"offer to shorten the file. Don't remove anything without their yes. Keep every rule, "
        f"and give them the text you cut so they can keep it."
    )


def test_the_first_text_in_an_empty_file_counts_too(s3):
    s3.files[KEY] = b""
    assert "over its budget" in append("x" * (BUDGET + 1))


@pytest.mark.parametrize("name", [NAME, OTHER])
@pytest.mark.parametrize("extra, told", [(-1, False), (0, False), (1, True)])
def test_the_budget_itself_is_allowed(s3, name, extra, told):
    size = server.SIZE_BUDGETS[name] + extra
    reply = replace_file(filled(size), name)
    assert len(s3.text(f"{name}.md")) == size
    assert ("budget" in reply) is told


@pytest.mark.parametrize("extra, told", [(0, False), (1, True)])
def test_a_version_line_left_on_top_is_not_counted(s3, extra, told):
    version, _ = read(NAME)
    text = filled(BUDGET + extra)
    reply = server.update_context(
        NAME, f"<!-- version: {version} -->\n{text}", version, allow_removal=True)
    assert s3.text() == text
    assert (f"is {BUDGET + extra:,} characters, over" in reply) is told


def test_only_the_files_that_hold_rules_say_to_keep_every_rule(s3):
    for name, budget in server.SIZE_BUDGETS.items():
        reply = append("x" * (budget + 1), name)
        holds_rules = name in (NAME, "ai-assistant-instructions")
        assert ("Keep every rule, and give them the text you cut" in reply) is holds_rules, name
        assert (". Give them the text you cut so they can keep it." in reply) is not holds_rules


@pytest.mark.parametrize("tool", SAVES)
def test_a_file_without_a_budget_still_gets_a_normal_reply(s3, tool, monkeypatch):
    monkeypatch.delitem(server.SIZE_BUDGETS, NAME)
    reply = SAVES[tool]()
    assert s3.puts == 1 and len(s3.text()) > BUDGET
    assert "budget" not in reply


def test_the_notes_in_one_reply_are_joined_by_one_period(s3):
    reply = replace_file(filled(BUDGET + 1, "# Rules\n\nIntro.\n\n## Apples\n\n"))
    assert f"Removed headings: pears. {NAME}.md is " in reply
    assert ".." not in reply


def test_small_saves_say_nothing_about_size(s3):
    for reply in (replace_file(START + "more\n"), append("more"), replace_part("## Apples\n\nblue")):
        assert "budget" not in reply


def test_a_small_save_to_a_file_already_over_is_told_too(s3):
    s3.files[KEY] = filled(BUDGET + 100).encode()
    assert "over its budget" in replace_part("## Apples\n\nblue")
    assert "over its budget" in append("- one line")


def test_a_trim_that_gets_under_the_budget_is_not_told(s3):
    s3.files[KEY] = filled(BUDGET + 100).encode()
    assert "budget" not in replace_file(START)


def test_the_size_told_is_what_was_saved_after_a_clash(s3):
    def other_writer():
        s3.files[KEY] = filled(BUDGET).encode()
    s3.before_put = [other_writer]
    reply = append("- mine")
    assert f"{len(s3.text()):,} characters, over its budget" in reply


def test_characters_are_counted_the_way_the_index_counts_them(s3):
    reply = replace_file(filled(BUDGET, START + "é" * 200 + "\n"))
    assert len(s3.files[KEY]) > BUDGET
    assert "budget" not in reply


def test_the_note_comes_after_the_version_a_second_edit_needs(s3):
    reply = SAVES["update_context"]()
    assert f"version {read(NAME)[0]})" in reply
    assert reply.index("version ") < reply.index("budget")


def test_every_file_has_a_budget_and_rules_get_more_room(s3):
    assert set(server.SIZE_BUDGETS) == set(server.PORTFOLIO_FILES)
    # The numbers docs/tools.md gives.
    assert BUDGET == server.SIZE_BUDGETS["ai-assistant-instructions"] == 45_000
    assert {b for n, b in server.SIZE_BUDGETS.items() if n not in server.RULE_FILES} == {20_000}
    small = server.SIZE_BUDGETS[OTHER]
    assert f"over its budget of {small:,}" in append("x" * (small + 1), OTHER)


def test_a_file_within_budget_never_needs_reading_by_heading(s3):
    for name, budget in server.SIZE_BUDGETS.items():
        assert len(server._with_version("x" * budget)) <= server._LONGEST_ANSWER, name
