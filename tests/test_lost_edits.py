"""
No write may silently discard another write.

These run the real tools against an in-memory S3 that honours ETag and IfMatch the
way S3 does, with a hook to slip a second writer in between a tool's read and its
save. All content here is made up.
"""
import hashlib
import io
import os
import re
import ssl
import threading
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

import server

NAME = "operational-rules"
KEY = f"{NAME}.md"
START = "# Rules\n\nIntro.\n\n## Apples\n\nred\n\n## Pears\n\ngreen\n"


def _error(code, status, retries=0):
    return ClientError(
        {
            "Error": {"Code": code, "Message": code},
            "ResponseMetadata": {"HTTPStatusCode": status, "RetryAttempts": retries},
        },
        "PutObject",
    )


class FakeS3:
    def __init__(self, files):
        self.files = {k: v.encode() for k, v in files.items()}
        self.lock = threading.Lock()
        self.before_put = []  # one callable is popped and run ahead of each put
        self.puts = 0

    def _etag(self, key):
        return '"' + hashlib.md5(self.files[key]).hexdigest() + '"'

    def text(self, key=KEY):
        return self.files[key].decode()

    def get_object(self, Bucket, Key, IfNoneMatch=None):
        with self.lock:
            if IfNoneMatch == self._etag(Key):
                raise _error("304", 304)
            return {"Body": io.BytesIO(self.files[Key]), "ETag": self._etag(Key)}

    def put_object(self, Bucket, Key, Body, IfMatch=None):
        if self.before_put:
            self.before_put.pop(0)()
        with self.lock:
            if IfMatch is not None and IfMatch != self._etag(Key):
                raise _error("PreconditionFailed", 412)
            self.files[Key] = Body
            self.puts += 1


@pytest.fixture
def s3():
    fake = FakeS3({f"{n}.md": f"# {n}\n\ntext\n" for n in server.PORTFOLIO_FILES} | {KEY: START})
    with patch.dict(os.environ, {"S3_BUCKET": "test-bucket"}), \
         patch("server.s3_client", fake), patch("server.time.sleep"):
        server._cache.clear()
        yield fake
        server._cache.clear()


def read(address):
    """Read like a client does: returns (version, text without the version line)."""
    first, _, text = server.get_personal_context(address).partition("\n")
    return re.fullmatch(r"<!-- version: (\w+) -->", first).group(1), text


def other_edit(s3, old, new):
    """Another writer changes the file directly, outside the tool under test."""
    def go():
        s3.files[KEY] = s3.text().replace(old, new).encode()
    return go


# --- reads carry a version ---------------------------------------------------

def test_reads_start_with_a_version_line(s3):
    assert read(NAME)[1] == START
    assert read(f"{NAME}#apples")[1] == "## Apples\n\nred"


def test_section_version_ignores_edits_elsewhere_in_the_file(s3):
    before = read(f"{NAME}#apples")[0]
    other_edit(s3, "green", "yellow")()
    assert read(f"{NAME}#apples")[0] == before
    other_edit(s3, "red", "pink")()
    assert read(f"{NAME}#apples")[0] != before


# --- update_context ----------------------------------------------------------

def test_whole_file_write_with_current_version_saves(s3):
    version, text = read(NAME)
    result = server.update_context(NAME, text + "more\n", expected_version=version)
    assert s3.text() == START + "more\n"
    assert read(NAME)[0] in result  # the next edit needs no re-read


def test_whole_file_write_from_an_old_copy_is_refused(s3):
    version, text = read(NAME)
    other_edit(s3, "green", "yellow")()
    with pytest.raises(ValueError, match="changed since"):
        server.update_context(NAME, text + "more\n", expected_version=version)
    assert s3.text() == START.replace("green", "yellow")


def test_whole_file_write_refused_when_overtaken_between_read_and_save(s3):
    version, text = read(NAME)
    s3.before_put = [other_edit(s3, "green", "yellow")]
    with pytest.raises(ValueError, match="changed since"):
        server.update_context(NAME, text + "more\n", expected_version=version)
    assert s3.text() == START.replace("green", "yellow")


def test_whole_file_write_without_a_version_is_refused(s3):
    with pytest.raises(ValueError, match="expected_version is required.*get_personal_context") as e:
        server.update_context(NAME, "# Rules\n\nnew\n")
    assert s3.text() == START
    # Handing out the current version here would let a client overwrite text it never read.
    assert read(NAME)[0] not in str(e.value)


