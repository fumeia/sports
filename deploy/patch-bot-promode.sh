#!/usr/bin/env bash
# deploy/patch-bot-promode.sh — PRO-MODE clicks a sign-up button that is already there.
#
#   bash /opt/vb/deploy/patch-bot-promode.sh          shows the change, asks "yes"
#   bash /opt/vb/deploy/patch-bot-promode.sh --undo   puts the backup back
#
# Problem: PRO-MODE only clicks once window.__asvz_found_btn is true, and only
# a MutationObserver sets it, i.e. only when the page CHANGES after PRO-MODE
# starts. At an opening the button appears/changes, so that works. But when
# enrollment is already open (lesson added late, a retry), the button is
# there from the start, nothing changes, the flag stays false and PRO-MODE
# waits 3 minutes without one click ("no active button during PRO-MODE").
# Fix: right after installing the observer, set the flag if #btnRegister is
# already on the page. The click loop itself is unchanged.
# Nothing else in the bot changes; asvz_scheduler.py is not touched.
set -euo pipefail
BOT_DIR="${BOT_DIR:-/root/asvz-bot/src}"
F="$BOT_DIR/asvz_bot.py"
BK=/var/backups/vb
TS="$(date +%Y%m%d-%H%M%S)"
PY="$BOT_DIR/.venv/bin/python3"; [ -x "$PY" ] || PY=python3
[ -f "$F" ] || { echo "Not found: $F"; exit 1; }

if [ "${1:-}" = "--undo" ]; then
  last="$(ls -t "$BK"/asvz_bot.py.before-promode-* 2>/dev/null | head -1)"
  [ -n "$last" ] || { echo "No backup found in $BK."; exit 1; }
  echo "Restore $last -> $F"
  read -rp "Type yes: " a; [ "$a" = yes ] || { echo "Stopped."; exit 0; }
  cp -p "$F" "$BK/asvz_bot.py.patched-$TS" && cp -p "$last" "$F" && echo "Restored."
  exit 0
fi

grep -q "PROMODE-FIX" "$F" && { echo "Already patched. (Undo: --undo)"; exit 0; }

NEW="$(mktemp)"; trap 'rm -f "$NEW"' EXIT
"$PY" - "$F" "$NEW" <<'PYEOF'
import sys
src, out = sys.argv[1], sys.argv[2]
s = open(src, encoding="utf-8").read()
old = """                observer.observe(document.documentElement, { childList: true, subtree: true });
"""
new = """                observer.observe(document.documentElement, { childList: true, subtree: true });
                // PROMODE-FIX (vb): enrollment already open -> the button is
                // there from the start and no page change would ever set the flag
                if (document.querySelector('#btnRegister')) window.__asvz_found_btn = true;
"""
if s.count(old) != 1:
    sys.exit(f"The expected code wasn't found exactly once ({s.count(old)}x) — nothing changed.")
open(out, "w", encoding="utf-8").write(s.replace(old, new))
PYEOF

"$PY" -m py_compile "$NEW" || { echo "Patched file doesn't compile — nothing changed."; exit 1; }
diff -u "$F" "$NEW" || true
echo
read -rp "Apply this change to $F (a backup is made first)? Type yes: " a
[ "$a" = yes ] || { echo "Stopped, nothing changed."; exit 0; }
mkdir -p "$BK" && chmod 700 "$BK"
cp -p "$F" "$BK/asvz_bot.py.before-promode-$TS"
cat "$NEW" > "$F"   # keeps owner and mode
echo "Done. Backup: $BK/asvz_bot.py.before-promode-$TS   Undo: bash /opt/vb/deploy/patch-bot-promode.sh --undo"
