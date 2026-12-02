#!/usr/bin/env python3
"""Tiny web helper for adding Audible accounts to headless Libation.

Why this exists: `LibationCli login-external` only prints the Audible sign-in
URL when stdin is a TTY, and the PKCE verifier lives in that process - so the
process must stay alive between "give me the URL" and "here is the URL I was
redirected to". This app drives it under a pty so the whole flow works in a
browser, no terminal needed.

Deliberately stdlib-only (the image is a .NET runtime + python3-minimal) and
deliberately dumb: two POSTs, an in-memory session map, no database.

Writes go to LIBATION_FILES (default /config) - the PERSISTENT volume - via
--libationFiles, NOT the ephemeral /config-internal staging copy.

Protect it behind the SSO gate: it binds LOGIN_WEB_BIND (default 0.0.0.0) with no
authentication of its own, so anyone who can reach LOGIN_WEB_PORT (default 8099)
can add or list accounts - NEVER publish that port without the SSO gate in front.
It never sees an Amazon password (you log in on Amazon's own page); it only relays
the post-login URL.
"""
from __future__ import annotations

import errno
import html
import json
import os
import pty
import re
import secrets
import signal
import sqlite3
import subprocess
import threading
import tempfile
import time
from contextlib import closing
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

LIBATION_CLI = os.environ.get("LIBATION_CLI", "/libation/LibationCli")
LIBATION_FILES = os.environ.get("LIBATION_FILES", "/config")
# Default 0.0.0.0 so the SSO reverse proxy (a separate host) can reach it; set to
# 127.0.0.1 only when a proxy is co-located. Either way it MUST sit behind SSO.
BIND_ADDRESS = os.environ.get("LOGIN_WEB_BIND", "0.0.0.0")
PORT = int(os.environ.get("LOGIN_WEB_PORT", "8099"))
SESSION_TTL = 900  # 15 min to complete a login before the child is reaped
# The forms are tiny (email + locale, or a token + one URL); anything larger is
# rejected before it is read, so a bogus Content-Length cannot exhaust memory.
MAX_BODY = 64 * 1024

URL_RE = re.compile(rb"https://\S*amazon\S*")
# pending[token] = {"pid": int, "fd": int, "started": float, "email": str}
# Mutated from multiple request threads (ThreadingHTTPServer) - guard every dict
# access with _lock. The lock protects ONLY the dict, never the blocking pty I/O.
pending: dict[str, dict] = {}
_lock = threading.Lock()
_start_lock = threading.Lock()
REAUTH_CSRF = secrets.token_urlsafe(32)
# `list-accounts` Authenticated values besides yes/no: an obsolete (legacy) Audible device
# registration, or one Libation has marked for a fresh sign-in. Both need Re-authenticate.
STALE_SIGNIN = frozenset({"legacy", "re-login needed"})


# --- Library actions: ask the sync loop to scan / liberate -------------------------
# This container deliberately has no audiobook library or hook mounts, so it must NOT
# run `liberate` itself (the files would land in its own filesystem). Instead the page
# drops a request file on the shared /config volume; headless/sync-loop.sh (in the
# libation-sync container, which has the right mounts) picks it up within a couple of
# seconds, runs it, and reports progress through a status file this page reads back.
REQUEST_PATH = os.environ.get("LIBATION_REQUEST_FILE", str(Path(LIBATION_FILES) / ".sync-request"))
STATUS_PATH = os.environ.get("LIBATION_STATUS_FILE", str(Path(LIBATION_FILES) / ".sync-status"))
# The tail of the last run's LibationCli output, written by sync-loop.sh so the page can show
# what happened without opening the container log. Treated as untrusted text: escaped, and
# stripped of terminal control sequences, on the way out.
LAST_OUTPUT_PATH = os.environ.get("LIBATION_LAST_OUTPUT_FILE", str(Path(LIBATION_FILES) / ".sync-last-output"))
LAST_OUTPUT_MAX = 8192
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")  # keeps tab and newline
# action -> (request value, button label, what the loop runs)
ACTIONS = {
    "scan": ("scan", "Refresh accounts"),
    "liberate": ("liberate", "Download pending books"),
    "force": ("force", "Retry refused books"),
}
MODE_LABEL = {"full": "Scheduled sync", "scan": "Refresh accounts", "liberate": "Download pending books",
              "force": "Retry refused books", "retry": "Retry one title"}
# `liberate --force` overrides Libation's back-off for titles Audible refused, so repeated
# presses add Audible traffic (which itself risks throttling). One per hour per process.
FORCE_COOLDOWN = 3600
_last_force = 0.0
# Retrying ONE title is gentler, but the same title is not worth re-asking within the hour
# (Libation resets its back-off on every explicit attempt, so spamming it only adds traffic).
ASIN_RE = re.compile(r"[A-Z0-9]{10}")
RETRY_COOLDOWN = 3600
_last_retry: dict[str, float] = {}
# DownloadFailureKind, as Libation stores it (do not renumber upstream) -> plain wording.
FAILURE_KIND = {0: "Audible denied a download licence", 1: "Audible has no audio yet",
                2: "Possible Audible outage or throttling"}


