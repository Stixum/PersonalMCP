"""
Start an unpacked function.zip and call its handler once without a token and once with one.

    python -I tests/start_package.py <folder>

Run it with a Python that has only boto3 installed, as on Lambda. It catches what the other
tests can't: a file or package missing from the zip, or built for another system. It makes
no AWS call.
"""
import json
import os
import sys
from pathlib import Path

folder = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(folder))
os.environ.update(
    AWS_LAMBDA_FUNCTION_NAME="test", AWS_DEFAULT_REGION="us-east-1",
    S3_BUCKET="test-bucket", MCP_BEARER_TOKEN="test-token",
)

import auth  # noqa: E402
import mcp  # noqa: E402
import server  # noqa: E402

for module in (auth, mcp, server):
    assert Path(module.__file__).is_relative_to(folder), f"{module.__name__} is not from the zip"


def list_tools(token):
    return server.handler({
        "version": "2.0", "routeKey": "$default", "rawPath": "/mcp", "rawQueryString": "",
        "headers": {
            "authorization": f"Bearer {token}", "host": "example.invalid",
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
        },
        "requestContext": {"stage": "$default", "http": {
            "method": "POST", "path": "/mcp", "protocol": "HTTP/1.1",
            "sourceIp": "192.0.2.1", "userAgent": "test",
        }},
        "body": json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
        "isBase64Encoded": False,
    }, None)


refused, answered = list_tools("wrong"), list_tools("test-token")
assert refused["statusCode"] == 401, refused
assert answered["statusCode"] == 200 and "update_subsection" in answered["body"], answered
print("The package starts, refuses a wrong token, and lists its tools.")
