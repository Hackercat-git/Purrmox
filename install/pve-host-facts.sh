#!/bin/bash
# Run on the Proxmox host. Writes the CPU temperature and (with --updates) the number of pending apt
# upgrades per running container (plus file counts of copies listed in /etc/purrmox-copies.conf) to /var/lib/purrmox/host_facts.json inside the Purrmox container.
# Usage: pve-host-facts.sh <purrmox-ctid> [--updates]
# Cron example:
#   */5 * * * * root /usr/local/bin/pve-host-facts.sh 120
#   30 5 * * *  root /usr/local/bin/pve-host-facts.sh 120 --updates
set -u

CT="${1:?container id of Purrmox}"
STATE=/var/lib/purrmox-facts
mkdir -p "$STATE"

if [ "${2:-}" = "--updates" ]; then
    : > "$STATE/updates.new"
    for id in $(pct list | awk 'NR>1 && $2=="running" {print $1}'); do
        count=$(timeout 300 pct exec "$id" -- sh -c 'command -v apt-get >/dev/null || exit 0
            apt-get update -qq >/dev/null 2>&1
            apt-get -s upgrade 2>/dev/null | grep -c "^Inst"' </dev/null 2>/dev/null)
        case "$count" in
            '' | *[!0-9]*) ;;
            *) echo "$id $count" >> "$STATE/updates.new" ;;
        esac
    done
    mv "$STATE/updates.new" "$STATE/updates"
    date +%s > "$STATE/updates_ts"
fi

# Lines "name|source directory|copy directory": count which source files exist in the copy.
if { [ "${2:-}" = "--updates" ] || [ "${2:-}" = "--copies" ]; } && [ -f /etc/purrmox-copies.conf ]; then
    python3 - /etc/purrmox-copies.conf > "$STATE/copies.json" <<'PY'
import json, os, sys

out = []
for line in open(sys.argv[1], encoding="utf-8"):
    parts = line.strip().split("|")
    if len(parts) != 3 or line.startswith("#"):
        continue
    name, source, copy = parts
    files = copied = size = 0
    for root, _dirs, names in os.walk(source):
        for n in names:
            path = os.path.join(root, n)
            files += 1
            size += os.path.getsize(path)
            other = os.path.join(copy, os.path.relpath(path, source))
            if os.path.isfile(other) and os.path.getsize(other) == os.path.getsize(path):
                copied += 1
    out.append({"name": name, "files": files, "copied": copied, "bytes": size})
print(json.dumps(out))
PY
    date +%s > "$STATE/copies_ts"
fi

temp=""
for dir in /sys/class/hwmon/hwmon*; do
    case "$(cat "$dir/name" 2>/dev/null)" in
        k10temp | coretemp | cpu_thermal)
            raw=$(cat "$dir"/temp*_input 2>/dev/null | sort -n | tail -n 1)
            [ -n "$raw" ] && temp=$((raw / 1000))
            ;;
    esac
done

updates=$(awk '{printf "%s\"%s\": %s", (NR > 1 ? ", " : ""), $1, $2}' "$STATE/updates" 2>/dev/null)
updates_ts=$(cat "$STATE/updates_ts" 2>/dev/null || echo null)
temps=""
[ -n "$temp" ] && temps="\"$(hostname -s)\": $temp"

copies=$(cat "$STATE/copies.json" 2>/dev/null)
copies_ts=$(cat "$STATE/copies_ts" 2>/dev/null || echo null)
printf '{"ts": %s, "temps": {%s}, "updates": {%s}, "updates_ts": %s, "copies": %s, "copies_ts": %s}\n' \
    "$(date +%s)" "$temps" "$updates" "$updates_ts" "${copies:-[]}" "$copies_ts" > "$STATE/facts.json"
pct push "$CT" "$STATE/facts.json" /var/lib/purrmox/host_facts.json --perms 0644