def read_status() -> dict[str, str] | None:
    """Parse the loop's status file: state|mode|timestamp|result (None if absent/odd)."""
    try:
        parts = Path(STATUS_PATH).read_text(encoding="utf-8").strip().split("|")
    except OSError:
        return None
    if len(parts) != 4 or parts[0] not in {"idle", "running"}:
        return None
    return dict(zip(("state", "mode", "time", "result"), parts))


def request_pending() -> bool:
    return os.path.exists(REQUEST_PATH)


def last_output() -> str:
    """Tail of the last run's LibationCli output, cleaned for display ('' if none yet)."""
    try:
        with open(LAST_OUTPUT_PATH, "rb") as stream:
            raw = stream.read(LAST_OUTPUT_MAX)
    except OSError:
        return ""
    text = _ANSI_RE.sub("", raw.decode("utf-8", "replace"))
    return _CONTROL_RE.sub("", text).strip()


def output_panel() -> str:
    text = last_output()
    if not text:
        return ""
    return ('<details><summary>Output from the last run</summary>'
            '<pre class=output tabindex="0" role="region" aria-label="Output from the last run">'
            f'{html.escape(text)}</pre></details>')


def request_sync(action: str, asin: str = "") -> str | None:
    """Queue `action` for the sync loop. Returns None on success, else why not.

    action "retry" needs `asin`: one title, written as "retry:<ASIN>".
    """
    global _last_force
    status = read_status()
    if status and status["state"] == "running":
        return "The sync service is busy; wait for it to finish."
    if action == "force" and time.monotonic() - _last_force < FORCE_COOLDOWN and _last_force:
        wait = int((FORCE_COOLDOWN - (time.monotonic() - _last_force)) / 60) + 1
        return f"Retry refused books was used recently; try again in about {wait} minutes."
    if action == "retry":
        if not ASIN_RE.fullmatch(asin):
            return "That is not a valid title id."
        last = _last_retry.get(asin)
        if last and time.monotonic() - last < RETRY_COOLDOWN:
            wait = int((RETRY_COOLDOWN - (time.monotonic() - last)) / 60) + 1
            return f"That title was retried recently; try again in about {wait} minutes."
    try:
        # O_EXCL: if a request is already waiting, do not overwrite it.
        fd = os.open(REQUEST_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o660)
    except FileExistsError:
        return "A request is already waiting for the sync service."
    except OSError as exc:
        return f"Cannot write the request ({exc.strerror}); nothing was queued."
    with os.fdopen(fd, "w") as stream:
        stream.write((f"retry:{asin}" if action == "retry" else ACTIONS[action][0]) + "\n")
    if action == "force":
        _last_force = time.monotonic()
    elif action == "retry":
        _last_retry[asin] = time.monotonic()
    return None


def refused_titles() -> list[dict]:
    """Titles Libation is currently backing off on, soonest retry first.

    Read-only from Libation's DownloadAttemptFailures table (RetryAfter in the future).
    Any failure - no database yet, an older Libation without the table - degrades to an
    empty list so the page still renders.
    """
    db = os.environ.get("LIBATION_DB", "/db/LibationContext.db")
    if not os.path.exists(db):
        return []
    try:
        # closing(): the connection is released even when the query raises (old schema, locked db).
        with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)) as con:
            rows = con.execute(
                "SELECT f.AudibleProductId, COALESCE(b.Title, ''), f.Account, f.Kind, "
                "       f.ConsecutiveFailures, f.LastFailedAtUtcTicks, f.RetryAfterUtcTicks, "
                "       COALESCE(f.Reason, '') "
                "FROM DownloadAttemptFailures f "
                "LEFT JOIN Books b ON b.AudibleProductId = f.AudibleProductId "
                "WHERE f.RetryAfterUtcTicks > ? "
                "ORDER BY f.RetryAfterUtcTicks, b.Title",
                (_utc_ticks_now(),),
            ).fetchall()
    except Exception:  # noqa: BLE001 - the page must render regardless
        return []
    return [{"asin": str(a), "title": str(t), "account": str(acc), "kind": int(k),
             "tries": int(n), "failed": int(lf), "retry": int(ra), "reason": str(r)}
            for a, t, acc, k, n, lf, ra, r in rows]


def _utc_ticks_now() -> int:
    """Current time as .NET UTC ticks (100 ns since 0001-01-01), Libation's stored form."""
    return int(time.time() * 10_000_000) + 621_355_968_000_000_000


def _ticks_to_local(ticks: int) -> str:
    seconds = (ticks - 621_355_968_000_000_000) / 10_000_000
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(seconds))
    except (OverflowError, OSError, ValueError):
        return "unknown"


def _in_words(ticks: int) -> str:
    """'in 5 hours' style wait until a .NET tick time; coarse on purpose."""
    wait = (ticks - _utc_ticks_now()) / 10_000_000
    if wait <= 0:
        return "due now"
    if wait < 3600:
        return "in under an hour"
    hours = round(wait / 3600)
    if hours < 48:
        return f"in {hours} hour{'s' if hours != 1 else ''}"
    return f"in {round(hours / 24)} days"


