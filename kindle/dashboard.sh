#!/bin/sh
# dashboard.sh — run ON a jailbroken Kindle (tested on Paperwhite 2; works on
# most). Fetches the rendered PNG from the renderer and paints it on the e-ink
# screen, refreshing on a timer. A periodic full (flashing) refresh de-ghosts.
#
# Painter: prefers fbink (nicer partial refresh) but falls back to the stock
# `eips` that ships on every jailbroken Kindle — so no install is required.
# Requires curl (present on most jailbroken Kindles).
#
# SET THIS URL to wherever the renderer is reachable from the Kindle. The
# Kindle's ancient TLS can't do modern HTTPS, so serve plain HTTP (see
# INSTALLATION.md for a reverse-proxy example). All visual options — rotation,
# dark mode, which widgets — are set on the RENDERER (container env), so the
# device just opens the bare link.
URL="${DASH_URL:-http://CHANGE-ME.lan/dash.png}"
# Optional: fetch over your Tailscale tailnet, so the dashboard also works away
# from home. Needs the KOReader tailscale plugin, whose tailscaled always serves
# an HTTP proxy on 127.0.0.1:1056 (TUN or userspace mode). The proxy resolves
# MagicDNS names, e.g. DASH_URL=http://servarr:8810/dash.png with
# DASH_PROXY=http://127.0.0.1:1056. Empty = plain LAN fetch, no Tailscale.
DASH_PROXY="${DASH_PROXY:-}"
# The plugin's binaries. KOReader starts tailscaled on open; after a reboot
# straight into KUAL nothing has, so we start it from here (see ensure_tailscale).
TS_BIN="${TS_BIN:-/mnt/us/koreader/plugins/tailscale.koplugin/bin}"
# Public IP lookup, for the renderer's geo-IP location: the weather and the time
# follow the Kindle when it travels. Plain-HTTP services that answer with the
# bare IP, tried in order. Direct, not through DASH_PROXY: the renderer must see
# the network the Kindle is on. IPv4 only (-4): the renderer compares it with
# its own public IPv4 to detect home. Empty = do not send an IP.
IP_URLS="${IP_URLS-http://api.ipify.org http://ifconfig.me/ip}"
IP_EVERY=15        # look up again every N cycles (and when the Wi-Fi network changes)
PUBLIC_IP=""
LAST_ESSID=""
IMG="/tmp/dash.png"
HEADERS="${HEADERS:-/tmp/dash.headers}"  # response headers of the last fetch
DARK=""            # mode of the last frame: 1 = light-on-black, 0 = black-on-white
LOG="${LOG:-/tmp/kindle-dash.log}"
FULL_EVERY=30      # full flashing refresh every N cycles (here: 30 min) to de-ghost
# 1 = stop the stock Kindle UI so its idle timer can't suspend/lock the device
# (the real never-sleep fix for a wall dashboard). Reversible: cleanup restarts
# it, or reboot. Leave 0 if you still want the normal UI available.
STOP_FRAMEWORK="${STOP_FRAMEWORK:-0}"
# Refresh once per minute, aligned to the top of the minute (see loop below) so
# the clock flips with the wall clock instead of drifting up to ~2 min behind.

# Send all our stdout/stderr to a logfile so curl/shell chatter never paints
# onto the e-ink console (eips draws the image straight to the panel, so the
# dashboard itself is unaffected). Tail it with: cat $LOG
exec >>"$LOG" 2>&1

# --- pick a painter -------------------------------------------------------
# fbink if available (override with FBINK=/path), else the built-in eips.
FBINK="${FBINK:-fbink}"
if ! command -v "$FBINK" >/dev/null 2>&1 && [ ! -x "$FBINK" ]; then
  # Not /mnt/us/koreader/fbink: KOReader bundles a build without image support.
  for c in /mnt/us/fbink /mnt/us/bin/fbink \
           /mnt/us/extensions/fbink/bin/fbink /usr/local/bin/fbink; do
    [ -x "$c" ] && FBINK="$c" && break
  done
