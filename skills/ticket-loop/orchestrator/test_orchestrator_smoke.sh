#!/bin/bash
# Offline end-to-end smoke test for orchestrator.sh: one full turn against a
# stub runner — no network, no docker, no claude. Uses fixed cadence so the
# pre-check (which would need Linear/Telegram) is skipped.
#
# Run: bash skills/ticket-loop/orchestrator/test_orchestrator_smoke.sh
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

mkdir -p "$TMP/root/proj" "$TMP/orch"
touch "$TMP/root/proj/.dw-agent-clone"
: > "$TMP/agent.env"

cat > "$TMP/root/roster.yml" <<EOF
root: $TMP/root
cadence: fixed
interval: 30m
projects:
  - name: proj
    work_tree: $TMP/root/proj
    env_file: $TMP/agent.env
    state_dir: $TMP/state
    skill: ticket-loop-parent
    manager: true
EOF

# Orchestrator env file (auto-discovered next to the roster): the project's env
# file is empty, so the pass must receive the shared default bot in no-ack mode
# AND the common Claude token.
cat > "$TMP/root/orch.env" <<'EOF'
DEFAULT_TELEGRAM_BOT_TOKEN=fake-default-token
DEFAULT_CLAUDE_CODE_OAUTH_TOKEN=fake-claude-token
EOF

# Stub runner: pretends one pass opened a PR, via the outcome.json contract.
# Also asserts the default-bot + common-token injection (a missing env there →
# exit 1 → the outcome assertion below fails loudly instead of passing vacuously).
cat > "$TMP/stub-pass.sh" <<'EOF'
#!/bin/bash
[ "${TELEGRAM_BOT_TOKEN:-}" = "fake-default-token" ] || { echo "FAIL: default bot not injected" >&2; exit 1; }
[ "${TELEGRAM_SHARED_BOT:-}" = "1" ] || { echo "FAIL: shared-bot flag not set" >&2; exit 1; }
[ "${CLAUDE_CODE_OAUTH_TOKEN:-}" = "fake-claude-token" ] || { echo "FAIL: common Claude token not injected" >&2; exit 1; }
[ "${DW_SKILL:-}" = "ticket-loop-parent" ] || { echo "FAIL: roster skill not passed as DW_SKILL" >&2; exit 1; }
[ "${DW_MANAGER:-}" = "1" ] || { echo "FAIL: roster manager mode not passed as DW_MANAGER" >&2; exit 1; }
# No ingress marker for this tenant (its env has no chat id) → the pass must be
# told explicitly to poll Telegram directly, never left to guess.
[ "${TICKET_LOOP_INGRESS:-}" = "0" ] || { echo "FAIL: TICKET_LOOP_INGRESS not set to 0 for an unserved tenant" >&2; exit 1; }
mkdir -p "$TICKET_LOOP_STATE_DIR"
printf '{"picked":1,"pr_opened":1,"asked":0,"blocked":0,"progressed":true,"error":null}\n' \
  > "$TICKET_LOOP_STATE_DIR/outcome.json"
EOF
chmod +x "$TMP/stub-pass.sh"

ORCH_ROSTER="$TMP/root/roster.yml" ORCH_STATE_DIR="$TMP/orch" \
ORCH_RUN_PASS="$TMP/stub-pass.sh" ORCH_MAX_TURNS=1 \
  bash "$HERE/orchestrator.sh"

python3 - "$TMP/orch/orch-state.json" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
ps = st["projects"]["proj"]
assert ps["last_outcome"] == "productive", ps
assert ps["next_eligible"], ps
assert "pass_started" not in st, st        # write-ahead consumed by record
print("smoke OK — outcome:", ps["last_outcome"], "next:", ps["next_eligible"])
PY