def test_version_line_left_in_the_content_counts_and_is_not_saved(s3):
    """A client whose tool list predates expected_version can still write."""
    server.update_context(NAME, server.get_personal_context(NAME) + "more\n")
    assert s3.text() == START + "more\n"
    server.update_subsection(
        NAME, "apples", server.get_personal_context(f"{NAME}#apples") + "\npink"
    )
    assert "red\npink\n\n## Pears" in s3.text()
    server.append_to_context(NAME, server.get_personal_context(f"{NAME}#pears"))
    assert "version:" not in s3.text()


def test_old_text_sent_with_a_fresh_version_is_refused(s3):
    """The version line still on top of the old text gives it away."""
    old = server.get_personal_context(NAME)
    other_edit(s3, "green", "yellow")()
    with pytest.raises(ValueError, match="changed since"):
        server.update_context(NAME, old + "more\n", expected_version=read(NAME)[0])
    assert s3.text() == START.replace("green", "yellow")


EXAMPLE = "```\n<!-- version: 1a2b3c4d5e6f -->\n```\n\n  <!-- version: 1a2b3c4d5e6f -->\n\nend"


def test_whole_file_write_keeps_a_version_line_in_the_body(s3):
    """Only the line on top is ours. One further down is the operator's own text."""
    text = f"# Rules\n\n{EXAMPLE}\n"
    server.update_context(
        NAME, f"<!-- version: {read(NAME)[0]} -->\n{text}", allow_removal=True)
    assert s3.text() == text


def test_heading_write_keeps_a_version_line_in_the_body(s3):
    block = f"## Apples\n\n{EXAMPLE}"
    server.update_subsection(NAME, "apples", block, read(f"{NAME}#apples")[0])
    assert read(f"{NAME}#apples")[1] == block


def test_append_keeps_a_version_line_in_the_body(s3):
    server.append_to_context(NAME, f"## Plums\n\n{EXAMPLE}")
    assert s3.text().endswith(f"## Plums\n\n{EXAMPLE}")


def test_file_that_starts_with_its_own_version_line_round_trips(s3):
    """A read puts our line above the file's own, and only ours comes off again."""
    text = f"<!-- version: 1a2b3c4d5e6f -->\n{START}"
    s3.files[KEY] = text.encode()
    server.update_context(NAME, server.get_personal_context(NAME) + "more\n")
    assert s3.text() == text + "more\n"


def test_other_comments_that_mention_a_version_are_kept(s3):
    text = "<!-- version: 3 -->\n# Rules\n"
    server.update_context(NAME, text, expected_version=read(NAME)[0], allow_removal=True)
    assert s3.text() == text


@pytest.mark.parametrize("form", [" {} ", "<!-- version: {} -->", "version: {}", '"{}"'])
def test_version_is_accepted_however_it_was_copied(s3, form):
    version, text = read(NAME)
    server.update_context(NAME, text + "more\n", expected_version=form.format(version).upper())
    assert s3.text() == START + "more\n"


def test_something_that_is_not_a_version_is_not_called_out_of_date(s3):
    with pytest.raises(ValueError, match="expected_version is required"):
        server.update_context(NAME, "# Rules\n", expected_version="latest")


def test_version_line_counts_after_blank_lines(s3):
    server.update_context(NAME, "\n\n" + server.get_personal_context(NAME) + "more\n")
    assert s3.text() == START + "more\n"


@pytest.mark.parametrize("ending", ["\r\n", "  \n", "\t\r\n"])
def test_version_line_counts_with_other_line_endings(s3, ending):
    line, _, text = server.get_personal_context(NAME).partition("\n")
    server.update_context(NAME, line + ending + text + "more\n")
    assert s3.text() == START + "more\n"


OWN = "<!-- version: 1a2b3c4d5e6f -->\n"


def test_file_that_starts_with_its_own_version_line_saves_with_expected_version(s3):
    """The documented way: the version goes in expected_version, the read's line comes off."""
    s3.files[KEY] = (OWN + START).encode()
    version, text = read(NAME)
    result = server.update_context(NAME, text + "more\n", expected_version=version)
    assert s3.text() == OWN + START + "more\n"
    assert read(NAME)[0] in result


def test_own_version_line_does_not_hide_an_old_copy(s3):
    s3.files[KEY] = (OWN + START).encode()
    version, text = read(NAME)
    old = server.get_personal_context(NAME)
    other_edit(s3, "green", "yellow")()
    now = s3.text()
    with pytest.raises(ValueError, match="changed since"):
        server.update_context(NAME, text + "more\n", expected_version=version)
    with pytest.raises(ValueError, match="changed since"):
        server.update_context(NAME, old + "more\n", expected_version=read(NAME)[0])
    assert s3.text() == now


