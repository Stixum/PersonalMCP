"""
Calls the Lambda entry point the way the Function URL does, against an in-memory S3.

`handler` exists only when server.py is loaded on Lambda, so it is loaded again here.
"""
import asyncio
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests.test_lost_edits import FakeS3

SERVER = Path(__file__).resolve().parent.parent / "server.py"


def load_server():
    spec = importlib.util.spec_from_file_location("server_on_lambda", SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def lambda_server(monkeypatch):
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    monkeypatch.setenv("MCP_BEARER_TOKEN", "test-token")
    module = load_server()
    module.s3_client = FakeS3({f"{n}.md": "# T\n\ntext\n" for n in module.PORTFOLIO_FILES})
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.call_later(10, loop.stop)  # so a request that never ends fails the test
    yield module
    loop.close()
    asyncio.set_event_loop(None)


def call(server, method="POST", token="test-token", **params):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    event = {
        "version": "2.0", "routeKey": "$default", "rawPath": "/mcp", "rawQueryString": "",
        "headers": {
            "authorization": f"Bearer {token}", "host": "example.invalid",
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
        },
        "requestContext": {
            "stage": "$default",
            "http": {
                "method": method, "path": "/mcp", "protocol": "HTTP/1.1",
                "sourceIp": "192.0.2.1", "userAgent": "test",
            },
        },
        "body": json.dumps(body), "isBase64Encoded": False,
    }
    return server.handler(event, None)


def test_a_warm_copy_answers_more_than_once(lambda_server):
    """FastMCP's session manager runs only once, so the handler needs a fresh one each time."""
    for text in ("one", "two", "three"):
        reply = call(lambda_server, name="append_to_context",
                     arguments={"name": "identity", "content": text})
        assert reply["statusCode"] == 200 and "Appended" in reply["body"]
    assert lambda_server.s3_client.text("identity.md").endswith("one\n\ntwo\n\nthree")


def test_a_wrong_token_gets_401(lambda_server):
    reply = call(lambda_server, token="wrong", name="get_personal_context", arguments={})
    assert reply["statusCode"] == 401


def test_get_is_refused_at_once(lambda_server):
    """FastMCP would keep the request open until Lambda's timeout."""
    assert call(lambda_server, method="GET")["statusCode"] == 405


def test_the_server_does_not_start_on_a_boto3_without_conditional_saves(monkeypatch):
    client = MagicMock()
    client.meta.service_model.operation_model.return_value.input_shape.members = ["Bucket", "Key"]
    monkeypatch.setattr("boto3.client", lambda *args, **kwargs: client)
    with pytest.raises(RuntimeError, match="does not support IfMatch"):
        load_server()
