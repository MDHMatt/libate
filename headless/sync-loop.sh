#!/bin/bash
# Headless Libation sync loop.
#
# Each cycle: scan every configured Audible account -> liberate anything new ->
# run the post-sync hook (if one is mounted at /hooks/post-sync.sh). The hook is
# where downstream integrations live (AudioBookRequest reconcile, Audiobookshelf
# scan) - kept OUTSIDE the image so the deploying stack can evolve it via GitOps
# without an image rebuild.
#
# SYNC_INTERVAL: sleep between cycles (any `sleep` duration, e.g. 6h, 30m).
#                Set to -1 to run a single cycle and exit.
#
# On-demand runs: the login web helper (a separate container that shares /config but
# has no audiobook library mounted) writes "scan" or "liberate" into a request file.
# While sleeping, this loop polls for it every couple of seconds and wakes early:
#   scan     -> scan only (refresh accounts, no downloads, no hook)
#   liberate -> liberate + post-sync hook (download what is pending)
#   force    -> liberate --force + hook (also retry titles Audible recently refused)
#   retry:<ASIN> -> liberate <ASIN> + hook (one named title; no scan, Libation clears its back-off)
# Anything else (or no request) is the normal full cycle. Progress is published to a
# status file the web page reads: state|mode|timestamp|result. The tail of the cycle's
# LibationCli output goes to a second file (.sync-last-output) for the page to show.
#
# LIBERATE_LIMIT_BOOKS (optional, 1-9999): pace Audible by downloading at most this many new
# books per liberate run (LibationCli's own `--limit-books`; the rest wait for the next run).
# Unset or invalid = no cap, exactly as before. Not applied to a single-title retry.
#
# LIBERATE_DAILY_LIMIT (optional): PlusOnly | AllBooks (NoLimit or unset = off), with
# LIBERATE_DAILY_QUANTITY (1-999999) and LIBERATE_DAILY_UNIT (Books | MB | GB, default Books).
# Libation's rolling 24-hour download limit, applied to bulk liberate runs as `-o` overrides
# (Settings.json is never edited). Invalid or incomplete = ignored with a warning. Not applied
# to a single-title retry.
set -u

INTERVAL="${SYNC_INTERVAL:-6h}"
CONFIG_DIR="${LIBATION_CONFIG_DIR:-/config}"
REQUEST_FILE="${LIBATION_REQUEST_FILE:-${CONFIG_DIR}/.sync-request}"
STATUS_FILE="${LIBATION_STATUS_FILE:-${CONFIG_DIR}/.sync-status}"
OUTPUT_FILE="${LIBATION_LAST_OUTPUT_FILE:-${CONFIG_DIR}/.sync-last-output}"

LIMIT_BOOKS=
if [ -n "${LIBERATE_LIMIT_BOOKS:-}" ]; then
  if [[ "${LIBERATE_LIMIT_BOOKS}" =~ ^[1-9][0-9]{0,3}$ ]]; then
    LIMIT_BOOKS="${LIBERATE_LIMIT_BOOKS}"
  else
    echo "[libation-sync] WARN: ignoring invalid LIBERATE_LIMIT_BOOKS (want a whole number 1-9999)"
  fi
fi