# ── scenario 2: a non-empty queue that has not changed does not buy a pass ────
# Adaptive cadence with stubbed pre-check tools (no network): the queue always
# holds 1 ticket, no message is pending, and the work fingerprint is whatever
# $S2/fp says. A do-nothing pass must be followed by a SKIP while the
# fingerprint stays the same, and by a real pass as soon as it moves or cannot
# be computed.
S2="$TMP/s2"
mkdir -p "$S2/root/proj" "$S2/orch"
touch "$S2/root/proj/.dw-agent-clone" "$S2/root/proj/dev-workflow.yml"
: > "$S2/agent.env"
cat > "$S2/root/roster.yml" <<EOF
root: $S2/root
projects:
  - name: proj
    work_tree: $S2/root/proj
    env_file: $S2/agent.env
    state_dir: $S2/state
EOF
echo 'print(1)' > "$S2/queue.py"                      # queue depth: always 1
echo 'print(0)' > "$S2/peek.py"                       # no pending messages
cat > "$S2/fp.py" <<EOF
import sys
sys.stdout.write(open("$S2/fp").read())               # empty file = "cannot tell"
EOF
cat > "$S2/stub-pass.sh" <<EOF
#!/bin/bash
mkdir -p "\$TICKET_LOOP_STATE_DIR"
echo ran >> "$S2/passes"
printf '{"picked":0,"pr_opened":0,"asked":0,"blocked":0,"progressed":false,"error":null}\n' \
  > "\$TICKET_LOOP_STATE_DIR/outcome.json"
EOF
chmod +x "$S2/stub-pass.sh"
: > "$S2/passes"

turn() {  # one scheduler turn, with the project made due first
  if [ -f "$S2/orch/orch-state.json" ]; then
    python3 - "$S2/orch/orch-state.json" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
st["projects"]["proj"]["next_eligible"] = "2000-01-01T00:00:00Z"
json.dump(st, open(sys.argv[1], "w"))
PY
  fi
  ORCH_ROSTER="$S2/root/roster.yml" ORCH_STATE_DIR="$S2/orch" ORCH_TELEGRAM_INGRESS=0 \
  ORCH_RUN_PASS="$S2/stub-pass.sh" ORCH_QUEUE_COUNT="$S2/queue.py" \
  ORCH_TELEGRAM_PY="$S2/peek.py" ORCH_WORK_FP="$S2/fp.py" ORCH_MAX_TURNS=1 \
    bash "$HERE/orchestrator.sh" > "$S2/turn.log" 2>&1
}
passes() { wc -l < "$S2/passes" | tr -d ' '; }
expect() {  # $1 expected pass count, $2 what this step proves
  [ "$(passes)" = "$1" ] || { echo "FAIL: $2 — expected $1 pass(es), saw $(passes)"; cat "$S2/turn.log"; exit 1; }
}

echo aaaa > "$S2/fp"
turn; expect 1 "the first turn is a forced full pass"
[ "$(cat "$S2/state/noop-fingerprint")" = aaaa ] || { echo "FAIL: no-op pass did not store the fingerprint"; exit 1; }
turn; expect 1 "unchanged work after a no-op pass is skipped"
grep -q "unchanged since the last no-op pass" "$S2/turn.log" || { echo "FAIL: skip not logged"; cat "$S2/turn.log"; exit 1; }
turn; expect 1 "it stays skipped while nothing moves"
echo bbbb > "$S2/fp"
turn; expect 2 "changed work runs a pass"
[ "$(cat "$S2/state/noop-fingerprint")" = bbbb ] || { echo "FAIL: fingerprint not refreshed after the pass"; exit 1; }
turn; expect 2 "and the new state is skipped in turn"
: > "$S2/fp"
turn; expect 3 "a fingerprint that cannot be computed fails open to a pass"
[ ! -e "$S2/state/noop-fingerprint" ] || { echo "FAIL: stale fingerprint kept when none could be computed"; exit 1; }
echo cccc > "$S2/fp"
turn; expect 4 "with no stored fingerprint the pass runs"
ORCH_UNCHANGED_SKIP=0 turn; expect 5 "ORCH_UNCHANGED_SKIP=0 turns the skip off"
echo "smoke OK — unchanged-work skip"

echo PASS
