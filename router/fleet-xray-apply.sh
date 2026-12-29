#!/bin/sh
# Read a pair of loopback-only Xray client configs on stdin. Never log the input.
set -eu
umask 077
dir=/etc/fleet-xray
service=/etc/init.d/fleet-xray
bin=/usr/bin/fleet-xray
mode=${1:-update}
case "$mode" in install|update|trial|verify|keep1|keep2) ;; *) exit 2;; esac
exec 9>/tmp/fleet-xray.lock
# The local watcher briefly holds the same lock while measuring the pair.
attempt=0
while ! flock -n 9; do
    attempt=$((attempt+1))
    [ "$attempt" -le 20 ] || { echo "Another Xray update is running" >&2; exit 1; }
    sleep 1
done
work=$(mktemp -d /tmp/fleet-apply.XXXXXX)
trial=
changed=
committed=no
stop_trial() {
    if [ -n "$trial" ]; then
        kill "$trial" 2>/dev/null || true
        wait "$trial" 2>/dev/null || true
        trial=
    fi
}
finish() {
    rc=$?
    trap - EXIT INT TERM HUP
    stop_trial
    if [ "$committed" = no ] && [ -n "$changed" ]; then
        echo 'Restoring previous Xray slots' >&2
        for i in $changed; do
            file="$dir/slot$i.json"
            if [ -f "$work/old$i" ]; then
                cp -p "$work/old$i" "$file.new" && mv "$file.new" "$file"
            else
                rm -f "$file"
            fi
        done
        "$service" reload </dev/null >/dev/null 2>&1 9>&- || echo 'Xray rollback reload failed' >&2
    fi
    rm -rf "$work"
    exit "$rc"
}
trap finish EXIT
trap 'exit 1' INT TERM HUP
fail() { echo "$*" >&2; exit 1; }
check_ip() {
    local expected="$1" port="$2" actual host
    for host in api.ipify.org ipv4.icanhazip.com; do
        actual=$(curl -q -4fsS --noproxy '' -x "socks5h://127.0.0.1:$port" \
            --connect-timeout 7 --max-time 12 "https://$host" 2>/dev/null) || continue
        [ "$actual" = "$expected" ] && return 0
    done
    fail "Egress mismatch or failed HTTPS on local port $port"
}
check_live() {
    local tag="$1" target
    for target in 1.1.1.1/ www.gstatic.com/generate_204; do
        if curl -q -fsS --max-time 11 \
            "http://$controller/proxies/$tag/delay?timeout=8000&url=https%3A%2F%2F$target" 2>/dev/null |
            jq -e '.delay > 0' >/dev/null; then return 0; fi
    done
    fail "Live sing-box path failed: $tag"
}
controller=$(jq -er '.experimental.clash_api.external_controller' /etc/sing-box/config.json)
case "$controller" in 0.0.0.0:*) controller="127.0.0.1:${controller##*:}";; esac
cat > "$work/request"
version=$(jq -er .version "$work/request")
[ "$("$bin" version | awk 'NR==1{print $2}')" = "$version" ] || fail 'Unexpected Xray binary version'
[ "$(jq '.slots | length' "$work/request")" = 2 ] || fail 'Expected two slots'
for i in 1 2; do
    file="$dir/slot$i.json"
    cfg="$work/slot$i.json"
    jq -e ".slots[$((i-1))]" "$work/request" >"$cfg"
    jq -e --argjson port "$((10800+i))" '
        (.inbounds|length)==1 and .inbounds[0].listen=="127.0.0.1" and
        .inbounds[0].protocol=="socks" and .inbounds[0].port==$port and
        (.outbounds|length)==1 and .outbounds[0].protocol=="vless"' "$cfg" >/dev/null || fail "Invalid slot $i"
    if [ "$mode" != install ]; then
        [ -s "$file" ] || fail "Missing slot $i. Install bridge first."
        url=$(uci -q get podkop.main.urltest_proxy_links | awk -v n="$i" '{print $n}')
        [ "$url" = "socks5://127.0.0.1:$((10800+i))" ] || fail 'Podkop endpoint mismatch'
    fi
    if [ -f "$file" ] && [ "$(sha256sum <"$file")" = "$(sha256sum <"$cfg")" ]; then continue; fi
    case "$mode" in verify|keep*) fail "Slot $i differs from inventory";; esac
    "$bin" run -test -config "$cfg" >"$work/check" 2>&1 || fail "Invalid Xray config for slot $i"
    jq '.inbounds[0].port=11809' "$cfg" >"$work/trial.json"
    "$bin" run -config "$work/trial.json" </dev/null >"$work/log" 2>&1 9>&- &
    trial=$!
    sleep 1
    kill -0 "$trial" 2>/dev/null || fail 'Trial could not start'
    check_ip "$(jq -er '.outbounds[0].settings.vnext[0].address' "$cfg")" 11809
    # A single successful request previously admitted intermittent paths.
    for host in www.gstatic.com/generate_204 1.1.1.1/ www.gstatic.com/generate_204 1.1.1.1/; do
        code=$(curl -q -4s --noproxy '' -x socks5h://127.0.0.1:11809 --max-time 8 \
            --connect-timeout 6 -o /dev/null -w '%{http_code}' "https://$host") || code=000
        case "$host:$code" in
            www.gstatic.com/*:204|1.1.1.1/:200|1.1.1.1/:301|1.1.1.1/:302) ;;
            *) fail "Candidate $i failed repeated HTTPS checks";;
        esac
    done
    stop_trial
    echo "Candidate $i passed HTTPS egress"
    touch "$work/update$i"
done

if [ "$mode" = trial ]; then
    [ -f "$work/update1" ] || [ -f "$work/update2" ] || fail 'No candidate to test'
    exit 0
fi

for i in 1 2; do
    [ -f "$work/update$i" ] || continue
    file="$dir/slot$i.json"
    if [ -f "$file" ]; then cp -p "$file" "$work/old$i"; fi
    cp "$work/slot$i.json" "$file.new"
    chown root:sing-box "$file.new"
    chmod 640 "$file.new"
    changed="$changed $i"
    mv "$file.new" "$file"
done
if [ -n "$changed" ]; then
    "$service" reload </dev/null >/dev/null 2>&1 9>&-
    sleep 3
fi
for i in 1 2; do
    if [ "$mode" != install ]; then
        jq -e --arg tag "main-$i-out" --argjson port "$((10800+i))" '
            .outbounds[] | select(.tag==$tag and .type=="socks" and
            .server=="127.0.0.1" and .server_port==$port and (.version|tostring)=="5")
        ' /etc/sing-box/config.json >/dev/null || fail "Wrong sing-box slot $i"
    fi
    # Always match BOTH files and mappings. A failed victim must not veto its
    # own replacement. Live verification after cutover still covers both paths.
    case "$mode:$i" in keep1:2|keep2:1) continue;; esac
    check_ip "$(jq -er '.outbounds[0].settings.vnext[0].address' "$work/slot$i.json")" "$((10800+i))"
    if [ "$mode" != install ]; then check_live "main-$i-out"; fi
    echo "Verified exit $i"
done
if [ "$mode" != install ]; then
    check_live direct-out
    nslookup api.ipify.org 127.0.0.43 >/dev/null 2>&1 || fail 'Local DNS failed'
    nft list ruleset | grep -q podkop || fail 'Missing Podkop rules'
fi
case "$mode" in
    keep1|keep2)
        choice="main-${mode#keep}-out"
        curl -q --noproxy '*' -fsS --max-time 5 -X PUT -H 'Content-Type: application/json' \
            -d "{\"name\":\"$choice\"}" "http://$controller/proxies/main-out" >/dev/null
        [ "$(curl -q --noproxy '*' -fsS --max-time 4 "http://$controller/proxies/main-out" | jq -r .now)" = "$choice" ] ||
            fail 'Could not select the healthy survivor'
        ;;
esac
committed=yes
