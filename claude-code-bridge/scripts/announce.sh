#!/usr/bin/env bash
# announce.sh — speak <text> in Claude's reader voice.
#
# Keeps a self-healing tmux session `bridge-announcer` with an interactive
# `claude` inside a restart loop. To voice a message, we paste
#     Say this verbatim, nothing else:
#     <text>
# into that session. Claude's reply shows up in the Claude mobile app
# (because remote-control is on in the session settings); tap once in the
# app and the reader reads the message in Claude's voice.
#
# Usage: announce.sh "the message to say"
set -euo pipefail

TEXT="${1:?usage: announce.sh TEXT}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SESSION="bridge-announcer"
CLAUDE_BIN="${CLAUDE_BIN:-/path/to/data/claude-code/claude}"
SETTINGS="$ROOT/claude-session-settings.json"

if ! tmux has-session -t "$SESSION" 2>/dev/null; then
  # Restart loop: if claude crashes, it comes back in-place.
  # ANTHROPIC_API_KEY unset so we stay on the subscription.
  LOG_DIR="$ROOT/work/announcer"
  mkdir -p "$LOG_DIR"
  tmux new-session -d -s "$SESSION" -c "$HOME" \
    "bash -c 'unset ANTHROPIC_API_KEY; while true; do $CLAUDE_BIN --settings $SETTINGS --permission-mode auto; echo \"[announcer] claude exited \$? at \$(date -Is), restarting in 5s\"; sleep 5; done'"
  tmux pipe-pane -t "$SESSION" -o "cat >> $LOG_DIR/announcer.log"
  sleep 4   # let claude's TUI boot
fi

BUF="announce-$$"
printf '%s\n\n%s\n' 'Say this verbatim, nothing else:' "$TEXT" \
  | tmux load-buffer -b "$BUF" -
tmux paste-buffer -d -b "$BUF" -t "$SESSION"
sleep 0.4
tmux send-keys -t "$SESSION" Enter
