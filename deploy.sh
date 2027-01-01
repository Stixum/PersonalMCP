#!/usr/bin/env bash
# Usage: ./deploy.sh                build and deploy main, exactly as it is on GitHub
#        ./deploy.sh --build-only   only build function.zip from this folder; no AWS
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

BUILD_ONLY=0
case "${1:-}" in
  "") ;;
  --build-only) BUILD_ONLY=1 ;;
  *)
    echo "✗ Unknown option: $1. The only one is --build-only. Nothing was deployed." >&2
    exit 1 ;;
esac

FUNCTION_NAME="personal-mcp-server"
ALIAS_NAME="live"
PYTHON_BIN="python3.13"
export PATH="/opt/homebrew/bin:/opt/homebrew/Cellar/python@3.13/3.13.13_1/bin:/usr/local/bin:$PATH"

build_package() {
  echo "→ Cleaning previous build..."
  rm -rf package/ function.zip

  echo "→ Installing dependencies (Python 3.13 to match Lambda runtime, arm64/Graviton)..."
  ${PYTHON_BIN} -m pip install -r requirements.txt -t package/ --quiet \
    --platform manylinux2014_aarch64 --only-binary=:all:

  echo "→ Packaging..."
  cp server.py auth.py package/
  # Strip bytecode caches — they get regenerated on Lambda and only inflate the zip.
  find package -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
  cd package && zip -r ../function.zip . --quiet && cd ..
}

if [ "${BUILD_ONLY}" = "1" ]; then
  build_package
  echo "✓ Built function.zip. Nothing was deployed."
  exit 0
fi

# AWS_PROFILE must be set (no default — keeps the account-specific profile name
# out of the repo). Operator's actual profile is documented in their private notes.
: "${AWS_PROFILE:?must be set, e.g. AWS_PROFILE=AdminAccess-<acct-id> ./deploy.sh}"
AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"
export AWS_PROFILE AWS_DEFAULT_REGION

# Only deploy what is on GitHub. Code that was never committed has gone live before, and
# the next deploy from another folder wiped it (2026-04-28).
refuse() {
  echo "✗ $1" >&2
  echo "  Nothing was deployed." >&2
  exit 1
}

echo "→ Checking that this is main, as it is on GitHub..."
CHANGES=$(git status --porcelain) || refuse "git status failed, so the code can't be checked."
[ -z "${CHANGES}" ] || refuse "This folder has uncommitted changes:
${CHANGES}"
GIT_TERMINAL_PROMPT=0 git fetch --quiet origin refs/heads/main \
  || refuse "Could not fetch main from GitHub, so the code can't be checked."
COMMIT=$(git rev-parse HEAD)
MAIN=$(git rev-parse FETCH_HEAD)
[ "${COMMIT}" = "${MAIN}" ] \
  || refuse "This is ${COMMIT:0:7}, not the same commit as main on GitHub (${MAIN:0:7})."
echo "  ✓ ${COMMIT:0:7}"

# Build from the commit, not from this folder, so an edit made from here on can't ship.
BUILD_DIR=$(mktemp -d "${TMPDIR:-/tmp}/deploy.XXXXXX")
trap 'rm -rf "${BUILD_DIR}"' EXIT
git archive "${COMMIT}" | tar -x -C "${BUILD_DIR}" || refuse "Could not copy ${COMMIT:0:7}."
cd "${BUILD_DIR}"

# Invoke grant for the Function URL. Since late 2025 a URL with auth type NONE needs
# lambda:InvokeFunction for "*" as well as lambda:InvokeFunctionUrl. That grant must
# carry lambda:InvokedViaFunctionUrl = true: without it any AWS account can call the
# Invoke API directly with an event it wrote, bypassing the URL (finding A1,
# 2026-11-17). Checked on the function and on the alias the URL targets, before
# anything is built or changed.
invoke_grant_state() {
  # Prints "open" (an unconditioned public Invoke grant), "ok" or "missing".
  python3 -c '
import json, sys
try:
    stmts = json.loads(sys.argv[1]).get("Statement", [])
except ValueError:
    stmts = []
def public(s):
    p = s.get("Principal")
    return p == "*" or (isinstance(p, dict) and p.get("AWS") in ("*", ["*"]))
def invokes(s):
    a = s.get("Action")
    a = [a] if isinstance(a, str) else (a or [])
    return any(x in ("lambda:InvokeFunction", "lambda:*", "*") for x in a)
grants = [s for s in stmts if s.get("Effect") == "Allow" and public(s) and invokes(s)]
via_url = lambda s: str(s.get("Condition", {}).get("Bool", {}).get("lambda:InvokedViaFunctionUrl", "")).lower() == "true"
if any(not s.get("Condition") for s in grants):
    print("open")
elif any(via_url(s) for s in grants):
    print("ok")
else:
    print("missing")
' "$1"
}