# Optional daily download limit (Libation's own rolling-24-hour setting, documented at
# https://github.com/rmcrackan/Libation/blob/master/docs/features/daily-download-limit.md).
# Applied per command with the CLI's `-o Key=Value` override, so the persistent Settings.json
# is never edited. Every value is checked against a fixed list or pattern before it can reach
# the command line; anything invalid disables the limit and says why (fail open = today's behaviour).
DAILY_ARGS=()
DAILY_NOTE=
if [ -n "${LIBERATE_DAILY_LIMIT:-}" ] && [ "${LIBERATE_DAILY_LIMIT}" != "NoLimit" ]; then
  DAILY_UNIT="${LIBERATE_DAILY_UNIT:-Books}"
  if [ "${LIBERATE_DAILY_LIMIT}" != "PlusOnly" ] && [ "${LIBERATE_DAILY_LIMIT}" != "AllBooks" ]; then
    echo "[libation-sync] WARN: ignoring LIBERATE_DAILY_LIMIT (want NoLimit, PlusOnly or AllBooks)"
  elif ! [[ "${LIBERATE_DAILY_QUANTITY:-}" =~ ^[1-9][0-9]{0,5}$ ]]; then
    echo "[libation-sync] WARN: ignoring LIBERATE_DAILY_LIMIT (LIBERATE_DAILY_QUANTITY must be a whole number 1-999999)"
  elif [ "${DAILY_UNIT}" != "Books" ] && [ "${DAILY_UNIT}" != "MB" ] && [ "${DAILY_UNIT}" != "GB" ]; then
    echo "[libation-sync] WARN: ignoring LIBERATE_DAILY_LIMIT (LIBERATE_DAILY_UNIT must be Books, MB or GB)"
  else
    DAILY_ARGS=(-o "DailyDownloadLimit=${LIBERATE_DAILY_LIMIT}"
                -o "DailyDownloadLimitQuantity=${LIBERATE_DAILY_QUANTITY}"
                -o "DailyDownloadLimitUnit=${DAILY_UNIT}")
    DAILY_NOTE="Daily limit: ${LIBERATE_DAILY_LIMIT} ${LIBERATE_DAILY_QUANTITY} ${DAILY_UNIT} in any 24 hours (LIBERATE_DAILY_LIMIT); Libation skips titles over it and they wait for a later run."
  fi
fi

# write_status <state> <mode> <result>; atomic so the page never reads a torn line.
write_status() {
  printf '%s|%s|%s|%s\n' "$1" "$2" "$(date '+%Y-%m-%d %H:%M:%S')" "$3" > "${STATUS_FILE}.tmp" 2>/dev/null \
    && mv -f "${STATUS_FILE}.tmp" "${STATUS_FILE}" 2>/dev/null || true
}

# One scratch file per container; emptied at the start of every cycle. If mktemp fails the
# output simply is not kept (tee appends to /dev/null) - the container log is unaffected.
RUN_LOG="$(mktemp 2>/dev/null || echo /dev/null)"

# run_logged <command...>: run it, send its output to the container log AND keep a copy for
# the page. Returns the command's own exit status (not tee's).
run_logged() {
  "$@" 2>&1 | tee -a "${RUN_LOG}"
  return "${PIPESTATUS[0]}"
}

# publish_output <note>: keep the last ~60 lines (6 KB) of the cycle for the page, atomically.
publish_output() {
  {
    [ -n "$1" ] && printf '%s\n' "$1"
    tail -c 6000 "${RUN_LOG}" | tail -n 60
  } > "${OUTPUT_FILE}.tmp" 2>/dev/null && mv -f "${OUTPUT_FILE}.tmp" "${OUTPUT_FILE}" 2>/dev/null || true
}

echo "[libation-sync] starting; interval=${INTERVAL}; accounts configured: $(LibationCli export --help >/dev/null 2>&1 && echo cli-ok)"

# A previous container killed mid-cycle would leave "running" behind and keep the web
# buttons disabled forever; a stale request would also fire on boot. Clear both.
rm -f "${REQUEST_FILE}" 2>/dev/null || true
write_status idle full ok