def test_the_version_of_the_text_being_sent_is_not_enough(s3):
    """It proves nothing about having seen the text that is stored."""
    new = "# Rules\n\nnew\n"
    with pytest.raises(ValueError, match="changed since"):
        server.update_context(NAME, new, expected_version=server._version(new))
    block = "## Apples\n\npink"
    with pytest.raises(ValueError, match="changed since"):
        server.update_subsection(NAME, "apples", block, server._version(block))
    assert s3.text() == START


# --- update_subsection -------------------------------------------------------

def test_overlapping_edits_to_different_headings_both_survive(s3):
    version, _ = read(f"{NAME}#apples")
    s3.before_put = [other_edit(s3, "green", "yellow")]
    server.update_subsection(NAME, "apples", "## Apples\n\npink", expected_version=version)
    assert s3.text() == START.replace("red", "pink").replace("green", "yellow")


def test_heading_write_from_an_old_copy_is_refused(s3):
    version, _ = read(f"{NAME}#apples")
    other_edit(s3, "red", "crimson")()
    with pytest.raises(ValueError, match="changed since"):
        server.update_subsection(NAME, "apples", "## Apples\n\npink", expected_version=version)
    assert s3.text() == START.replace("red", "crimson")


def test_heading_write_refused_when_same_heading_is_overtaken(s3):
    version, _ = read(f"{NAME}#apples")
    s3.before_put = [other_edit(s3, "red", "crimson")]
    with pytest.raises(ValueError, match="changed since"):
        server.update_subsection(NAME, "apples", "## Apples\n\npink", expected_version=version)
    assert s3.text() == START.replace("red", "crimson")


def test_heading_write_without_a_version_is_refused(s3):
    with pytest.raises(ValueError, match="expected_version is required.*get_personal_context"):
        server.update_subsection(NAME, "apples", "## Apples\n\npink")
    assert s3.text() == START


def test_heading_write_accepts_the_whole_file_version(s3):
    version, _ = read(NAME)
    server.update_subsection(NAME, "apples", "## Apples\n\npink", expected_version=version)
    assert "pink" in s3.text()


def test_heading_write_returns_the_version_for_the_next_edit(s3):
    version, _ = read(f"{NAME}#apples")
    result = server.update_subsection(
        NAME, "apples", "## Apples\n\npink\n\n\n", expected_version=version
    )
    assert read(f"{NAME}#apples")[0] in result


def test_resending_an_edit_that_adds_a_heading_does_not_add_it_twice(s3):
    """The section's own version can't see the added neighbour, so it isn't enough."""
    block = "## Apples\n\nred\n\n## Plums\n\nblue"
    section_version, _ = read(f"{NAME}#apples")
    file_version, _ = read(NAME)
    with pytest.raises(ValueError, match="whole file"):
        server.update_subsection(NAME, "apples", block, expected_version=section_version)
    server.update_subsection(NAME, "apples", block, expected_version=file_version)
    with pytest.raises(ValueError):
        server.update_subsection(NAME, "apples", block, expected_version=file_version)
    assert s3.text().count("## Plums") == 1


def test_adding_a_child_heading_needs_only_the_section_version(s3):
    version, _ = read(f"{NAME}#apples")
    block = "## Apples\n\nred\n\n### Plums\n\nblue"
    server.update_subsection(NAME, "apples", block, expected_version=version)
    assert "### Plums" in s3.text()


# --- append_to_context -------------------------------------------------------

def test_overlapping_appends_both_survive(s3):
    s3.before_put = [lambda: server.append_to_context(NAME, "second")]
    server.append_to_context(NAME, "first")
    assert s3.text() == START.rstrip() + "\n\nsecond\n\nfirst"


def test_identical_overlapping_appends_are_both_kept(s3):
    s3.before_put = [lambda: server.append_to_context(NAME, "same")]
    server.append_to_context(NAME, "same")
    assert s3.text().count("same") == 2


def test_append_drops_only_a_version_line_that_came_from_a_read(s3):
    server.append_to_context(NAME, OWN + "my own notes")
    assert s3.text().endswith(OWN + "my own notes")
    server.append_to_context(NAME, server.get_personal_context(f"{NAME}#apples") + "\n")
    assert s3.text().endswith("my own notes\n\n## Apples\n\nred\n")


