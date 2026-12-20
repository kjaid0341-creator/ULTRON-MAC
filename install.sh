#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${ULTRON_REPO_URL:-https://github.com/kjaid0341-creator/ULTRON-MAC.git}"
TARGET_DIR="${ULTRON_DIR:-$HOME/OpenUltron}"
INSTALL_AGENT=1

for arg in "$@"; do
  case "$arg" in
    --no-launch-agent)
      INSTALL_AGENT=0
      ;;
    -h|--help)
      cat <<'EOF'
Usage: install.sh [--no-launch-agent]

Installs ULTRON-MAC into ~/OpenUltron (override with ULTRON_DIR), builds
~/Applications/Ultron.app, and registers the login LaunchAgent unless
--no-launch-agent is passed.
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

if [ "$(uname -s)" != "Darwin" ]; then
  echo "Error: ULTRON-MAC installer is for macOS only." >&2
  exit 1
fi

export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

missing=0
require_cmd() {
  local cmd="$1"
  local hint="$2"
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Missing required tool: $cmd — $hint" >&2
    missing=1
  fi
}

require_cmd git "install with: xcode-select --install"
require_cmd uv "install with: curl -LsSf https://astral.sh/uv/install.sh | sh (or: brew install uv)"
require_cmd node "install Node.js 22.22+ from https://nodejs.org or: brew install node"
require_cmd npm "installed together with Node.js"

if [ "$missing" -ne 0 ]; then
  echo "Please install the missing tools above and re-run this script." >&2
  exit 1
fi

node_major="$(node -p 'Number(process.versions.node.split(".")[0])')"
if [ "$node_major" -lt 22 ]; then
  echo "Warning: Node.js $(node -v) detected. Node.js 22.22+ is recommended." >&2
fi

echo "==> Installing ULTRON-MAC into: $TARGET_DIR"
if [ -d "$TARGET_DIR/.git" ]; then
  echo "==> Existing git repository found."
  if [ -z "$(git -C "$TARGET_DIR" status --porcelain)" ]; then
    git -C "$TARGET_DIR" pull --ff-only || echo "Warning: could not fast-forward; continuing with current checkout."
  else
    echo "    Local changes detected; keeping your existing checkout untouched."
  fi
elif [ -e "$TARGET_DIR" ]; then
  echo "Error: $TARGET_DIR exists and is not a git repository. Move it or set ULTRON_DIR." >&2
  exit 1
else
  git clone "$REPO_URL" "$TARGET_DIR"
fi

echo "==> Installing Python 3.11 dependencies..."
(cd "$TARGET_DIR" && uv sync --python 3.11 --extra desktop --extra voice --extra ultron-desktop --extra browser)

echo "==> Installing frontend dependencies..."
(cd "$TARGET_DIR/frontend" && npm install)

echo "==> Building ~/Applications/Ultron.app..."
if [ "$INSTALL_AGENT" -eq 1 ]; then
  "$TARGET_DIR/.venv/bin/python" "$TARGET_DIR/scripts/install_mac_app.py" --install-launch-agent
else
  "$TARGET_DIR/.venv/bin/python" "$TARGET_DIR/scripts/install_mac_app.py"
  open -g "$HOME/Applications/Ultron.app" || true
fi

echo ""
echo "==> ULTRON-MAC is installed!"
echo "    App bundle: $HOME/Applications/Ultron.app"
echo "    Logs:       $HOME/.openjarvis/"
echo ""
if ! command -v omniroute >/dev/null 2>&1; then
  echo "Optional (for free AI answers):"
  echo "  1. npm install -g omniroute"
  echo "  2. Open http://127.0.0.1:20128 after Ultron starts it"
  echo "  3. Add your own NVIDIA / OpenRouter API key and create a combo named 'ultron-free'"
  echo "  4. Keep client API-key auth OFF"
  echo ""
fi
if ! command -v gh >/dev/null 2>&1; then
  echo "Optional (for voice GitHub repo creation):"
  echo "  brew install gh && gh auth login"
  echo ""
fi
echo "Next steps:"
echo "  - Allow macOS's one-time Microphone prompt for Ultron."
echo "  - Say 'charge the Ultron' to wake it up (or click the red dot in the menu bar)."
echo "  - For exact tab-only YouTube control in Brave: View -> Developer -> Allow JavaScript from Apple Events."
