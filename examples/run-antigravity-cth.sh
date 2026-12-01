#!/usr/bin/env bash
# Run the Antigravity CTH Gemini example workflow (examples/antigravity-cth.yaml).
#
# Usage:
#   ./examples/run-antigravity-cth.sh
#   ./examples/run-antigravity-cth.sh "How Conductor routes between agents"
#   ./examples/run-antigravity-cth.sh --web --input topic="Your topic"
#   ./examples/run-antigravity-cth.sh --validate
#
# Optional environment variables:
#   AGENT_PROVIDERS_ROOT   Path to your agent-providers checkout (only needed if
#                          the CTH service is not already running on this host)
#   CTH_SERVICE_PORT       Override CTH gateway port (default: discovered / 4100)
#   CTH_AGY_MODEL          Override default model (default: gemini-4-argon)
#   CTH_AGY_MODELS         Override comma-separated gateway model catalog

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd -P)"
WORKFLOW="${SCRIPT_DIR}/antigravity-cth.yaml"
DEFAULT_TOPIC="How Conductor checkpoints workflows"

export CONDUCTOR_ANTIGRAVITY_BACKEND="cth"

# Resolve the conductor executable (prefer local venv, then uv, then PATH).
if [[ -x "${REPO_ROOT}/.venv/bin/conductor" ]]; then
    CONDUCTOR_CMD=("${REPO_ROOT}/.venv/bin/conductor")
elif command -v uv >/dev/null 2>&1; then
    CONDUCTOR_CMD=(uv run --project "${REPO_ROOT}" conductor)
elif command -v conductor >/dev/null 2>&1; then
    CONDUCTOR_CMD=(conductor)
else
    echo "Error: could not find 'conductor' (.venv/bin/conductor, uv, or PATH)." >&2
    exit 1
fi

case "${1-}" in
    -h|--help)
        sed -n '2,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
        exit 0
        ;;
    --validate)
        shift
        exec "${CONDUCTOR_CMD[@]}" validate "${WORKFLOW}" "$@"
        ;;
    "")
        exec "${CONDUCTOR_CMD[@]}" run "${WORKFLOW}" --input "topic=${DEFAULT_TOPIC}"
        ;;
    -*)
        # Caller passed explicit conductor run flags (e.g. --web --input topic=...).
        has_input=0
        for arg in "$@"; do
            if [[ "${arg}" == "-i" || "${arg}" == "--input" || "${arg}" == --input=* ]]; then
                has_input=1
                break
            fi
        done
        if [[ "${has_input}" -eq 1 ]]; then
            exec "${CONDUCTOR_CMD[@]}" run "${WORKFLOW}" "$@"
        else
            exec "${CONDUCTOR_CMD[@]}" run "${WORKFLOW}" --input "topic=${DEFAULT_TOPIC}" "$@"
        fi
        ;;
    *)
        topic="$1"
        shift
        exec "${CONDUCTOR_CMD[@]}" run "${WORKFLOW}" --input "topic=${topic}" "$@"
        ;;
esac
