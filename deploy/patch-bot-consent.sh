#!/usr/bin/env bash
# deploy/patch-bot-consent.sh — let the bot answer edu-ID's permissions page.
#
#   bash /opt/vb/deploy/patch-bot-consent.sh          shows the change, asks "yes"
#   bash /opt/vb/deploy/patch-bot-consent.sh --undo   puts the backup back
#
# Problem: after the password, SWITCH edu-ID sometimes shows
#   "The service ASVZ Login is requesting the following permissions ...
#    Reject / Accept"
# The bot doesn't know that page, waits 2 s, sees it is still on edu-ID and
# aborts ("Login failed — stuck on SWITCH edu-ID page").
# Fix, only in asvz_bot.py's login step: if, after the password, the browser
# is still on login.eduid.ch AND the page shows both an Accept and a Reject
# button AND talks about permissions, choose "remember" if offered, click
# Accept, and wait up to 15 s for the way back to ASVZ. On any other page
# nothing is clicked and the bot behaves exactly as before.
# Nothing else in the bot changes; asvz_scheduler.py is not touched.
set -euo pipefail
BOT_DIR="${BOT_DIR:-/root/asvz-bot/src}"
F="$BOT_DIR/asvz_bot.py"
BK=/var/backups/vb
TS="$(date +%Y%m%d-%H%M%S)"
PY="$BOT_DIR/.venv/bin/python3"; [ -x "$PY" ] || PY=python3
[ -f "$F" ] || { echo "Not found: $F"; exit 1; }

if [ "${1:-}" = "--undo" ]; then
  last="$(ls -t "$BK"/asvz_bot.py.before-consent-* 2>/dev/null | head -1)"
  [ -n "$last" ] || { echo "No backup found in $BK."; exit 1; }
  echo "Restore $last -> $F"
  read -rp "Type yes: " a; [ "$a" = yes ] || { echo "Stopped."; exit 0; }
  cp -p "$F" "$BK/asvz_bot.py.patched-$TS" && cp -p "$last" "$F" && echo "Restored."
  exit 0
fi

grep -q "CONSENT-FIX" "$F" && { echo "Already patched. (Undo: --undo)"; exit 0; }

NEW="$(mktemp)"; trap 'rm -f "$NEW"' EXIT
"$PY" - "$F" "$NEW" <<'PYEOF'
import sys
src, out = sys.argv[1], sys.argv[2]
s = open(src, encoding="utf-8").read()
old = '''        logging.info("Waiting for post-login redirects (2s)...")
        time.sleep(2)
'''
new = '''        logging.info("Waiting for post-login redirects (2s)...")
        time.sleep(2)

        # CONSENT-FIX (vb): edu-ID sometimes asks whether "ASVZ Login" may
        # receive your data (Reject / Accept). Click Accept on that page only.
        try:
            if "login.eduid.ch" in driver.current_url:
                def _buttons(words):
                    found = []
                    for b in driver.find_elements(
                            By.XPATH, "//button | //input[@type='submit' or @type='button']"):
                        label = " ".join(((b.text or "") + " " + (b.get_attribute("value") or "")).split()).lower()
                        if b.is_displayed() and any(label == w or label.startswith(w + " ") for w in words):
                            found.append(b)
                    return found
                page = driver.page_source.lower()
                accept = _buttons(("accept", "akzeptieren", "accepter", "accetta", "accettare"))
                reject = _buttons(("reject", "ablehnen", "refuser", "rifiuta", "rifiutare"))
                asks = any(w in page for w in ("permission", "berechtigung", "autorisation", "autorizzazion"))
                if accept and reject and asks:
                    logging.info("edu-ID asks for permission to share your data with ASVZ Login — accepting.")
                    for r in driver.find_elements(By.XPATH, "//input[@type='radio' and @value='_shib_idp_rememberConsent']"):
                        if r.is_displayed() and not r.is_selected():
                            r.click()
                            logging.info("Chose 'remember this decision'.")
                    driver.save_screenshot("eduid_consent_page.png")
                    accept[0].click()
                    try:
                        WebDriverWait(driver, 15).until(lambda d: "login.eduid.ch" not in d.current_url)
                    except Exception:
                        pass
                    logging.info(f"After Accept: {driver.current_url.split('?')[0]}")
        except Exception as e:
            logging.warning(f"edu-ID permissions page check failed: {e}")
'''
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
cp -p "$F" "$BK/asvz_bot.py.before-consent-$TS"
cat "$NEW" > "$F"   # keeps owner and mode
echo "Done. Backup: $BK/asvz_bot.py.before-consent-$TS   Undo: bash /opt/vb/deploy/patch-bot-consent.sh --undo"
