import os
import pytest
from unittest.mock import patch, MagicMock
from botocore.exceptions import ClientError
from httpx import AsyncClient, ASGITransport
from asgi_lifespan import LifespanManager


@pytest.fixture
def mock_env():
    return {"MCP_BEARER_TOKEN": "test-token", "S3_BUCKET": "test-bucket"}


@pytest.fixture
def mock_s3_body():
    body = MagicMock()
    body.read.return_value = b"# Identity\n\nPlaceholder content."
    return body


def _version(data: bytes) -> str:
    """The version a client would have got by reading this whole file."""
    import server
    return server._version(data.decode())


@pytest.fixture(autouse=True)
def _clear_cache():
    """Reset the module-level ETag cache between tests."""
    import server
    server._cache.clear()
    yield
    server._cache.clear()


def test_create_app_returns_callable():
    """create_app() must return a valid ASGI callable."""
    from server import create_app
    app = create_app()
    assert callable(app)


@pytest.mark.asyncio
async def test_unauthenticated_request_returns_401(mock_env):
    """Requests without Authorization header must be rejected at ASGI layer."""
    with patch.dict(os.environ, mock_env):
        from server import create_app
        app = create_app()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post("/mcp", json={})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_mcp_initialize_responds(mock_env, mock_s3_body):
    """Authenticated MCP initialize request must get a valid JSON-RPC response."""
    with patch.dict(os.environ, mock_env), \
         patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": mock_s3_body, "ETag": '"x"'}
        from server import create_app
        app = create_app()
        # LifespanManager triggers ASGI lifespan startup (initialises FastMCP task group)
        async with LifespanManager(app) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/mcp",
                    headers={
                        "Authorization": "Bearer test-token",
                        "Accept": "application/json, text/event-stream",
                    },
                    json={
                        "jsonrpc": "2.0",
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {},
                            "clientInfo": {"name": "test", "version": "0.0.1"},
                        },
                        "id": 1,
                    },
                )
    assert response.status_code == 200
    # The MCP streamable-HTTP transport returns SSE; extract the JSON from the data line.
    import json as _json
    sse_text = response.text
    data_line = next(line for line in sse_text.splitlines() if line.startswith("data:"))
    body = _json.loads(data_line[len("data:"):].strip())
    assert body.get("jsonrpc") == "2.0"
    assert "result" in body


def test_update_context_writes_to_s3(mock_env):
    """update_context tool must write content to the correct S3 key."""
    with patch.dict(os.environ, mock_env), \
         patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": _body(b"# Old"), "ETag": '"x"'}
        from server import update_context
        result = update_context(
            "identity", "# New content", _version(b"# Old"), allow_removal=True)
        mock_s3.put_object.assert_called_once_with(
            Bucket="test-bucket",
            Key="identity.md",
            Body=b"# New content",
            IfMatch='"x"',
        )
        assert "identity" in result


def test_update_context_rejects_unknown_name(mock_env):
    """update_context tool must raise ValueError for unknown file names."""
    with patch.dict(os.environ, mock_env):
        from server import update_context
        with pytest.raises(ValueError, match="Unknown context file"):
            update_context("nonexistent", "content")


def test_update_context_rejects_empty_content(mock_env):
    """update_context must reject empty or whitespace-only content to prevent accidental wipes."""
    with patch.dict(os.environ, mock_env):
        from server import update_context
        with pytest.raises(ValueError, match="non-empty"):
            update_context("identity", "   \n  ")


def test_append_to_context_concatenates_and_writes(mock_env):
    """append_to_context fetches existing content, appends, and writes back."""
    body = MagicMock()
    body.read.return_value = b"# Identity\n\nExisting content."
    with patch.dict(os.environ, mock_env), \
         patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": body, "ETag": '"x"'}
        from server import append_to_context
        result = append_to_context("identity", "New paragraph.")
        mock_s3.get_object.assert_called_once_with(Bucket="test-bucket", Key="identity.md")
        put_kwargs = mock_s3.put_object.call_args.kwargs
        assert put_kwargs["Bucket"] == "test-bucket"
        assert put_kwargs["Key"] == "identity.md"
        assert put_kwargs["Body"] == b"# Identity\n\nExisting content.\n\nNew paragraph."
        assert "Appended" in result


def test_append_to_context_rejects_unknown_name(mock_env):
    with patch.dict(os.environ, mock_env):
        from server import append_to_context
        with pytest.raises(ValueError, match="Unknown context file"):
            append_to_context("nonexistent", "content")


def test_append_to_context_rejects_empty_content(mock_env):
    with patch.dict(os.environ, mock_env):
        from server import append_to_context
        with pytest.raises(ValueError, match="non-empty"):
            append_to_context("identity", "")