def refused_panel() -> str:
    """List refused titles with why, when Libation will try again, and a per-title retry."""
    titles = refused_titles()
    if not titles:
        return ('<div class=step><h2 style="font-size:1.1rem">Titles Audible refused</h2>'
                '<p class=muted>None waiting. Libation has not recorded any refused titles that '
                'it is currently backing off on.</p></div>')
    status, queued = read_status(), request_pending()
    busy = queued or bool(status and status["state"] == "running")
    out = ['<div class=step><h2 style="font-size:1.1rem">Titles Audible refused</h2>',
           '<p>Libation is waiting before asking Audible about these again, and will retry each '
           'by itself on the date shown. Retry now asks for just that one title, which is much '
           'gentler than Retry refused books; wait for the result before trying another.</p>',
           '<div class=wrap tabindex="0" role="region" aria-label="Titles Audible refused">'
           '<table><caption>Refused titles</caption><thead><tr>'
           '<th scope="col">Title</th><th scope="col">Why</th><th scope="col">Tries</th>'
           '<th scope="col">Last tried</th><th scope="col">Next automatic try</th>'
           '<th scope="col">Action</th></tr></thead><tbody>']
    for item in titles:
        label = item["title"] or item["asin"]
        why = FAILURE_KIND.get(item["kind"], "An earlier failure")
        if item["reason"]:
            why += f" ({item['reason']})"
        disabled = " disabled" if busy else ""
        out.append(
            f'<tr><th scope="row">{html.escape(label)}'
            f'<br><span class=muted>{html.escape(item["asin"])}</span></th>'
            f'<td>{html.escape(why)}</td><td>{item["tries"]}</td>'
            f'<td>{html.escape(_ticks_to_local(item["failed"]))}</td>'
            f'<td>{html.escape(_ticks_to_local(item["retry"]))}'
            f'<br><span class=muted>{html.escape(_in_words(item["retry"]))}</span></td>'
            '<td><form method="post" action="/retry" class=inline>'
            f'<input type="hidden" name="csrf" value="{REAUTH_CSRF}">'
            f'<input type="hidden" name="asin" value="{html.escape(item["asin"])}">'
            f'<button type="submit"{disabled} aria-label="Retry now: {html.escape(label)}">'
            'Retry now</button></form></td></tr>')
    out.append('</tbody></table></div></div>')
    return "".join(out)


def actions_panel() -> str:
    status, queued = read_status(), request_pending()
    busy = queued or bool(status and status["state"] == "running")
    disabled = " disabled" if busy else ""
    out = ['<div class=step><h2 style="font-size:1.1rem">Library actions</h2>',
           '<p>Refresh accounts checks Audible for new purchases. Download pending books '
           'fetches everything not yet downloaded and can take a long time. Libation waits '
           'before re-asking Audible for titles it refused, so those are skipped; Retry refused '
           'books overrides that wait (use it after re-authenticating, not repeatedly). All run '
           'in the sync service, so they never overlap the scheduled sync.</p>']
    for name, (_, label) in ACTIONS.items():
        out.append(
            f'<form method="post" action="/{name}" class=inline>'
            f'<input type="hidden" name="csrf" value="{REAUTH_CSRF}">'
            f'<button type="submit"{disabled}>{html.escape(label)}</button></form>')
    if status and status["state"] == "running":
        out.append(f'<p role="status"><strong>{html.escape(MODE_LABEL.get(status["mode"], status["mode"]))}'
                   f'</strong> running since {html.escape(status["time"])}. '
                   '<a href="/">Refresh status</a></p>')
    elif queued:
        out.append('<p role="status">Requested; waiting for the sync service to pick it up. '
                   '<a href="/">Refresh status</a></p>')
    elif status:
        ok = status["result"] == "ok"
        verdict = "finished" if ok else "reported a problem"
        out.append(f'<p class={"ok" if ok else "err"} role="status">'
                   f'<strong>{html.escape(MODE_LABEL.get(status["mode"], status["mode"]))}</strong> '
                   f'{verdict} at {html.escape(status["time"])}.</p>')
        out.append(output_panel() or '<p class=muted>No output captured yet; the full log is '
                   'in the libation-sync container log.</p>')
    else:
        out.append('<p class=muted>No sync status yet - the sync service writes it after it '
                   'starts.</p>')
    out.append('</div>')
    return "".join(out)


