#!/usr/bin/env bash
# Spike 07: CPU inference benchmark for the wizard's model table (run ON the N150).
#
# Measures, per model: load time, prompt-eval tok/s, generation tok/s,
# time-to-first-token (approx = load + prompt eval) and peak RSS of the
# Ollama runner. Uses Ollama's /api/generate timing fields (nanoseconds),
# so numbers come from the runtime itself, not from wall-clock guesses.
#
# Does NOT install anything. If Ollama is missing it stops and says so.
# Pulling models downloads several GB; set MODELS to limit the run.
#
# Usage: MODELS="llama3.2:3b qwen2.5:7b" RUNS=3 bash bench_llm.sh > n150.jsonl
set -euo pipefail

OLLAMA_URL="${OLLAMA_URL:-http://127.0.0.1:11434}"
RUNS="${RUNS:-3}"
NUM_PREDICT="${NUM_PREDICT:-128}"
MODELS="${MODELS:-llama3.2:3b qwen2.5:3b gemma3:4b qwen2.5:7b mistral:7b llama3.1:8b}"
PROMPT='Spiega in tre frasi cosa fa un assistente personale che gira su un mini PC di casa, e perché la privacy conta.'

need() { command -v "$1" >/dev/null || { echo "missing: $1" >&2; exit 2; }; }
need curl; need python3
command -v ollama >/dev/null || { echo '{"error":"ollama not installed; install it first (with consent) or set OLLAMA_URL"}'; exit 3; }

# ---- host facts -------------------------------------------------------------
python3 - <<'EOF'
import json, os, platform, re, subprocess, time
cpu = next((l.split(":",1)[1].strip() for l in open("/proc/cpuinfo") if l.startswith("model name")), platform.processor())
mem_kb = int(re.search(r"MemTotal:\s+(\d+)", open("/proc/meminfo").read()).group(1))
# crude single-thread memory bandwidth: copy a 512 MiB buffer a few times
buf = bytearray(512 * 1024 * 1024)
t = time.perf_counter()
for _ in range(4):
    b2 = bytes(buf)
dt = time.perf_counter() - t
del b2
dmi = {}
for k in ("sys_vendor", "product_name"):
    try: dmi[k] = open(f"/sys/class/dmi/id/{k}").read().strip()
    except OSError: pass
print(json.dumps({"kind": "host", "cpu": cpu, "cores": os.cpu_count(), "mem_gib": round(mem_kb/1048576, 1),
                  "memcpy_gbps_1thread": round(4*0.5/dt, 2), "kernel": platform.release(),
                  "ollama": subprocess.run(["ollama","--version"],capture_output=True,text=True).stdout.strip(), **dmi}))
EOF

# ---- per model ---------------------------------------------------------------
peak_rss_mb() {  # sample ollama runner RSS until the flag file disappears
  local flag=$1 peak=0 cur
  while [ -e "$flag" ]; do
    cur=$(ps -eo rss,comm,args | awk '/ollama/ && /runner/ {s+=$1} END {print s+0}')
    [ "$cur" -gt "$peak" ] && peak=$cur
    sleep 0.2
  done
  echo $((peak / 1024))
}

for m in $MODELS; do
  ollama pull "$m" >/dev/null 2>&1 || { echo "{\"kind\":\"model\",\"model\":\"$m\",\"error\":\"pull failed\"}"; continue; }
  curl -s "$OLLAMA_URL/api/generate" -d "{\"model\":\"$m\",\"keep_alive\":0}" >/dev/null || true  # unload
  for r in $(seq 1 "$RUNS"); do
    flag=$(mktemp); ( peak_rss_mb "$flag" > "$flag.rss" ) &
    resp=$(curl -s "$OLLAMA_URL/api/generate" -d "$(python3 -c 'import json,sys;print(json.dumps({"model":sys.argv[1],"prompt":sys.argv[2],"stream":False,"options":{"num_predict":int(sys.argv[3]),"temperature":0}}))' "$m" "$PROMPT" "$NUM_PREDICT")")
    rm -f "$flag"; wait; rss=$(cat "$flag.rss"); rm -f "$flag.rss"
    python3 - "$m" "$r" "$rss" "$resp" <<'EOF'
import json, sys
m, r, rss, resp = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), json.loads(sys.argv[4])
ns = 1e9
pe, pd = resp.get("prompt_eval_count", 0), resp.get("prompt_eval_duration", 0) / ns
ec, ed = resp.get("eval_count", 0), resp.get("eval_duration", 0) / ns
ld = resp.get("load_duration", 0) / ns
print(json.dumps({"kind": "model", "model": m, "run": r, "cold": r == 1,
  "load_s": round(ld, 2), "prompt_tokens": pe, "prompt_tps": round(pe/pd, 2) if pd else None,
  "gen_tokens": ec, "gen_tps": round(ec/ed, 2) if ed else None,
  "ttft_s": round(ld + pd, 2), "total_s": round(resp.get("total_duration", 0)/ns, 2),
  "peak_rss_mb": rss}))
EOF
  done
done