ensure_invoke_grant() {
  # Args: optional --qualifier <alias>
  local where="${FUNCTION_NAME}${2:+:$2}"
  local policy state
  policy=$(aws lambda get-policy --function-name "${FUNCTION_NAME}" "$@" \
    --query Policy --output text 2>/dev/null || echo '{}')
  state=$(invoke_grant_state "${policy}")
  case "${state}" in
    open)
      echo "✗ ${where} grants lambda:InvokeFunction to \"*\" with no condition." >&2
      echo "  Any AWS account can invoke it directly, bypassing the Function URL. Remove that" >&2
      echo "  statement (aws lambda get-policy shows its Sid, e.g. AllowPublicInvoke):" >&2
      echo "  aws lambda remove-permission --function-name ${FUNCTION_NAME} $* --statement-id <Sid>" >&2
      echo "  Nothing was deployed." >&2
      exit 1 ;;
    missing)
      aws lambda add-permission --function-name "${FUNCTION_NAME}" "$@" \
        --statement-id FunctionURLAllowInvokeAction \
        --action lambda:InvokeFunction --principal '*' \
        --invoked-via-function-url --output text --query Statement >/dev/null
      echo "  added conditioned Invoke grant on ${where}" ;;
    *)
      echo "  ✓ ${where}: Invoke only via the Function URL" ;;
  esac
}

echo "→ Checking Function URL invoke grants..."
ensure_invoke_grant
ensure_invoke_grant --qualifier "${ALIAS_NAME}"

build_package

echo "→ Updating \$LATEST code..."
aws lambda update-function-code \
  --function-name "${FUNCTION_NAME}" \
  --zip-file fileb://function.zip \
  --output text \
  --query 'FunctionArn'

echo "→ Waiting for function to be Active..."
aws lambda wait function-updated --function-name "${FUNCTION_NAME}"

# SnapStart requires the Function URL to target a published version (via alias).
# Each deploy must publish a new version and re-point the 'live' alias at it,
# otherwise the URL keeps serving the old snapshot.
echo "→ Publishing new version (triggers SnapStart snapshot)..."
VERSION=$(aws lambda publish-version \
  --function-name "${FUNCTION_NAME}" \
  --description "deploy $(date -u +%Y-%m-%dT%H:%M:%SZ) ${COMMIT:0:7}" \
  --query 'Version' --output text)
echo "  published version: ${VERSION}"

# Wait on State, not SnapStart.OptimizationStatus: that reads "On" while the version
# is still Pending, and even after it has Failed. Pointing the alias at a version
# that isn't Active takes the URL down (504) for every client.
echo "→ Waiting for version ${VERSION} to be Active (SnapStart snapshot)..."
STATE=""
for i in $(seq 1 60); do
  STATE=$(aws lambda get-function-configuration \
    --function-name "${FUNCTION_NAME}" --qualifier "${VERSION}" \
    --query 'State' --output text)
  if [ "${STATE}" = "Active" ] || [ "${STATE}" = "Failed" ]; then
    break
  fi
  echo "  attempt ${i}: ${STATE}"
  sleep 5
done

if [ "${STATE}" != "Active" ]; then
  REASON=$(aws lambda get-function-configuration \
    --function-name "${FUNCTION_NAME}" --qualifier "${VERSION}" \
    --query 'StateReason' --output text)
  echo "✗ Version ${VERSION} is ${STATE}, not Active: ${REASON}" >&2
  echo "  Alias '${ALIAS_NAME}' was not moved, so the live version is unchanged." >&2
  exit 1
fi
echo "  version ${VERSION} is Active"

# Remember where the alias pointed before the swap — that is the rollback target
# the prune step below keeps.
not_moved() {
  echo "✗ $1 Alias '${ALIAS_NAME}' was not moved, so the live version is unchanged." >&2
  exit 1
}
PREV_VERSION=$(aws lambda get-alias \
  --function-name "${FUNCTION_NAME}" --name "${ALIAS_NAME}" \
  --query 'FunctionVersion' --output text) || not_moved "Could not read the live version."
URL=$(aws lambda get-function-url-config \
  --function-name "${FUNCTION_NAME}" --qualifier "${ALIAS_NAME}" \
  --query 'FunctionUrl' --output text) || not_moved "Could not read the Function URL."

url_status() {
  curl -s -o /dev/null -w '%{http_code}' -X POST "${URL}mcp" \
    -H 'Content-Type: application/json' -d '{}' --max-time 10 || true
}

