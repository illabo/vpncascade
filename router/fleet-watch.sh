#!/bin/sh
# Each round uses fresh TLS sessions. Only timings and result codes leave this script.
set -eu
umask 077
base=/tmp/fleet-watch
mkdir -p "$base"
if [ "${1:-}" = run ]; then
    while :; do
        "$0" sample || logger -t fleet-watch "sample unavailable"
        sleep 50
    done
fi
# Serialize with apply, including the selector write. Skip a round during a cutover.
exec 9>/tmp/fleet-xray.lock
flock -n 9 || exit 0
work=$(mktemp -d "$base/round.XXXXXX")
trap 'rm -rf "$work"' EXIT
trap 'exit 1' INT TERM HUP
controller=$(jq -er '.experimental.clash_api.external_controller' /etc/sing-box/config.json)
case "$controller" in 0.0.0.0:*) controller="127.0.0.1:${controller##*:}";; esac
api="http://$controller/proxies"
get() { curl -q --noproxy '*' -fsS --max-time 4 "$api/$1"; }
current=$(get main-out | jq -er '.now')
case "$current" in
    main-[12]-out) active=$current;;
    main-urltest-out) active=$(get main-urltest-out | jq -r '.now');;
    *) echo "unexpected selector" >&2; exit 1;;
esac
history="$base/health.json"
[ -s "$history" ] || echo '{}' > "$history"
case "$(jq -r '.round // 0' "$history")" in
    *[13579]) iphost=ipv4.icanhazip.com; site=1.1.1.1/; expected=redirect;;
    *) iphost=api.ipify.org; site=www.gstatic.com/generate_204; expected=204;;
esac
# Emit a positive duration in ms, or a short reason. Curl 7 to a SOCKS
# listener is a local service failure and cannot justify renting a server.
https() {
    local key="$1" url="$2" expect="$3" info code ms ip
    shift 3
    info=$(curl -q -4s --connect-timeout 6 --max-time 8 "$@" -o "$work/$key" \
        -w '%{http_code} %{time_total}' "https://$url") || {
        case "$?" in
            7) echo local;; 28) echo timeout;; 35|60) echo tls;;
            6) echo dns;; *) echo transport;;
        esac
        return
    }
    code=${info% *}
    if [ "$expect" = redirect ]; then
        case "$code" in 200|301|302) ;; *) echo status; return;; esac
    elif [ "$expect" = 204 ]; then
        [ "$code" = 204 ] || { echo status; return; }
    else
        [ "$code" = 200 ] || { echo status; return; }
        ip=$(tr -d '\r\n' < "$work/$key")
        [ "$ip" = "$expect" ] || { echo wrong_ip; return; }
    fi
    awk -v t="${info#* }" 'BEGIN {print int(t*1000)+1}'
}
delay() {
    curl -q --noproxy '*' -fs --max-time 9 \
        "$api/main-$1-out/delay?timeout=7500&url=https%3A%2F%2F$site" |
        jq -er '.delay | select(. > 0)' || echo 0
}
for i in 1 2; do
    slot=/etc/fleet-xray/slot$i.json
    jq -er '.outbounds[0].tag' "$slot" > "$work/name$i"
    addr=$(jq -er '.outbounds[0].settings.vnext[0].address' "$slot")
    proxy="socks5h://127.0.0.1:$((10800+i))"
    https "ip$i" "$iphost" "$addr" --noproxy '' -x "$proxy" > "$work/a$i" &
    https "web$i" "$site" "$expected" --noproxy '' -x "$proxy" > "$work/b$i" &
    delay "$i" > "$work/c$i" &
done
https control "$site" "$expected" --noproxy '*' > "$work/direct" &
(timeout 6 nslookup www.gstatic.com 127.0.0.43 >/dev/null 2>&1 && echo yes || echo no) > "$work/dns" &
wait
nft list ruleset 2>/dev/null | grep -q podkop || exit 1
for i in 1 2; do
    printf '%s %s %s %s\n' "$(cat "$work/name$i")" "$(cat "$work/a$i")" \
        "$(cat "$work/b$i")" "$(cat "$work/c$i")"
done > "$work/samples"
jq -ce --argjson now "$(date +%s)" --arg active "$active" \
    --arg direct "$(cat "$work/direct")" --arg dns "$(cat "$work/dns")" \
    --rawfile samples "$work/samples" -f /usr/libexec/fleet-score.jq "$history" > "$work/new"
choice=$(jq -er '.selected' "$work/new")
case "$choice" in main-[12]-out) ;; *) exit 1;; esac
if [ "$choice" != "$current" ]; then
    curl -q --noproxy '*' -fsS --max-time 4 -X PUT -H 'Content-Type: application/json' \
        -d "{\"name\":\"$choice\"}" "$api/main-out" >/dev/null
    [ "$(get main-out | jq -er '.now')" = "$choice" ] || exit 1
    logger -t fleet-watch "selector $current -> $choice"
fi
mv "$work/new" "$history"
