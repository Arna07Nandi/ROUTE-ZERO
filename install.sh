#!/bin/sh
set -eu

REPO_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
BIN_DIR="${ROUTEZERO_BIN_DIR:-$HOME/.local/bin}"

# 1. Verify python3 exists and meets >= 3.9
if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 is required (>= 3.9) but was not found on PATH." >&2
  exit 1
fi

python3 - << 'PY'
import sys
if sys.version_info < (3, 9):
    sys.stderr.write(
        f"error: RouteZero requires Python >= 3.9 (found {sys.version_info.major}.{sys.version_info.minor}).\n"
    )
    sys.exit(1)
PY

# 2. Verify flat package layout exists
if [ ! -f "$REPO_DIR/routezero/cli.py" ]; then
  echo "error: routezero/cli.py not found in $REPO_DIR" >&2
  exit 1
fi

# 3. Install 100% offline, PEP 668-safe executable shim (zero PyPI/setuptools fetch needed)
mkdir -p "$BIN_DIR"
SHIM="$BIN_DIR/routezero"
cat > "$SHIM" << EOF
#!/bin/sh
exec env PYTHONPATH="$REPO_DIR\${PYTHONPATH:+:\$PYTHONPATH}" python3 -m routezero "\$@"
EOF
chmod +x "$SHIM"

# 4. Smoke test installed binary
VERSION_OUT="$("$SHIM" --version)"
echo "installed: $VERSION_OUT -> $SHIM"

# 5. Check whether BIN_DIR is on PATH
case ":${PATH:-}:" in
  *":$BIN_DIR:"*)
    ;;
  *)
    echo ""
    echo "note: $BIN_DIR is not on your PATH. Add this to ~/.bashrc or ~/.zshrc:"
    echo "  export PATH=\"$BIN_DIR:\$PATH\""
    ;;
esac

echo ""
echo "Try:"
echo "  routezero --version"
echo "  routezero audit ."
echo "  routezero route \"Classify this ticket sentiment\""
echo "  routezero start --shadow --port 8088"