# If the live version doesn't answer, it may be broken by an earlier deploy whose URL check
# failed. The last good version may then be an older one, so nothing is pruned.
echo "→ Checking the version that is live now (v${PREV_VERSION})..."
PREV_OK=0
for i in 1 2 3; do
  PREV_CODE=$(url_status)
  if [ "${PREV_CODE}" = "401" ]; then
    echo "  ✓ answers"
    PREV_OK=1
    break
  fi
  echo "  attempt ${i}: HTTP ${PREV_CODE}"
  sleep 5
done

echo "→ Pointing alias '${ALIAS_NAME}' at version ${VERSION}..."
aws lambda update-alias \
  --function-name "${FUNCTION_NAME}" \
  --name "${ALIAS_NAME}" \
  --function-version "${VERSION}" \
  --output text --query 'AliasArn'

# Function URL routing to the new alias version takes ~10-15s to propagate.
# Poll the URL with an unauthenticated POST and wait for a 401 (auth middleware
# is up = the new version is serving). 504 = still routing to a dead/initialising
# container.
echo "→ Verifying URL routing to v${VERSION} (${URL}mcp)..."
LIVE_OK=0
for i in $(seq 1 12); do
  CODE=$(url_status)
  if [ "${CODE}" = "401" ]; then
    echo "  ✓ live (HTTP 401 from auth middleware)"
    LIVE_OK=1
    break
  fi
  echo "  attempt ${i}: HTTP ${CODE} — waiting 5s..."
  sleep 5
done

# Prune old versions. SnapStart bills a cached snapshot for every published
# version (~$1/mo each at 256 MB), and this script publishes one per deploy, so
# without this they accumulate. Keep the new version, the previous alias target
# (rollback), and anything any alias points at. If publish-version returned the
# existing version (no code change), keep the highest version below it instead.
# Skipped when the URL check above did not pass — the old version is the rollback.
if [ "${LIVE_OK}" = "1" ] && [ "${PREV_OK}" = "0" ]; then
  echo "→ Keeping all old versions: v${PREV_VERSION} did not answer before this deploy, so the"
  echo "  last good one may be older. The next deploy prunes them if v${VERSION} still answers."
elif [ "${LIVE_OK}" = "1" ]; then
  KEEP="${VERSION} ${PREV_VERSION} $(aws lambda list-aliases \
    --function-name "${FUNCTION_NAME}" \
    --query 'Aliases[].FunctionVersion' --output text | tr '\t' ' ')"
  ALL=$(aws lambda list-versions-by-function \
    --function-name "${FUNCTION_NAME}" \
    --query 'Versions[?Version!=`$LATEST`].Version' --output text | tr '\t' '\n' | sort -n)
  if [ "${PREV_VERSION}" = "${VERSION}" ]; then
    KEEP="${KEEP} $(echo "${ALL}" | awk -v v="${VERSION}" '$1 < v' | tail -1)"
  fi
  echo "→ Pruning old versions (keeping: $(echo ${KEEP} | tr ' ' '\n' | sort -nu | tr '\n' ' '))..."
  for v in ${ALL}; do
    case " ${KEEP} " in
      *" ${v} "*) continue ;;
    esac
    aws lambda delete-function --function-name "${FUNCTION_NAME}" --qualifier "${v}" >/dev/null
    echo "  deleted v${v}"
  done
else
  echo "✗ URL check failed: alias '${ALIAS_NAME}' is on v${VERSION}, but the URL never answered 401." >&2
  ROLLBACK="${PREV_VERSION}"
  if [ "${PREV_OK}" = "1" ]; then
    echo "  No versions were pruned. To roll back to v${PREV_VERSION}:" >&2
  else
    ROLLBACK="<version>"
    OLDER=$(aws lambda list-versions-by-function --function-name "${FUNCTION_NAME}" \
      --query 'Versions[?Version!=`$LATEST`].Version' --output text | tr '\t' '\n' \
      | sort -n | awk -v v="${PREV_VERSION}" '$1 < v' | tr '\n' ' ') || OLDER="unknown"
    OLDER="${OLDER% }"
    echo "  v${PREV_VERSION} did not answer before this deploy either (last try: HTTP ${PREV_CODE})." >&2
    echo "  No versions were pruned." >&2
    if [ "${PREV_VERSION}" != "${VERSION}" ]; then
      echo "  If that was this machine's network, roll back to v${PREV_VERSION}. If not:" >&2
    fi
    echo "  Roll back to an older one that worked: ${OLDER:-none}" >&2
  fi
  echo "  aws lambda update-alias --function-name ${FUNCTION_NAME} --name ${ALIAS_NAME} --function-version ${ROLLBACK}" >&2
  exit 1
fi

echo "✓ Deployed: ${FUNCTION_NAME} (alias ${ALIAS_NAME} → v${VERSION})"
# The 401 above only shows that the sign-in check runs. The old version answers 401 too,
# and so would a new one that can't reach S3.
echo "  Last step, by hand: make one signed-in read from a Claude app."
