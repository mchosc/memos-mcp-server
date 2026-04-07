#!/usr/bin/env bash
# install.sh — set up the venv and install dependencies for memos-mcp-server.
# Idempotent: safe to re-run after pulling updates.

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
VENV="$HERE/.venv"

# Verify Python 3.10+ is available
if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 not found in PATH." >&2
  exit 1
fi

PY_VERSION="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
PY_MAJOR="${PY_VERSION%%.*}"
PY_MINOR="${PY_VERSION##*.}"
if [ "$PY_MAJOR" -lt 3 ] || { [ "$PY_MAJOR" -eq 3 ] && [ "$PY_MINOR" -lt 10 ]; }; then
  echo "ERROR: python3 >=3.10 required, found $PY_VERSION." >&2
  exit 1
fi

# Create venv if missing
if [ ! -d "$VENV" ]; then
  echo "Creating venv at $VENV..."
  python3 -m venv "$VENV"
fi

# Install/update dependencies
echo "Installing dependencies..."
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet "mcp>=1.0" "httpx>=0.27"

echo
echo "✓ memos-mcp-server installed."
echo
echo "Next steps:"
echo "  1. Make sure MemOS is reachable (Docker stack up): curl http://localhost:8000/health"
echo "  2. Add the snippet from vscode-mcp.snippet.json to:"
echo "     ~/Library/Application Support/Code/User/mcp.json"
echo "     (under the existing \"servers\" object)."
echo "  3. Reload VS Code (Cmd+Shift+P → 'Developer: Reload Window')."
echo "  4. Open the Chat panel and verify 'memos' appears in the MCP tools list."
echo
echo "VS Code config snippet:"
echo
cat "$HERE/vscode-mcp.snippet.json"
echo