MODE=full
ASIN=
while :; do
  # Re-stage config from the PERSISTENT volume each cycle. Upstream's entrypoint
  # only does this once at start, and it COPIES (only the DB is symlinked) - so an
  # account added later (e.g. by the login web helper, which writes straight to
  # /config via --libationFiles) would otherwise be invisible until a restart.
  for f in AccountsSettings.json Settings.json; do
    if [ -s "${CONFIG_DIR}/$f" ]; then
      cp -f "${CONFIG_DIR}/$f" "${LIBATION_CONFIG_INTERNAL:-/config-internal}/$f" 2>/dev/null || true
    fi
  done

  write_status running "${MODE}" ok
  RESULT=ok
  : > "${RUN_LOG}" 2>/dev/null || true
  PACING_NOTE=

  # A single-title retry skips the scan: naming an ASIN attempts it regardless, and one
  # fewer Audible round trip is the point of retrying just one.
  if [ "${MODE}" != "liberate" ] && [ "${MODE}" != "retry" ]; then
    echo "[libation-sync] $(date -Is) scan starting (all accounts)"
    run_logged LibationCli scan || { echo "[libation-sync] WARN: scan failed (rc=$?)"; RESULT=failed; }
  fi

  if [ "${MODE}" != "scan" ]; then
    echo "[libation-sync] $(date -Is) liberate starting (mode=${MODE})"
    # force: also retry titles Libation is backing off on (Audible refused them) and ones
    # missing from the last scan. Only ever requested by hand from the web helper.
    LIBERATE_ARGS=()
    [ "${MODE}" = "force" ] && LIBERATE_ARGS=(--force)
    # retry: ASIN was validated as 10 uppercase letters/digits when the request was read.
    [ "${MODE}" = "retry" ] && LIBERATE_ARGS=("${ASIN}")
    # Optional pacing cap for bulk runs; a one-title retry is already as small as it gets.
    if [ -n "${LIMIT_BOOKS}" ] && [ "${MODE}" != "retry" ]; then
      LIBERATE_ARGS+=(--limit-books "${LIMIT_BOOKS}")
      PACING_NOTE="Pacing: at most ${LIMIT_BOOKS} new books per run (LIBERATE_LIMIT_BOOKS); the rest wait for the next run."
    fi
    # Optional daily limit for bulk runs; a hand-picked single-title retry is never held back by it.
    if [ "${#DAILY_ARGS[@]}" -gt 0 ] && [ "${MODE}" != "retry" ]; then
      LIBERATE_ARGS+=("${DAILY_ARGS[@]}")
      PACING_NOTE="${PACING_NOTE:+${PACING_NOTE}$'\n'}${DAILY_NOTE}"
    fi
    run_logged LibationCli liberate "${LIBERATE_ARGS[@]}" || { echo "[libation-sync] WARN: liberate failed (rc=$?)"; RESULT=failed; }

    if [ -x /hooks/post-sync.sh ]; then
      echo "[libation-sync] $(date -Is) running post-sync hook"
      /hooks/post-sync.sh || echo "[libation-sync] WARN: post-sync hook failed (rc=$?)"
    elif [ -f /hooks/post-sync.sh ]; then
      # Bind-mounted from a repo checkout: the file may arrive without +x.
      bash /hooks/post-sync.sh || echo "[libation-sync] WARN: post-sync hook failed (rc=$?)"
    fi
  fi

  publish_output "${PACING_NOTE}"
  write_status idle "${MODE}" "${RESULT}"

  [ "${INTERVAL}" = "-1" ] && { echo "[libation-sync] single-run mode, exiting"; break; }
  echo "[libation-sync] $(date -Is) cycle complete; sleeping ${INTERVAL}"

  # Sleep, but wake early if the web helper left a request.
  MODE=full
  ASIN=
  sleep "${INTERVAL}" &
  sleeper=$!
  while kill -0 "${sleeper}" 2>/dev/null; do
    if [ -e "${REQUEST_FILE}" ]; then
      kill "${sleeper}" 2>/dev/null || true
      break
    fi
    sleep 2
  done
  wait "${sleeper}" 2>/dev/null || true

  if [ -e "${REQUEST_FILE}" ]; then
    REQUESTED="$(head -c 32 "${REQUEST_FILE}" 2>/dev/null | tr -d '[:space:]')"
    rm -f "${REQUEST_FILE}" 2>/dev/null || true
    case "${REQUESTED}" in
      scan|liberate|force) MODE="${REQUESTED}" ;;
      retry:*)
        # The request file is writable by the web helper, so never pass its text to
        # LibationCli unchecked: only a bare ASIN (10 uppercase letters/digits) is accepted.
        if [[ "${REQUESTED#retry:}" =~ ^[A-Z0-9]{10}$ ]]; then
          MODE=retry
          ASIN="${REQUESTED#retry:}"
        else
          echo "[libation-sync] ignoring malformed retry request"
        fi ;;
    esac
    echo "[libation-sync] $(date -Is) on-demand request: ${MODE}"
  fi
done
