#!/bin/bash
# Mimics the files that the installer of Claude Code 2.1.337 leaves.
set -eu
mkdir -p "$HOME/.claude/downloads" "$HOME/.local/bin" "$CLAUDE_CONFIG_DIR/backups"
echo '{"userID": "generated"}' >"$CLAUDE_CONFIG_DIR/.claude.json"
cp "$CLAUDE_CONFIG_DIR/.claude.json" "$CLAUDE_CONFIG_DIR/backups/"
printf '#!/bin/sh\necho "1.0.0 (Claude Code)"\n' >"$HOME/.local/bin/claude"
chmod 755 "$HOME/.local/bin/claude"
