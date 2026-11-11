#!/usr/bin/env bash
# WinLinuxBridge - self check (Linux side). Read-only, no sudo.
#
# Usage: ~/WinLinuxBridge/tools/verify.sh
# Exit code 0 = all checks passed. ASCII comments only.

set -uo pipefail

ROOT="${WL_ROOT:-$HOME/WinLinuxBridge}"
ENV_FILE="$ROOT/config/bridge.env"
pass=0
fail=0

ok()   { pass=$((pass + 1)); printf '[PASS] %s: %s\n' "$1" "$2"; }
bad()  { fail=$((fail + 1)); printf '[FAIL] %s: %s\n' "$1" "$2"; }
info() { printf '[INFO] %s\n' "$1"; }

check() { # check NAME COMMAND...
    local name="$1"; shift
    local out
    if out=$("$@" 2>&1); then ok "$name" "${out:-ok}"; else bad "$name" "$out"; fi
}

echo "--- layout ---"
for d in win linux tools docs config shared/from_win shared/to_win shared/shared; do
    if [ -d "$ROOT/$d" ]; then ok "dir $d" "present"; else bad "dir $d" "missing"; fi
done

for f in linux/wl linux/install-linux.sh win/winbridge_agent.py; do
    if [ -f "$ROOT/$f" ]; then ok "file $f" "$(wc -c < "$ROOT/$f") bytes"; else bad "file $f" "missing"; fi
done

echo "--- tools ---"
command -v python3 >/dev/null 2>&1 && ok "python3" "$(python3 --version 2>&1)" || bad "python3" "missing"
command -v curl >/dev/null 2>&1 && ok "curl" "$(curl --version 2>/dev/null | head -1)" || bad "curl" "missing"

echo "--- permissions ---"
if [ -f "$ENV_FILE" ]; then
    mode=$(stat -c '%a' "$ENV_FILE" 2>/dev/null || echo '?')
    if [ "$mode" = "600" ]; then ok "bridge.env mode" "600"; else bad "bridge.env mode" "$mode (expected 600)"; fi
    if grep -q "^WL_AGENT_TOKEN='.\+'" "$ENV_FILE"; then
        ok "agent token" "present (not shown)"
    else
        bad "agent token" "empty - run install-win.ps1 on Windows"
    fi
else
    bad "bridge.env" "missing"
fi

echo "--- skill library ---"
# Skills are local assets: they belong to the machine, not to the delivery, so
# a missing or incomplete skill is a warning, never a failure. The product doc,
# the local index and the template must exist.
for f in example/README.md example/SKILLS.md example/_template/README.md; do
    if [ -f "$ROOT/$f" ]; then ok "example seed $f" "present"; else bad "example seed $f" "missing"; fi