def _edit_account(email: str, locale: str, change) -> str:
    """Apply change(accounts, account) to exactly one saved account; return the backup name.

    Shared by sign-out and removal so both get the same safety: the match must be unique,
    a protected backup is written first, and the file is replaced atomically only if it
    did not change underneath us.
    """
    path = Path(LIBATION_FILES) / "AccountsSettings.json"
    original = path.read_bytes()
    document = json.loads(original.decode("utf-8-sig"))
    accounts = document.get("Accounts") if isinstance(document, dict) else None
    if not isinstance(accounts, list):
        raise ValueError("Unsupported account file; nothing was changed.")
    matches = [account for account in accounts if isinstance(account, dict)
               and str(account.get("AccountId", "")).casefold() == email.casefold()
               and isinstance(account.get("IdentityTokens"), dict)
               and account["IdentityTokens"].get("LocaleName") == locale]
    if len(matches) != 1:
        raise ValueError("The selected account changed or is ambiguous; reload the account list.")
    metadata = path.stat()
    backup = path.with_name(path.name + ".bak-" + time.strftime("%Y-%m-%d-%H%M%S")
                            + "-" + secrets.token_hex(4))
    backup_fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(backup_fd, "wb") as stream:
        os.fchown(stream.fileno(), metadata.st_uid, metadata.st_gid)
        stream.write(original)
        stream.flush()
        os.fsync(stream.fileno())
    change(accounts, matches[0])
    descriptor, temporary = tempfile.mkstemp(prefix=".reauth-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchown(stream.fileno(), metadata.st_uid, metadata.st_gid)
            os.fchmod(stream.fileno(), metadata.st_mode & 0o777)
            stream.write(json.dumps(document, ensure_ascii=True, indent=2).encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        if path.read_bytes() != original:
            raise ValueError("Accounts changed during the edit; nothing was replaced. Retry.")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return backup.name


def sign_out(email: str, locale: str) -> str:
    """Clear one account's saved sign-in (tokens, keys, cookies); keep the account itself."""
    def clear(_accounts: list, account: dict) -> None:
        account["IdentityTokens"] = {
            "LocaleName": locale,
            "ExistingAccessToken": {"TokenValue": "Atna|", "Expires": "0001-01-01T00:00:00"},
            "PrivateKey": None, "AdpToken": None, "RefreshToken": None, "Cookies": [],
        }
    return _edit_account(email, locale, clear)


def remove_account(email: str, locale: str) -> str:
    """Delete one account from Libation's account file. Books already imported are kept."""
    def drop(accounts: list, account: dict) -> None:
        accounts.remove(account)
    return _edit_account(email, locale, drop)


def reap_stale() -> None:
    now = time.time()
    with _lock:
        stale = [(t, s) for t, s in pending.items() if now - s["started"] > SESSION_TTL]
        for token, _ in stale:
            pending.pop(token, None)
    for _, s in stale:
        _kill(s)  # outside the lock: it waitpid()s, which can block briefly


def _kill(session: dict) -> None:
    """SIGKILL the child, reap it (no zombies), and close the pty."""
    try:
        os.kill(session["pid"], signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        os.waitpid(session["pid"], 0)
    except (ChildProcessError, OSError):
        pass
    try:
        os.close(session["fd"])
    except OSError:
        pass


def _reap(pid: int, grace: float = 5.0) -> int | None:
    """Wait up to `grace`s for the child to exit; return its exit code, or None
    if it did not exit cleanly (signalled, vanished, or had to be killed)."""
    deadline = time.time() + grace
    while time.time() < deadline:
        try:
            wpid, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return None
        if wpid == pid:
            return os.WEXITSTATUS(status) if os.WIFEXITED(status) else None
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    except OSError:
        pass
    return None


def start_login(email: str, locale: str) -> tuple[str | None, str]:
    """Spawn login-external under a pty; return (login_url, session_token)."""
    pid, fd = pty.fork()
    if pid == 0:  # child
        os.execv(
            LIBATION_CLI,
            [
                "LibationCli", "login-external",
                "-a", email, "-l", locale,
                "--libationFiles", LIBATION_FILES,
            ],
        )
        os._exit(127)

    buf = b""
    deadline = time.time() + 45
    os.set_blocking(fd, False)
    while time.time() < deadline:
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            time.sleep(0.2)
            continue
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
        m = URL_RE.search(buf)
        if m:
            token = secrets.token_urlsafe(16)
            with _lock:
                pending[token] = {"pid": pid, "fd": fd, "started": time.time(), "email": email}
            return m.group(0).decode(errors="replace").rstrip(), token

    _kill({"pid": pid, "fd": fd})
    return None, buf.decode(errors="replace")[-800:]


def finish_login(token: str, response_url: str) -> tuple[bool, str]:
    with _lock:
        session = pending.pop(token, None)
    if not session:
        return False, "Session expired or unknown - start again."
    pid, fd = session["pid"], session["fd"]
    try:
        os.write(fd, response_url.strip().encode() + b"\n")
    except OSError as exc:
        _kill(session)
        return False, f"Could not send the URL to LibationCli: {exc}"

    buf = b""
    deadline = time.time() + 90
    hit_eof = False
    while time.time() < deadline:
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            time.sleep(0.3)
            continue
        except OSError as exc:
            if exc.errno == errno.EIO:
                hit_eof = True
            break
        if not chunk:
            hit_eof = True  # child closed the pty = it exited
            break
        buf += chunk

    # Success is the child's EXIT STATUS, not a scan of its output for "error" /
    # "fail" (which the old check flipped on benign strings like "0 errors").
    if hit_eof:
        try:
            os.close(fd)
        except OSError:
            pass
        ok = _reap(pid) == 0
    else:
        _kill(session)  # timed out with the child still running
        ok = False
    return ok, buf.decode(errors="replace")[-1500:]


def book_counts() -> dict[str, dict[str, int]]:
    """Per-account {books, downloaded, pending} from Libation's database.

    The accounts table alone can't answer "did that account actually import
    anything?" - which is the question you have right after adding one. Read-only,
    and any failure degrades to an empty dict so the page still renders.
    """
    db = os.environ.get("LIBATION_DB", "/db/LibationContext.db")
    if not os.path.exists(db):
        return {}
    try:
        # Read-only URI + short timeout: never block the page on Libation's writes.
        with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)) as con:
            rows = con.execute(
                "SELECT lb.Account, "
                "       COUNT(*), "
                "       SUM(CASE WHEN u.BookStatus = 1 THEN 1 ELSE 0 END) "
                "FROM LibraryBooks lb "
                "JOIN UserDefinedItem u ON u.BookId = lb.BookId "
                "GROUP BY lb.Account"
            ).fetchall()
    except Exception:  # noqa: BLE001 - the page must render regardless
        return {}
    out: dict[str, dict[str, int]] = {}
    for account, total, done in rows:
        done = int(done or 0)
        out[str(account).strip().lower()] = {
            "books": int(total or 0),
            "downloaded": done,
            "pending": int(total or 0) - done,
        }
    return out


def list_accounts_raw() -> str:
    try:
        res = subprocess.run(
            [LIBATION_CLI, "list-accounts", "--libationFiles", LIBATION_FILES],
            capture_output=True, text=True, timeout=45,
        )
        return (res.stdout or "") + (res.stderr or "")
    except Exception as exc:  # noqa: BLE001 - surface anything to the page
        return f"(could not list accounts: {exc})"


def accounts_table() -> str:
    """Render list-accounts as a real HTML table.

    LibationCli prints a Unicode box-drawing table; dumping that into <pre> wraps
    and looks broken on narrow screens, so parse the │-delimited rows out of it.
    Falls back to a <pre> block if the format ever changes.
    """
    raw = list_accounts_raw()
    rows: list[list[str]] = []
    for line in raw.splitlines():
        if "│" not in line:
            continue
        cells = [c.strip() for c in line.strip().strip("│").split("│")]
        if any(cells):
            rows.append(cells)
    if not rows:
        body = html.escape(raw.strip()) or "No accounts configured yet."
        return f"<p>{body}</p>"

    header, *data = rows
    counts = book_counts()
    # Append the library columns - the accounts table alone can't tell you whether
    # an account actually imported anything.
    original_header = [cell.strip().lower() for cell in header]
    header = header + ["Books", "Downloaded", "Pending", "Actions"]
    width = len(header)
    out = ["<table><caption>Configured Audible accounts</caption><thead><tr>"]
    out += [f'<th scope="col">{html.escape(c)}</th>' for c in header]
    out.append("</tr></thead><tbody>")
    if not data:
        out.append(f'<tr><td colspan="{width}">No accounts configured yet.</td></tr>')
    totals = {"books": 0, "downloaded": 0, "pending": 0}
    for r in data:
        account_fields = dict(zip(original_header, r))
        acct = (r[0] if r else "").strip().lower()
        c = counts.get(acct, {})
        if c:
            for k in totals:
                totals[k] += c.get(k, 0)
        r = r + [str(c.get("books", "-")), str(c.get("downloaded", "-")), str(c.get("pending", "-"))]
        r = (r + [""] * (width - 1))[:width - 1]
        out.append("<tr>")
        for i, cell in enumerate(r):
            if i == 0:
                # The account column identifies the row (WCAG 1.3.1 / H63).
                out.append(f'<th scope="row">{html.escape(cell) or "&mdash;"}</th>')
                continue
            low = cell.lower()
            col = header[i].strip().lower()
            # Highlight the yes/no columns (Scan library, Authenticated) - an
            # unauthenticated account is the thing you actually need to act on.
            if col in {"authenticated", "scan library"} and low in {"yes", "no"}:
                cls = "yes" if low == "yes" else "no"
                out.append(f'<td class="{cls}">{html.escape(cell)}</td>')
            elif col == "authenticated" and low in STALE_SIGNIN:
                # Libation's own wording for an obsolete Audible registration (it makes
                # Audible refuse licences); flag it like an unauthenticated account.
                out.append(f'<td class="no">{html.escape(cell)} - sign in again</td>')
            elif col == "pending" and cell.isdigit() and int(cell) > 0:
                out.append(f'<td class="no">{html.escape(cell)}</td>')
            elif col == "downloaded" and cell.isdigit() and int(cell) > 0:
                out.append(f'<td class="yes">{html.escape(cell)}</td>')
            else:
                out.append(f"<td>{html.escape(cell) or '&mdash;'}</td>")
        email = account_fields.get("account id", "")
        locale = account_fields.get("locale", "")
        authenticated = account_fields.get("authenticated", "").lower()
        cell = []
        if email and locale and authenticated in {"yes", "no"} | STALE_SIGNIN:
            cell.append(
                '<form class=inline method="post" action="/reauth-confirm">'
                f'<input type="hidden" name="email" value="{html.escape(email)}">'
                f'<input type="hidden" name="locale" value="{html.escape(locale)}">'
                '<button type="submit" '
                f'aria-label="Re-authenticate {html.escape(email)} ({html.escape(locale)})">'
                'Re-authenticate</button></form>'
            )
        else:
            cell.append('Already signed in' if authenticated == "yes" else 'Unavailable')
        if email and locale:
            # Removal is offered for every account, including ones whose sign-in state the
            # table cannot parse - that is exactly when you need a way to start over.
            cell.append(
                '<form class=inline method="post" action="/remove-confirm">'
                f'<input type="hidden" name="email" value="{html.escape(email)}">'
                f'<input type="hidden" name="locale" value="{html.escape(locale)}">'
                '<button type="submit" '
                f'aria-label="Remove {html.escape(email)} ({html.escape(locale)})">'
                'Remove</button></form>'
            )
        out.append("<td>" + " ".join(cell) + "</td></tr>")
    if len(data) > 1 and totals["books"]:
        out.append(f'<tr><td colspan="{width - 4}"><strong>Total</strong></td>'
                   f'<td><strong>{totals["books"]}</strong></td>'
                   f'<td><strong>{totals["downloaded"]}</strong></td>'
                   f'<td><strong>{totals["pending"]}</strong></td><td></td></tr>')
    out.append("</tbody></table>")
    if not counts:
        out.append('<p class=muted>(library counts unavailable - '
                   'database not readable yet)</p>')
    return "".join(out)


PAGE = """<!doctype html>
<html lang="en-GB">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Libation - Audible account sign-in</title>
<style>
 /* Colours are AAA (7:1) on every background they sit on, in both themes. Backgrounds are set
    explicitly (not inherited from the browser) so contrast tools can resolve them. */
 body{{font-family:system-ui,sans-serif;max-width:64rem;margin:2rem auto;padding:0 1rem;line-height:1.5;
      background:#fff;color:#1b1b1b}}
 a:focus-visible,button:focus-visible,input:focus-visible,textarea:focus-visible,
 summary:focus-visible,[tabindex]:focus-visible{{outline:3px solid #1642a8;outline-offset:2px}}
 h1{{font-size:1.4rem}} label{{display:block;margin:.75rem 0 .25rem;font-weight:600}}
 /* Border contrast: #767676 clears 3:1 on white / #8b8f96 clears 3:1 on the dark
    input background (WCAG 1.4.11 Non-text Contrast). */
 input,textarea{{box-sizing:border-box;width:100%;padding:.5rem;font:inherit;border:1px solid #767676;border-radius:6px}}
 button{{min-height:44px;margin-top:1rem;padding:.6rem 1.1rem;font:inherit;border:0;border-radius:6px;
        background:#1a4fb8;color:#fff;cursor:pointer}}
 pre{{background:#f4f4f4;color:#1b1b1b;padding:.75rem;border-radius:6px;overflow:auto;white-space:pre-wrap}}
 pre.output{{max-height:20rem;font-size:.85rem}}
 summary{{cursor:pointer;padding:.7rem 0;font-weight:600}}
 table{{width:100%;border-collapse:collapse;margin-top:.5rem;font-size:.95rem}}
 caption{{text-align:left;font-weight:600;padding:.25rem 0}}
 th,td{{text-align:left;padding:.45rem .6rem;border-bottom:1px solid #e0e0e0;background:#fff}}
 th{{font-weight:600;background:#f4f4f4}}
 td.yes{{color:#0b5a26;font-weight:600}} td.no{{color:#9c1f18;font-weight:600}}
 .wrap{{overflow-x:auto;background:#fff}} form.inline{{display:inline-block;margin-right:.75rem}}
 button:disabled{{opacity:.6;cursor:not-allowed}}
 .step{{border:1px solid #ddd;border-radius:8px;padding:1rem;margin:1rem 0}}
 a{{color:#1642a8}}
 .ok{{color:#0b5a26}} .err{{color:#9c1f18}}
 /* Muted helper text: #4a4a4a is 7:1 or better on white and on the #f4f4f4 header cells. */
 .muted{{color:#4a4a4a;font-size:.9rem}}
 a.big{{display:inline-block;margin:.5rem 0;font-size:1.05rem;word-break:break-all}}
 @media (prefers-color-scheme:dark){{
   body{{background:#16181c;color:#e6e6e6}} pre{{background:#23262b;color:#e6e6e6}}
   input,textarea{{background:#23262b;color:#e6e6e6;border-color:#8b8f96}}
   .step{{border-color:#39383d}}
   button{{background:#8ab4f8;color:#0b1220}}
   a:focus-visible,button:focus-visible,input:focus-visible,textarea:focus-visible,
   summary:focus-visible,[tabindex]:focus-visible{{outline-color:#8ab4f8}}
   .wrap{{background:#16181c}}
   th,td{{background:#16181c}} th{{background:#23262b}} th,td{{border-bottom-color:#39383d}}
   td.yes{{color:#6dd58c}} td.no{{color:#f5a39b}}
   a{{color:#9dbff9}} .ok{{color:#6dd58c}} .err{{color:#f5a39b}}
   .muted{{color:#b9bdc4}}
 }}
</style>
</head>
<body>
<main>
<h1>Libation - manage Audible sign-ins</h1>
{body}
{actions}
{refused}
<div class=step>
<h2 style="font-size:1.1rem">Configured accounts</h2>
<p>Re-authenticate signs the selected account out of Libation, then starts a fresh Amazon
sign-in. Its email and marketplace are filled in automatically. Existing books are kept.</p>
<p class=muted>Authenticated reflects saved credentials, not a live Amazon check.</p>
<div class=wrap tabindex="0" role="region" aria-label="Configured Audible accounts">{accounts}</div>
</div>
</main>
</body>
</html>
"""

STEP1 = """<div class=step>
<form method=post action=/start>
<label for=email>Audible / Amazon email</label>
<input id=email name=email type=email required autocomplete="email" inputmode="email"
 placeholder="someone@example.com">
<label for=locale>Marketplace</label>
<input id=locale name=locale value=uk required autocomplete="off">
<button type=submit>Get sign-in link</button>
</form>
<p class=muted>Repeat once per family account. You sign in on
Amazon's own page - this helper never sees your password.</p>
</div>"""


def step2(url: str, token: str) -> str:
    return f"""<div class=step>
<ol>
<li>Open this link, sign in to Amazon/Audible, and complete any 2FA:<br>
<a class=big href="{html.escape(url)}" target=_blank rel="noopener">{html.escape(url[:110])}...</a></li>
<li>You will land on a page that may look like an error - that is expected.
Copy the <em>whole URL from your browser's address bar</em> and paste it below:
<form method=post action=/finish>
<input type=hidden name=token value="{html.escape(token)}">
<label for=response>Final URL after signing in</label>
<textarea id=response name=response rows=4 required
 placeholder="https://www.amazon.co.uk/ap/maplanding?openid...."></textarea>
<button type=submit>Finish sign-in</button>
</form></li>
</ol>
</div>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "libation-login/1.0"

    def _send(self, body: str, code: int = 200) -> None:
        raw = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _page(self, body: str, code: int = 200) -> None:
        self._send(PAGE.format(body=body, accounts=accounts_table(), actions=actions_panel(),
                               refused=refused_panel()), code)

    def _content_length(self) -> int:
        """Declared body length, or -1 if it is malformed or over MAX_BODY."""
        raw = self.headers.get("Content-Length")
        if raw is None:
            return 0
        try:
            length = int(raw)
        except ValueError:
            return -1
        return length if 0 <= length <= MAX_BODY else -1

    def _form(self, length: int) -> dict[str, str]:
        data = self.rfile.read(length).decode(errors="replace")
        return {k: v[0] for k, v in parse_qs(data).items()}

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        reap_stale()
        if self.path.startswith("/healthz"):
            self._send("ok")
            return
        self._page(STEP1)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        reap_stale()
        length = self._content_length()
        if length < 0:
            # Oversized/malformed body: reject without reading it, and close the
            # connection so the unread bytes can't be parsed as a second request.
            self.close_connection = True
            self._page("<p class=err role=alert>Request too large or malformed.</p>" + STEP1, 413)
            return
        form = self._form(length)
        if self.path in {"/scan", "/liberate", "/force"}:
            if not secrets.compare_digest(form.get("csrf", "").encode(), REAUTH_CSRF.encode()):
                self._page('<p class=err role=alert>Reload the page and try again.</p>' + STEP1, 403)
                return
            with _lock:
                signing_in = bool(pending)
            problem = ("A sign-in is in progress; finish it first." if signing_in
                       else request_sync(self.path[1:]))
            if problem:
                self._page(f'<p class=err role=alert>{html.escape(problem)}</p>' + STEP1, 409)
                return
            self.send_response(303)  # Post/Redirect/Get: a reload must not queue it twice
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/retry":
            if not secrets.compare_digest(form.get("csrf", "").encode(), REAUTH_CSRF.encode()):
                self._page('<p class=err role=alert>Reload the page and try again.</p>' + STEP1, 403)
                return
            asin = form.get("asin", "").strip()
            with _lock:
                signing_in = bool(pending)
            if signing_in:
                problem = "A sign-in is in progress; finish it first."
            elif asin not in {item["asin"] for item in refused_titles()}:
                # Only titles Libation is actually backing off on; the list may have moved on.
                problem = "That title is no longer waiting. Reload the page."
            else:
                problem = request_sync("retry", asin)
            if problem:
                self._page(f'<p class=err role=alert>{html.escape(problem)}</p>' + STEP1, 409)
                return
            self.send_response(303)  # Post/Redirect/Get: a reload must not queue it twice
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/reauth-confirm":
            email = form.get("email", "").strip()
            locale = form.get("locale", "").strip()
            self._page(
                '<div class=step><h2>Sign out and re-authenticate?</h2>'
                f'<p>Account: {html.escape(email)} ({html.escape(locale)}).</p>'
                '<p>This clears its saved Libation sign-in, not your Amazon browser session or '
                'other devices. Cancelled or failed sign-in leaves it signed out; you can retry. '
                'Books, account settings and other accounts are kept. A protected recovery copy '
                'is saved in the config directory before any change.</p>'
                '<form method="post" action="/reauth">'
                f'<input type="hidden" name="csrf" value="{REAUTH_CSRF}">'
                f'<input type="hidden" name="email" value="{html.escape(email)}">'
                f'<input type="hidden" name="locale" value="{html.escape(locale)}">'
                '<button type="submit">Sign out and continue</button></form>'
                '<p><a href="/">Cancel without changes</a></p></div>')
        elif self.path == "/remove-confirm":
            email = form.get("email", "").strip()
            locale = form.get("locale", "").strip()
            self._page(
                '<div class=step><h2>Remove this account?</h2>'
                f'<p>Account: {html.escape(email)} ({html.escape(locale)}).</p>'
                '<p>This deletes the account and its saved sign-in from Libation. Books already '
                'in the library, and the audiobook files, are kept. It does not touch your '
                'Amazon account or its registered devices. To use the account again, sign in '
                'again from the form below. A protected recovery copy of the account file is '
                'saved in the config directory first.</p>'
                '<form method="post" action="/remove">'
                f'<input type="hidden" name="csrf" value="{REAUTH_CSRF}">'
                f'<input type="hidden" name="email" value="{html.escape(email)}">'
                f'<input type="hidden" name="locale" value="{html.escape(locale)}">'
                '<button type="submit">Remove account</button></form>'
                '<p><a href="/">Cancel without changes</a></p></div>')
        elif self.path == "/remove":
            if not secrets.compare_digest(form.get("csrf", "").encode(), REAUTH_CSRF.encode()):
                self._page('<p class=err role=alert>Reload the page and try again.</p>' + STEP1, 403)
                return
            email = form.get("email", "").strip()
            locale = form.get("locale", "").strip()
            with _start_lock:
                with _lock:
                    signing_in = bool(pending)
                status = read_status()
                if signing_in:
                    problem = "A sign-in is in progress; finish it first."
                elif request_pending() or (status and status["state"] == "running"):
                    # The sync loop reads the account file; do not pull it out from under a run.
                    problem = "The sync service is busy; wait for it to finish, then try again."
                else:
                    problem = None
                    try:
                        remove_account(email, locale)
                    except (OSError, ValueError):
                        problem = ("Could not safely remove this account. Reload the account list "
                                   "and check config permissions.")
            if problem:
                self._page(f'<p class=err role=alert>{html.escape(problem)}</p>' + STEP1, 409)
                return
            self.send_response(303)  # Post/Redirect/Get: a reload must not repeat the removal
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path in {"/start", "/reauth"}:
            email = (form.get("email") or "").strip()
            locale = (form.get("locale") or "uk").strip()
            if not email:
                # role=alert announces it; id ties it to the email input's
                # aria-describedby (WCAG 3.3.1 / 4.1.2).
                self._page('<p class=err role=alert id=email-err>Email is required.</p>' + STEP1, 400)
                return
            if self.path == "/reauth" and not secrets.compare_digest(
                    form.get("csrf", "").encode(), REAUTH_CSRF.encode()):
                self._page('<p class=err role=alert>Reload the page and try again.</p>' + STEP1, 403)
                return
            with _start_lock:
                with _lock:
                    busy = bool(pending)
                if busy:
                    self._page('<p class=err role=alert>A sign-in is already in progress. '
                               'Finish it or wait 15 minutes before starting another.</p>' + STEP1, 409)
                    return
                if self.path == "/reauth":
                    try:
                        sign_out(email, locale)
                    except (OSError, ValueError):
                        self._page('<p class=err role=alert>Could not safely sign out this account. '
                                   'Reload the account list and check config permissions.</p>' + STEP1, 409)
                        return
                url, token_or_err = start_login(email, locale)
            if not url:
                self._page(
                    "<p class=err>Could not get a sign-in link.</p><pre>"
                    + "Retry sign-in. If this follows sign-out, the account remains signed out."
                    + "</pre>" + STEP1, 500)
                return
            self._page(step2(url, token_or_err))
        elif self.path.startswith("/finish"):
            with _start_lock:
                ok, _ = finish_login(form.get("token", ""), form.get("response", ""))
            cls = "ok" if ok else "err"
            msg = "Account sign-in saved." if ok else "Sign-in did not complete."
            self._page(
                f'<p class={cls} role="status"><strong>{msg}</strong></p>' + STEP1)
        else:
            self._page(STEP1, 404)

    def log_message(self, fmt: str, *args) -> None:  # quieter, still useful
        print("[login-web] " + fmt % args, flush=True)


if __name__ == "__main__":
    print(f"[login-web] serving on {BIND_ADDRESS}:{PORT}, libationFiles={LIBATION_FILES}", flush=True)
    ThreadingHTTPServer((BIND_ADDRESS, PORT), Handler).serve_forever()