fi
if command -v "$FBINK" >/dev/null 2>&1 || [ -x "$FBINK" ]; then
  PAINT=fbink
elif command -v eips >/dev/null 2>&1; then
  PAINT=eips
else
  echo "no painter found (need fbink or the stock eips)" >&2
  exit 1
fi

paint() {  # $1 = 1 for a full flashing refresh, 0 for a fast partial one
  if [ "$PAINT" = fbink ]; then
    if [ "$1" = 1 ]; then "$FBINK" -c -f -g file="$IMG"
    else "$FBINK" -g file="$IMG"; fi && return
    # Some fbink builds are compiled without image support ("Image support is
    # disabled in this FBInk build!") — fall back to eips for good.
    echo "fbink at $FBINK can't draw images; falling back to eips"
    PAINT=eips
  fi
  [ "$1" = 1 ] && eips -c          # clear (de-ghost) on the full cycle
  eips -g "$IMG"
}

# --- Tailscale (only when DASH_PROXY is set) -------------------------------
# Start tailscaled the way the KOReader plugin does, if nothing has yet. We run
# the binary directly rather than the plugin's start script, whose interface
# differs between plugin versions. Same state dir as the plugin, so the Kindle
# keeps its node identity: bin/ if it takes chmod, else tmpfs seeded from bin/.
# No `tailscale up`: the daemon resumes its saved up/down state by itself.
# Userspace mode, as the plugin uses — we only need the proxy.
# Left running on Stop: KOReader shares it, and it idles frozen while asleep.
ensure_tailscale() {
  [ -n "$DASH_PROXY" ] || return 0
  pgrep tailscaled >/dev/null 2>&1 && return 0
  if [ ! -x "$TS_BIN/tailscaled" ]; then
    echo "DASH_PROXY is set but no tailscaled in $TS_BIN; is the plugin installed?"
    return 0
  fi
  statedir="$TS_BIN"
  if ! { touch "$TS_BIN/.chmod_test" && chmod 0600 "$TS_BIN/.chmod_test"; } 2>/dev/null; then
    statedir=/tmp/tailscale
    mkdir -p "$statedir"
    for f in tailscaled.state tailscaled.log.conf; do
      # don't clobber a newer tmpfs copy from earlier this boot
      [ -f "$TS_BIN/$f" ] && [ ! -f "$statedir/$f" ] && cp -f "$TS_BIN/$f" "$statedir/$f"
    done
  fi
  rm -f "$TS_BIN/.chmod_test" 2>/dev/null
  # the proxy binds 127.0.0.1; some firmwares leave loopback down
  ifconfig lo 2>/dev/null | grep -q '127\.0\.0\.1' ||
    ifconfig lo 127.0.0.1 netmask 255.0.0.0 up 2>/dev/null
  # KOReader's CA bundle beats the firmware's ancient one for the control plane
  ca=/mnt/us/koreader/data/ca-bundle.crt
  echo "starting tailscaled from $TS_BIN (state in $statedir)"
  (
    cd "$TS_BIN" || exit 1
    [ -r "$ca" ] && SSL_CERT_FILE="$ca" && export SSL_CERT_FILE
    XDG_CACHE_HOME="$statedir" ./tailscaled --statedir="$statedir/" \
      --tun=userspace-networking \
      --socks5-server=127.0.0.1:1055 \
      --outbound-http-proxy-listen=127.0.0.1:1056 \
      >tailscaled.log 2>&1 &
  )
  sleep 5  # let the proxy come up so this cycle's fetch has a chance
}

# Battery level for the dashboard's battery widget, as a query string
# ("battery=82&charging=0"), or nothing if powerd doesn't report it.
battery_query() {
  lvl=$(lipc-get-prop com.lab126.powerd battLevel 2>/dev/null)
  case "$lvl" in ''|*[!0-9]*) return ;; esac
  chg=$(lipc-get-prop com.lab126.powerd isCharging 2>/dev/null)
  [ "$chg" = 1 ] || chg=0
  echo "battery=$lvl&charging=$chg"
}