done
skills=0
incomplete=0
for d in "$ROOT"/example/*/; do
    [ -d "$d" ] || continue
    name=$(basename "$d")
    case "$name" in _*) continue ;; esac
    skills=$((skills + 1))
    if [ ! -f "$d/README.md" ]; then
        incomplete=$((incomplete + 1))
        info "skill $name has no README.md (skipped, not a failure)"
    fi
done
info "$skills local skill folder(s), $incomplete without README.md"

echo "--- syntax ---"
if bash -n "$ROOT/linux/wl" 2>/dev/null; then ok "wl syntax" "ok"; else bad "wl syntax" "$(bash -n "$ROOT/linux/wl" 2>&1)"; fi
if command -v python3 >/dev/null 2>&1; then
    if python3 -c 'import ast,sys; ast.parse(open(sys.argv[1],encoding="utf-8").read())' "$ROOT/win/winbridge_agent.py" 2>/dev/null; then
        ok "agent syntax" "ok"
    else
        bad "agent syntax" "python parse failed"
    fi
fi

echo "--- tunnel ---"
port="${WL_AGENT_PORT:-18080}"
if [ -f "$ENV_FILE" ]; then
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    port="${WL_AGENT_PORT:-$port}"
fi
if command -v ss >/dev/null 2>&1 && ss -tln 2>/dev/null | grep -q "127.0.0.1:${port} "; then
    ok "tunnel listen" "127.0.0.1:${port}"
    if "$ROOT/linux/wl" ping >/dev/null 2>&1; then
        ok "wl ping" "agent answered"
        # Version skew between the two sides is the most common cause of
        # "it behaves differently than the docs say".
        if out=$("$ROOT/linux/wl" version 2>&1); then
            if printf '%s' "$out" | grep -q "different"; then
                bad "version match" "$(printf '%s' "$out" | tr '\n' ' ')"
            else
                ok "version match" "$(printf '%s' "$out" | head -1 | sed 's/.*: //')"
            fi
        else
            bad "wl version" "$out"
        fi
        if out=$("$ROOT/linux/wl" run --shell cmd 'echo WL-ROUNDTRIP' 2>&1) && echo "$out" | grep -q 'WL-ROUNDTRIP'; then
            ok "wl run round trip" "ok"
        else
            bad "wl run round trip" "$out"
        fi
        # Streaming: redirect to a FILE and watch it grow. Piping through tr or
        # `while read` buffers, which hides incremental arrival completely.
        # Ticks are 1.5 s apart on purpose: the client waits up to 1 s in the
        # submit call before switching to streaming, so a shorter gap can finish
        # inside one round trip and correctly show no spread at all.
        stream_out=/tmp/wl_verify_stream.$$
        rm -f "$stream_out"
        "$ROOT/linux/wl" run --timeout 25 \
            '1..4 | ForEach-Object { "t"; Start-Sleep -Milliseconds 1500 }' \
            >"$stream_out" 2>&1 &
        stream_pid=$!
        first_ms=""; last_ms=""; last_sz=""; start_ns=$(date +%s%N)
        while kill -0 "$stream_pid" 2>/dev/null; do
            sz=$(wc -c < "$stream_out" 2>/dev/null || echo 0)
            if [ "$sz" != "$last_sz" ]; then
                now=$(( ($(date +%s%N) - start_ns) / 1000000 ))
                [ -z "$first_ms" ] && [ "$sz" -gt 0 ] && first_ms=$now
                last_ms=$now
                last_sz=$sz
            fi
            sleep 0.1
        done
        wait "$stream_pid" 2>/dev/null
        rm -f "$stream_out"
        spread=$(( ${last_ms:-0} - ${first_ms:-0} ))
        if [ "$spread" -gt 1300 ]; then
            ok "wl run streams" "output spread over ${spread} ms"
        else
            bad "wl run streams" "output looked batched (spread ${spread} ms)"
        fi

        # Even spacing: a once-per-second command must arrive once per second.
        # Uneven gaps mean output arrival is quantised by a polling interval.
        jitter_out=/tmp/wl_verify_jitter.$$
        rm -f "$jitter_out"
        "$ROOT/linux/wl" run --timeout 25 \
            '1..5 | ForEach-Object { "t"; Start-Sleep -Seconds 1 }' \
            >"$jitter_out" 2>&1 &
        jitter_pid=$!
        jm=""; last_n=""; js=$(date +%s%N)
        while kill -0 "$jitter_pid" 2>/dev/null; do
            n=$(wc -l < "$jitter_out" 2>/dev/null || echo 0)
            if [ "$n" != "$last_n" ]; then
                jm="$jm $(( ($(date +%s%N) - js) / 1000000 ))"
                last_n=$n
            fi
            sleep 0.05
        done
        wait "$jitter_pid" 2>/dev/null
        rm -f "$jitter_out"
        gaps=$(printf '%s\n' $jm | awk 'NR>1 {print $1-p} {p=$1}')
        jmin=$(printf '%s\n' $gaps | sort -n | head -1)
        jmax=$(printf '%s\n' $gaps | sort -n | tail -1)
        if [ -n "$jmin" ] && [ -n "$jmax" ] && [ $((jmax - jmin)) -lt 700 ]; then
            ok "wl run pacing" "gaps ${jmin}-${jmax} ms"
        else
            bad "wl run pacing" "uneven gaps ${jmin:-?}-${jmax:-?} ms"
        fi
    else
        bad "wl ping" "no answer through the tunnel"
    fi
else
    info "tunnel not listening on 127.0.0.1:${port} (Windows side down) - skipping live checks"
fi

echo
if [ "$fail" -gt 0 ]; then
    printf '%d passed, %d FAILED\n' "$pass" "$fail"
    exit 1
fi
printf '%d checks passed\n' "$pass"
exit 0