def test_many_writers_at_once_lose_nothing(s3):
    done, refused = [], []

    def work(i):
        try:
            server.append_to_context(NAME, f"entry-{i}.")
            done.append(i)
        except ValueError:
            refused.append(i)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(done) + len(refused) == 20
    for i in range(20):
        assert s3.text().count(f"entry-{i}.") == (1 if i in done else 0)


# --- clashes the tool cannot settle -------------------------------------------

def test_endless_clashes_give_up_loudly(s3):
    n = iter(range(100))
    s3.before_put = [lambda: s3.files.update({KEY: f"# Rules\n\n{next(n)}\n".encode()})] * 100
    with pytest.raises(ValueError, match="[Nn]othing was saved"):
        server.append_to_context(NAME, "mine")
    assert "mine" not in s3.text()


def test_409_is_retried(s3):
    def conflict():
        raise _error("ConditionalRequestConflict", 409)
    s3.before_put = [conflict]
    server.append_to_context(NAME, "mine")
    assert s3.text().count("mine") == 1


def test_other_s3_errors_are_not_swallowed(s3):
    def denied():
        raise _error("AccessDenied", 403)
    s3.before_put = [denied]
    with pytest.raises(ClientError, match="AccessDenied"):
        server.append_to_context(NAME, "mine")


def _landed_but_reply_lost(s3, body, then=lambda: None):
    """boto3's own retry: try 1 saves but its reply is lost, so try 2 gets a 412."""
    def go():
        s3.files[KEY] = body.encode()
        then()
        raise _error("PreconditionFailed", 412, retries=1)
    return go


def test_append_that_landed_on_a_lost_reply_is_not_added_twice(s3):
    s3.before_put = [_landed_but_reply_lost(s3, START.rstrip() + "\n\nmine")]
    server.append_to_context(NAME, "mine")
    assert s3.text().count("mine") == 1


def test_whole_file_write_that_landed_on_a_lost_reply_succeeds(s3):
    version, _ = read(NAME)
    s3.before_put = [_landed_but_reply_lost(s3, "# Rules\n\nnew\n")]
    assert "Updated" in server.update_context(
        NAME, "# Rules\n\nnew\n", expected_version=version, allow_removal=True)


def test_lost_reply_then_another_edit_says_it_is_unsure(s3):
    """Saved or not cannot be told apart here, so the tool must not claim either."""
    s3.before_put = [_landed_but_reply_lost(
        s3, START.rstrip() + "\n\nmine", then=other_edit(s3, "red", "crimson"))]
    with pytest.raises(ValueError, match="may or may not"):
        server.append_to_context(NAME, "mine")
    assert s3.text().count("mine") == 1


def test_first_try_landing_after_a_409_is_not_added_twice(s3):
    """boto3's retry clashes with its own first try, which lands only later."""
    def conflict():
        raise _error("ConditionalRequestConflict", 409, retries=1)

    def first_try_lands():
        s3.files[KEY] = (START.rstrip() + "\n\nmine").encode()
    s3.before_put = [conflict, first_try_lands]
    server.append_to_context(NAME, "mine")
    assert s3.text().count("mine") == 1


@pytest.mark.parametrize("error", [
    _error("ServiceUnavailable", 503), ReadTimeoutError(endpoint_url="http://s3"),
])
def test_a_save_with_no_clear_answer_says_so(s3, error):
    def no_answer():
        raise error
    s3.before_put = [no_answer]
    with pytest.raises(ValueError, match="may or may not"):
        server.append_to_context(NAME, "mine")


def _clash_after_resend():
    raise _error("ConditionalRequestConflict", 409, retries=1)


def test_giving_up_after_a_possible_save_does_not_claim_nothing_was_saved(s3):
    s3.before_put = [_clash_after_resend] * 100
    with pytest.raises(ValueError, match="may or may not"):
        server.append_to_context(NAME, "mine")


def test_any_error_after_a_possible_save_says_it_is_unsure(s3):
    """The re-read that should settle it can fail too, and so can a later save."""
    def then_reads_fail():
        def broken(**_):
            raise _error("InternalError", 500)
        s3.get_object = broken
        _clash_after_resend()
    s3.before_put = [then_reads_fail]
    with pytest.raises(ValueError, match="may or may not"):
        server.append_to_context(NAME, "mine")