# Refresh PUBLIC_IP at the first cycle, when the Wi-Fi network name changes,
# and every IP_EVERY cycles ($1 = cycle number). A failed lookup clears it
# (the renderer then keeps its location) and tries again next cycle.
update_public_ip() {
  [ -n "$IP_URLS" ] || return 0
  essid=$(lipc-get-prop com.lab126.wifid currentEssid 2>/dev/null)
  if [ -n "$PUBLIC_IP" ] && [ "$essid" = "$LAST_ESSID" ] && [ $(($1 % IP_EVERY)) -ne 0 ]; then
    return 0
  fi
  LAST_ESSID="$essid"
  PUBLIC_IP=""
  for u in $IP_URLS; do
    ip=$(curl -4 -s -m 5 "$u" 2>/dev/null)
    case "$ip" in
      ''|*[!0-9.]*) continue ;;  # not a bare IPv4 (an error page, IPv6)
    esac
    PUBLIC_IP="$ip"
    return 0
  done
  echo "public IP lookup failed; next cycle tries again"
}

fetch() {
  url="$URL"
  q=$(battery_query)
  [ -n "$PUBLIC_IP" ] && q="${q:+$q&}ip=$PUBLIC_IP"
  if [ -n "$q" ]; then
    case "$URL" in *\?*) url="$URL&$q" ;; *) url="$URL?$q" ;; esac
  fi
  if [ -n "$DASH_PROXY" ]; then
    curl -s -m 30 -x "$DASH_PROXY" -D "$HEADERS" -o "$IMG" "$url"
  else
    curl -s -m 30 -D "$HEADERS" -o "$IMG" "$url"
  fi
}

# Mode of the fetched frame ("1" or "0", from the X-Dash-Dark header), or
# nothing if the renderer is too old to send it.
frame_dark() {
  sed -n 's/^[Xx]-[Dd]ash-[Dd]ark: *\([01]\).*/\1/p' "$HEADERS" 2>/dev/null
}

# Clean shutdown: on stop (KUAL Stop / pkill -TERM), restore the screensaver and
# clear the screen so the Kindle returns to normal without a reboot.
cleanup() {
  lipc-set-prop com.lab126.powerd preventScreenSaver 0 2>/dev/null
  [ "$STOP_FRAMEWORK" = 1 ] && { start lab126_gui 2>/dev/null || /etc/init.d/framework start 2>/dev/null; }
  command -v eips >/dev/null 2>&1 && eips -c 2>/dev/null
  exit 0
}
trap cleanup TERM INT

# Keep the screen from blanking while the dashboard is up.
lipc-set-prop com.lab126.powerd preventScreenSaver 1 2>/dev/null
# Kiosk mode: stop the stock UI so it can't idle-suspend/lock the device.
# (Command varies by firmware; try both. Reverse in cleanup.)
if [ "$STOP_FRAMEWORK" = 1 ]; then
  stop lab126_gui 2>/dev/null || /etc/init.d/framework stop 2>/dev/null
fi

i=0
while true; do
  # cheap when it's already up; restarts it if it died (or after a reboot)
  ensure_tailscale
  update_public_ip "$i"
  if fetch; then
    full=0
    [ $((i % FULL_EVERY)) -eq 0 ] && full=1
    # The switch at sunset/sunrise (DASH_DARK=auto) inverts every pixel, and a
    # partial refresh would leave a ghost of the old frame.
    dark=$(frame_dark)
    if [ -n "$dark" ] && [ "$dark" != "$DARK" ]; then
      full=1
      DARK="$dark"
    fi
    paint "$full"
  fi
  # re-assert each cycle — the framework can reset it after a while
  lipc-set-prop com.lab126.powerd preventScreenSaver 1 2>/dev/null
  # else: keep the last frame up; retry next cycle (Wi-Fi blip, renderer reboot)
  i=$((i + 1))
  # Sleep until the top of the next minute so the clock stays in sync. Strip a
  # leading zero first — busybox ash reads $((08)) as bad octal and aborts, and
  # the bash-only 10# base prefix isn't available here.
  secs=$(date +%S)
  secs=${secs#0}
  sleep $((60 - secs))
done
