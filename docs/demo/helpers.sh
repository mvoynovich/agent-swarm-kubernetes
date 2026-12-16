# Helpers for the recorded demo (sourced, hidden, by demo.tape).
kubectl config use-context "${KUBE_CONTEXT:-k3d-swarm}" >/dev/null
GW=http://localhost:18001

scene() {  # big caption between scenes
  clear
  printf '\n\n\033[1;38;2;37;125;224m  ▌ %s\033[0m\n' "$1"
  [ -n "$2" ] && printf '\033[38;2;102;102;102m  ▌ %s\033[0m\n' "$2"
  printf '\n'
}

# watch NAME [STOP_AT_DONE]: redraw the swarm and its pods until it finishes
# (or until tasksDone >= STOP_AT_DONE).
watch_swarm() {
  local name=$1 stop=${2:-0} t0=$SECONDS out phase done
  while :; do
    out=$(kubectl -n team-a get agentswarm "$name" 2>/dev/null)
    phase=$(kubectl -n team-a get agentswarm "$name" -o jsonpath='{.status.phase}' 2>/dev/null)
    done=$(kubectl -n team-a get agentswarm "$name" -o jsonpath='{.status.tasksDone}' 2>/dev/null)
    printf '\033[H\033[J'
    printf '\033[38;2;102;102;102mwatching team-a/%s  (%ds)\033[0m\n\n' "$name" $((SECONDS - t0))
    echo "$out"
    echo
    kubectl -n team-a get pods -o wide 2>/dev/null | awk 'NR==1 || /worker/ {printf "%-38s %-10s %s\n", $1, $3, $7}' | head -12
    case $phase in Succeeded|BudgetExceeded) echo; echo "phase: $phase"; return ;; esac
    [ "$stop" -gt 0 ] && [ "${done:-0}" -ge "$stop" ] && { echo; echo "Done reached $done"; return; }
    sleep 2
  done
}

budget() { curl -s "$GW/admin/swarms/team-a/$1" | python3 -m json.tool; }
spend() { curl -s "$GW/admin/spend"; echo; }
rcli() { kubectl -n swarm-system exec deploy/redis -- redis-cli "$@"; }
result() {  # result SWARM TASK_ID: the model's answer and token counts
  rcli HGET "as:team-a:$1:results" "$2" | python3 -c '
import json, sys, textwrap
d = json.load(sys.stdin)
print(textwrap.fill(d["output"], 100))
print()
print("[%s] prompt %s tokens, completion %s tokens, worker %s" % (
    d["status"], d["prompt_tokens"], d["completion_tokens"], d["worker"]))'
}
