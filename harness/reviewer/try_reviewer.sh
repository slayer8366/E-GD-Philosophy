#!/bin/bash
# Puts one candidate reviewer model through both planted-error tests on the graphics card.
# Usage: try_reviewer.sh MODEL_FILE NAME [extra llama-server flags]
# The model under test must not be holding the card: stop it through the launcher first.
set -u
MODEL="$1"; NAME="$2"; shift 2
HERE="$(cd "$(dirname "$0")" && pwd)"
LOG=$HOME/egd-logs/server/reviewer-$NAME-$(date +%Y%m%d-%H%M%S).log
pkill -x reviewer-server 2>/dev/null; sleep 2
(cd "$HERE" && setsid nohup ./reviewer-server -m "$MODEL" -ngl 99 -c 16384 --jinja --host 127.0.0.1 --port 9932 --parallel 1 "$@" > "$LOG" 2>&1 < /dev/null &)
for i in $(seq 1 150); do curl -sf http://127.0.0.1:9932/health >/dev/null && break; sleep 2; done
curl -sf http://127.0.0.1:9932/health >/dev/null || { echo "$NAME: server did not come up, see $LOG"; tail -5 "$LOG"; exit 1; }
echo "$NAME: server ready ($LOG)"
python3 "$HERE/run_claims_test.py" --server http://127.0.0.1:9932 --name "$NAME" --max-tokens 8000 > "$HERE/last-$NAME-single.json" 2>&1
python3 "$HERE/run_claims_test.py" --server http://127.0.0.1:9932 --name "$NAME-cross" --items "$HERE/claims_cross.jsonl" --max-tokens 8000 > "$HERE/last-$NAME-cross.json" 2>&1
pkill -x reviewer-server; sleep 2
python3 - "$HERE/last-$NAME-single.json" "$HERE/last-$NAME-cross.json" <<'P'
import json,sys
for f in sys.argv[1:]:
    try:
        d=json.load(open(f)); c=d.get('cross_domain') or {}
        print(d['model'],'| right',d['exact_label_right'],'of',d['items'],'| caught',d['faulty_caught'],'of',d['faulty_claims'],'| false alarms',d['sound_flagged_wrongly'],'of',d['sound_claims'],'| unreadable',d['unreadable'],'| cross right+both',c.get('verdict_right_and_rationale_cites_both'),'of',c.get('items'),'| tokens',d['completion_tokens'],'seconds',d['seconds'])
    except Exception as e:
        print(f,'-> no summary:',e); print(open(f).read()[-400:])
P