def test_get_personal_context_single_section(mock_env, mock_s3_body):
    """get_personal_context with a section name reads only that S3 key."""
    with patch.dict(os.environ, mock_env), \
         patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": mock_s3_body, "ETag": '"abc"'}
        from server import get_personal_context
        result = get_personal_context("identity")
        mock_s3.get_object.assert_called_once_with(Bucket="test-bucket", Key="identity.md")
        assert "Identity" in result


def test_get_personal_context_uses_etag_cache_on_second_call(mock_env, mock_s3_body):
    """Second call sends IfNoneMatch with cached ETag and uses cached body on 304."""
    with patch.dict(os.environ, mock_env), \
         patch("server.s3_client") as mock_s3:
        mock_s3.get_object.side_effect = [
            {"Body": mock_s3_body, "ETag": '"abc"'},
            ClientError({"Error": {"Code": "304", "Message": "Not Modified"}}, "GetObject"),
        ]
        from server import get_personal_context
        first = get_personal_context("identity")
        second = get_personal_context("identity")
        assert first == second
        assert mock_s3.get_object.call_count == 2
        second_call_kwargs = mock_s3.get_object.call_args_list[1].kwargs
        assert second_call_kwargs.get("IfNoneMatch") == '"abc"'


@pytest.mark.parametrize("code, status", [
    ("AccessDenied", 403), ("NoSuchKey", 404), ("SlowDown", 503), ("InternalError", 500),
])
def test_an_s3_error_is_not_answered_from_the_cache(mock_env, mock_s3_body, code, status):
    """Only a 304 means the cached copy is still right."""
    import server
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": mock_s3_body, "ETag": '"abc"'}
        server.get_personal_context("identity")
        mock_s3.get_object.side_effect = ClientError(
            {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "GetObject")
        with pytest.raises(ClientError, match=code):
            server.get_personal_context("identity")


def test_update_context_invalidates_cache(mock_env, mock_s3_body):
    """After update_context, the cached copy must be evicted so the next read fetches fresh."""
    import server
    with patch.dict(os.environ, mock_env), \
         patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": mock_s3_body, "ETag": '"abc"'}
        server.get_personal_context("identity")
        assert "identity.md" in server._cache
        server.update_context(
            "identity", "# Replaced", _version(mock_s3_body.read()), allow_removal=True)
        assert "identity.md" not in server._cache


def _section_fixture(bodies: dict[str, bytes]):
    """Build an s3 get_object side_effect serving per-key markdown bodies."""
    def side_effect(**kwargs):
        b = MagicMock()
        key = kwargs["Key"]
        b.read.return_value = bodies.get(key, b"# " + key.encode())
        return {"Body": b, "ETag": '"' + key + '"'}
    return side_effect


def test_get_personal_context_no_arg_returns_manifest(mock_env):
    """No section returns a lightweight index, not the full portfolio dump."""
    bodies = {
        "identity.md": b"# Identity\n\nSean - full identity text here.",
        "operational-rules.md": (
            b"# Operational Rules\n\nHow I operate.\n\n"
            b"## Deployment\n\nAlways commit first.\n\n"
            b"## Security\n\nNever log secrets."
        ),
    }
    with patch.dict(os.environ, mock_env), \
         patch("server.s3_client") as mock_s3:
        mock_s3.get_object.side_effect = _section_fixture(bodies)
        from server import get_personal_context, PORTFOLIO_FILES
        result = get_personal_context()
        # Still fetches every file to build the index...
        assert mock_s3.get_object.call_count == len(PORTFOLIO_FILES)
        # ...but identity is inlined in full while other sections are summarised.
        assert "Sean - full identity text here." in result
        assert "operational-rules#deployment" in result
        assert "operational-rules#security" in result
        # The heavy section BODY is NOT dumped into the index.
        assert "Always commit first." not in result
        assert "Never log secrets." not in result


def test_the_index_lists_every_file(mock_env):
    import server
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.side_effect = _section_fixture({"identity.md": b"# Me\n\nall of it"})
        index = server.get_personal_context()
    assert "all of it" in index
    for name in server.PORTFOLIO_FILES:
        assert name == "identity" or f"### {name} " in index


def test_get_personal_context_heading_slice(mock_env):
    """section#heading returns only that subsection, sliced at the next same-level heading."""
    body = MagicMock()
    body.read.return_value = (
        b"# Operational Rules\n\nIntro.\n\n"
        b"## Deployment\n\nAlways commit first.\nThen run deploy.sh.\n\n"
        b"## Security\n\nNever log secrets."
    )
    with patch.dict(os.environ, mock_env), \
         patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": body, "ETag": '"x"'}
        from server import get_personal_context
        result = get_personal_context("operational-rules#deployment")
        mock_s3.get_object.assert_called_once_with(
            Bucket="test-bucket", Key="operational-rules.md"
        )
        assert "Always commit first." in result
        assert "Then run deploy.sh." in result
        # Stops before the next ## heading.
        assert "Never log secrets." not in result
        assert "Intro." not in result


def test_a_section_ends_at_the_next_heading_of_its_level_or_higher(mock_env):
    text = (
        b"# T\n\n## A\n\na\n\n### A1\n\na1\n\n#### Deep\n\nd\n\n"
        b"### A2\n\na2\n\n## B\n\nb\n\n# U\n\nu\n"
    )
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.side_effect = _section_fixture({"identity.md": text})
        from server import get_personal_context
        def read(heading):
            return get_personal_context(f"identity#{heading}").split("\n", 1)[1]
        assert read("a") == text.decode()[5:text.index(b"## B")].strip()
        assert read("a1") == "### A1\n\na1\n\n#### Deep\n\nd"
        assert read("a2") == "### A2\n\na2"
        assert read("deep") == "#### Deep\n\nd"
        assert read("b") == "## B\n\nb"


def test_get_personal_context_unknown_heading_lists_available(mock_env):
    """An unmatched heading raises with the available slugs to guide the next call."""
    body = MagicMock()
    body.read.return_value = b"# Rules\n\n## Deployment\n\nx\n\n## Security\n\ny"
    with patch.dict(os.environ, mock_env), \
         patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": body, "ETag": '"x"'}
        from server import get_personal_context
        with pytest.raises(ValueError, match="deployment, security"):
            get_personal_context("operational-rules#nonexistent")


def test_get_personal_context_unknown_section_raises(mock_env):
    """A non-empty unknown section name raises instead of silently dumping everything."""
    with patch.dict(os.environ, mock_env), \
         patch("server.s3_client"):
        from server import get_personal_context
        with pytest.raises(ValueError, match="Unknown section"):
            get_personal_context("nonexistent")


def test_get_personal_context_heading_unknown_section_raises(mock_env):
    """An unknown section in section#heading form raises before any S3 fetch."""
    with patch.dict(os.environ, mock_env), \
         patch("server.s3_client") as mock_s3:
        from server import get_personal_context
        with pytest.raises(ValueError, match="Unknown section"):
            get_personal_context("nonexistent#heading")
        mock_s3.get_object.assert_not_called()


def _body(text: bytes):
    b = MagicMock()
    b.read.return_value = text
    return b


_RULES = (
    b"# Operational Rules\n\nIntro line.\n\n"
    b"## Deployment\n\nAlways commit first.\nThen run deploy.sh.\n\n"
    b"## Security\n\nNever log secrets.\n"
)


def test_update_subsection_replaces_in_place(mock_env):
    """Rewrites only the matched subsection; siblings and earlier sections untouched."""
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": _body(_RULES), "ETag": '"x"'}
        from server import update_subsection
        result = update_subsection(
            "operational-rules", "deployment",
            "## Deployment\n\nDeploy only from a clean tree.", _version(_RULES),
        )
        body = mock_s3.put_object.call_args.kwargs["Body"].decode()
        assert "Deploy only from a clean tree." in body
        assert "Always commit first." not in body          # old body replaced
        assert "## Security\n\nNever log secrets." in body  # sibling intact
        assert "Intro line." in body                        # earlier section intact
        assert body.count("## Deployment") == 1             # heading not duplicated
        assert "operational-rules#deployment" in result


def test_update_subsection_last_section_eof(mock_env):
    """Replacing the final section (no following heading) works and leaves earlier intact."""
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": _body(_RULES), "ETag": '"x"'}
        from server import update_subsection
        update_subsection("operational-rules", "security", "## Security\n\nRotate tokens.", _version(_RULES))
        body = mock_s3.put_object.call_args.kwargs["Body"].decode()
        assert body.rstrip().endswith("Rotate tokens.")
        assert "Never log secrets." not in body
        assert "Always commit first." in body               # untouched


def test_update_subsection_nested_level(mock_env):
    """A level-3 subsection is bounded by the next equal-or-higher heading, not consumed."""
    nested = (
        b"# Doc\n\n## Global\n\nintro\n\n"
        b"### Rule One\n\nold one\n\n### Rule Two\n\nold two\n\n## Next\n\ntail\n"
    )
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": _body(nested), "ETag": '"x"'}
        from server import update_subsection
        update_subsection("operational-rules", "rule-one", "### Rule One\n\nNEW ONE", _version(nested))
        body = mock_s3.put_object.call_args.kwargs["Body"].decode()
        assert "NEW ONE" in body
        assert "old one" not in body
        assert "### Rule Two\n\nold two" in body             # sibling subsection intact
        assert "## Next\n\ntail" in body


def test_update_subsection_unknown_section_raises(mock_env):
    with patch.dict(os.environ, mock_env), patch("server.s3_client"):
        from server import update_subsection
        with pytest.raises(ValueError, match="Unknown context file"):
            update_subsection("nope", "deployment", "## Deployment\n\nx")


def test_update_subsection_unknown_heading_lists_available(mock_env):
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": _body(_RULES), "ETag": '"x"'}
        from server import update_subsection
        with pytest.raises(ValueError, match="deployment, security"):
            update_subsection("operational-rules", "nonexistent", "## Nonexistent\n\nx")
        mock_s3.put_object.assert_not_called()


def test_update_subsection_exact_match_no_substring(mock_env):
    """'deploy' must NOT match 'deployment' for a destructive write."""
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": _body(_RULES), "ETag": '"x"'}
        from server import update_subsection
        with pytest.raises(ValueError, match="not found"):
            update_subsection("operational-rules", "deploy", "## Deploy\n\nx")
        mock_s3.put_object.assert_not_called()


def test_update_subsection_ambiguous_slug_raises(mock_env):
    """A slug shared by 2+ headings raises instead of overwriting the wrong one."""
    dupe = b"# F\n\n## Notes\n\nA.\n\n## Other\n\nB.\n\n## Notes\n\nC.\n"
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": _body(dupe), "ETag": '"x"'}
        from server import update_subsection
        with pytest.raises(ValueError, match="ambiguous"):
            update_subsection("current-projects", "notes", "## Notes\n\nNew.")
        mock_s3.put_object.assert_not_called()


def test_update_subsection_rejects_content_missing_heading(mock_env):
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": _body(_RULES), "ETag": '"x"'}
        from server import update_subsection
        with pytest.raises(ValueError, match="must begin with the heading"):
            update_subsection("operational-rules", "deployment", "Just body, no heading.")
        mock_s3.put_object.assert_not_called()


def test_update_subsection_rejects_another_heading(mock_env):
    """Same level, other name: the old heading would be gone and its address with it."""
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.side_effect = _section_fixture({"identity.md": b"# T\n\n## A\n\na\n"})
        from server import update_subsection
        with pytest.raises(ValueError, match="must begin with the heading"):
            update_subsection("identity", "a", "## B\n\na", _version(b"# T\n\n## A\n\na\n"))
        mock_s3.put_object.assert_not_called()


def test_update_subsection_rejects_wrong_level(mock_env):
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": _body(_RULES), "ETag": '"x"'}
        from server import update_subsection
        with pytest.raises(ValueError, match="must begin with the heading"):
            update_subsection("operational-rules", "deployment", "### Deployment\n\nx")
        mock_s3.put_object.assert_not_called()


def test_update_subsection_rejects_empty_content(mock_env):
    with patch.dict(os.environ, mock_env), patch("server.s3_client"):
        from server import update_subsection
        with pytest.raises(ValueError, match="non-empty"):
            update_subsection("operational-rules", "deployment", "   ")


def test_update_subsection_normalizes_spacing(mock_env):
    """No tripled blank lines, exactly one blank line before the following heading."""
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": _body(_RULES), "ETag": '"x"'}
        from server import update_subsection
        update_subsection("operational-rules", "deployment", "## Deployment\n\nNew body.", _version(_RULES))
        body = mock_s3.put_object.call_args.kwargs["Body"].decode()
        assert "\n\n\n" not in body
        assert "New body.\n\n## Security" in body


def test_update_subsection_invalidates_cache(mock_env):
    import server
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": _body(_RULES), "ETag": '"x"'}
        server.get_personal_context("operational-rules")
        assert "operational-rules.md" in server._cache
        server.update_subsection("operational-rules", "deployment", "## Deployment\n\nNew.", _version(_RULES))
        assert "operational-rules.md" not in server._cache


def test_update_subsection_roundtrip_is_idempotent(mock_env):
    """Reading a subsection then writing it straight back leaves the file byte-stable."""
    import server
    original = (
        "# Operational Rules\n\nIntro line.\n\n"
        "## Deployment\n\nAlways commit first.\nThen run deploy.sh.\n\n"
        "## Security\n\nNever log secrets.\n"
    )
    with patch.dict(os.environ, mock_env), patch("server.s3_client") as mock_s3:
        mock_s3.get_object.return_value = {"Body": _body(original.encode()), "ETag": '"x"'}
        section = server.get_personal_context("operational-rules#deployment")
        server.update_subsection("operational-rules", "deployment", section)
        body = mock_s3.put_object.call_args.kwargs["Body"].decode()
        assert body == original


def test_portfolio_files_list_is_complete():
    """PORTFOLIO_FILES must contain all 10 expected file names."""
    from server import PORTFOLIO_FILES
    expected = {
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
    }
    assert set(PORTFOLIO_FILES) == expected