def test_a_denied_save_after_a_possible_save_says_it_is_unsure(s3):
    def denied():
        raise _error("AccessDenied", 403)
    s3.before_put = [_clash_after_resend, denied]
    with pytest.raises(ValueError, match="may or may not"):
        server.append_to_context(NAME, "mine")


@pytest.mark.parametrize("code, status", [
    ("RequestTimeout", 400), ("AccessDenied", 403), ("TooManyRequests", 429),
])
def test_an_error_on_boto3s_own_second_try_says_it_is_unsure(s3, code, status):
    """Try 1 saved and its reply was lost. What try 2 answers says nothing about that."""
    def go():
        s3.files[KEY] = (START.rstrip() + "\n\nmine").encode()
        raise _error(code, status, retries=1)
    s3.before_put = [go]
    with pytest.raises(ValueError, match="may or may not"):
        server.append_to_context(NAME, "mine")


@pytest.mark.parametrize("error", [
    ssl.SSLError("broken"), UnicodeDecodeError("utf-8", b"x", 0, 1, "broken"),
])
def test_even_an_odd_error_after_a_possible_save_says_it_is_unsure(s3, error):
    def then_reads_fail():
        def broken(**_):
            raise error
        s3.get_object = broken
        _clash_after_resend()
    s3.before_put = [then_reads_fail]
    with pytest.raises(ValueError, match="may or may not") as e:
        server.append_to_context(NAME, "mine")
    assert e.value.__cause__ is error


def test_a_redirect_is_a_clear_no(s3):
    def redirect():
        raise _error("TemporaryRedirect", 307)
    s3.before_put = [redirect]
    with pytest.raises(ClientError, match="TemporaryRedirect"):
        server.append_to_context(NAME, "mine")


# --- time limits ----------------------------------------------------------------

LAMBDA_TIMEOUT = 30  # docs/setup.md


def test_one_stuck_call_fits_inside_the_lambda_timeout():
    """The last call starts at the deadline, then every step of every try gets stuck."""
    c = server.s3_client.meta.config
    assert c.retries["mode"] == "standard"  # legacy retries more, and waits longer
    tries = c.retries["total_max_attempts"]
    waits = sum(2**i for i in range(tries - 1))
    connect = 2 * c.connect_timeout  # TCP, then TLS
    get = tries * (connect + c.read_timeout) + waits + c.read_timeout  # then the body
    put = tries * (connect + 1 + c.read_timeout) + waits  # 1s: botocore's 100 Continue
    spare = 3  # Lambda's and the MCP layer's own work
    assert server._SAVE_DEADLINE + max(get, put) + spare <= LAMBDA_TIMEOUT


@pytest.mark.parametrize("clash, message", [
    (lambda: (_ for _ in ()).throw(_error("PreconditionFailed", 412)), "[Nn]othing was saved"),
    (_clash_after_resend, "may or may not"),
])
def test_a_slow_save_stops_before_lambda_does(s3, clash, message):
    clock = [0.0]

    def slow_clash():
        clock[0] += server._SAVE_DEADLINE + 1
        clash()
    s3.before_put = [slow_clash]
    with patch("server.time.monotonic", lambda: clock[0]), \
         patch.object(s3, "get_object", wraps=s3.get_object) as get, \
         pytest.raises(ValueError, match=message):
        server.append_to_context(NAME, "mine")
    assert "mine" not in s3.text()
    assert get.call_count == 1  # no second read: it could outlast Lambda too


def test_a_slow_read_leaves_no_time_to_save(s3):
    """A save started late could be cut off by Lambda before it can report."""
    clock, real = [0.0], s3.get_object

    def slow(**kw):
        clock[0] += server._SAVE_DEADLINE + 1
        return real(**kw)
    s3.get_object = slow
    with patch("server.time.monotonic", lambda: clock[0]), \
         pytest.raises(ValueError, match="[Nn]othing was saved"):
        server.append_to_context(NAME, "mine")
    assert s3.puts == 0


# --- the runtime's own boto3 --------------------------------------------------

def test_startup_fails_if_boto3_cannot_do_conditional_writes():
    """Fails SnapStart init, so deploy.sh never points the live alias at it."""
    class Old:
        class meta:
            class service_model:
                @staticmethod
                def operation_model(_):
                    return type("Op", (), {"input_shape": type("S", (), {"members": {"Key": 1}})})
    with pytest.raises(RuntimeError, match="IfMatch"):
        server._require_conditional_writes(Old)
    server._require_conditional_writes(server.s3_client)
