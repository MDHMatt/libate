"""Behavioural tests for headless/login-web.py and headless/sync-loop.sh.

Stdlib only, no Docker, no Audible: LibationCli is replaced by a tiny fake. What this CANNOT
cover (and stays a live/manual check): the real LibationCli, the pty browser sign-in flow and a
real Audible account. Run with:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import re
import runpy
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

HEADLESS = Path(__file__).resolve().parent.parent / "headless"
DOTNET_EPOCH_TICKS = 621_355_968_000_000_000
HOUR_TICKS = 3600 * 10_000_000

ACCOUNTS_TABLE = (
    "│ Account ID │ Locale │ Authenticated │ Scan library │\n"
    "│ ok@example.com │ uk │ yes │ yes │\n"
    "│ old@example.com │ uk │ legacy │ yes │\n"
    "│ fresh@example.com │ uk │ re-login needed │ yes │\n"
    "│ odd@example.com │ uk │ mystery │ yes │\n"
)


def _fake_libation_cli(root: Path) -> str:
    """A LibationCli stand-in that prints a fixed accounts table for `list-accounts`."""
    script = root / "fakecli.py"
    script.write_text(
        "import sys\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        "if sys.argv[1] == 'list-accounts':\n"
        f"    sys.stdout.write({ACCOUNTS_TABLE!r})\n",
        encoding="utf-8")
    if os.name == "nt":
        launcher = root / "LibationCli.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        launcher = root / "LibationCli"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
    return str(launcher)


def _make_library_db(path: Path) -> None:
    now = int(time.time() * 10_000_000) + DOTNET_EPOCH_TICKS
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE Books (BookId INTEGER PRIMARY KEY, AudibleProductId TEXT, Title TEXT);"
        "CREATE TABLE DownloadAttemptFailures (DownloadAttemptFailureId INTEGER PRIMARY KEY, "
        "AudibleProductId TEXT, Account TEXT, Kind INTEGER, ConsecutiveFailures INTEGER, "
        "LastFailedAtUtcTicks INTEGER, RetryAfterUtcTicks INTEGER, Reason TEXT);")
    con.execute("INSERT INTO Books VALUES (1,'B000AAAAA1','Dog <b>Training</b> Revolution')")
    con.execute("INSERT INTO Books VALUES (2,'B000AAAAA2','Second Book')")
    con.execute("INSERT INTO DownloadAttemptFailures VALUES (1,'B000AAAAA1','a@x.com',0,3,?,?,'not owned')",
                (now - HOUR_TICKS, now + 48 * HOUR_TICKS))
    con.execute("INSERT INTO DownloadAttemptFailures VALUES (2,'B000AAAAA2','a@x.com',2,1,?,?,NULL)",
                (now - HOUR_TICKS, now + 2 * HOUR_TICKS))
    # Back-off already elapsed: must not be listed.
    con.execute("INSERT INTO DownloadAttemptFailures VALUES (3,'B000AAAAA3','a@x.com',1,1,?,?,NULL)",
                (now - 5 * HOUR_TICKS, now - HOUR_TICKS))
    con.commit()
    con.close()


class LoginWebTest(unittest.TestCase):
    """Loads a fresh copy of login-web.py per test and serves it on an ephemeral port."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="libate-test-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.cfg = self.root / "cfg"
        self.cfg.mkdir()
        self.db = self.root / "LibationContext.db"
        _make_library_db(self.db)
        self.accounts = {"Accounts": [
            {"AccountId": email, "IdentityTokens": {"LocaleName": "uk", "RefreshToken": "secret"}}
            for email in ("ok@example.com", "old@example.com")]}
        (self.cfg / "AccountsSettings.json").write_text(json.dumps(self.accounts), encoding="utf-8")

        env = {"LIBATION_CLI": _fake_libation_cli(self.root), "LIBATION_FILES": str(self.cfg),
               "LIBATION_DB": str(self.db)}
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        saved_modules = {k: sys.modules.get(k) for k in ("pty",)}
        saved_os = (getattr(os, "fchown", None), getattr(os, "fchmod", None))
        if os.name == "nt":  # POSIX-only pieces; the code under test never calls them in these tests
            sys.modules.setdefault("pty", types.ModuleType("pty"))
            os.fchown = os.fchmod = lambda *a, **k: None
        saved_run = subprocess.run
        if os.name == "nt":  # fake CLI emits UTF-8; Windows would decode it as cp1252
            subprocess.run = lambda *a, **k: saved_run(*a, **{**k, "encoding": "utf-8"})

        def restore() -> None:
            subprocess.run = saved_run
            for key, value in saved.items():
                os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
            if os.name == "nt":
                if saved_modules["pty"] is None:
                    sys.modules.pop("pty", None)
                os.fchown, os.fchmod = saved_os
        self.addCleanup(restore)

        self.mod = runpy.run_path(str(HEADLESS / "login-web.py"), run_name="login_web_under_test")
        self.mod["Handler"].log_message = lambda *args, **kwargs: None  # keep test output readable
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.mod["Handler"])
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.request_file = Path(self.mod["REQUEST_PATH"])

    # -- helpers ---------------------------------------------------------------------
    def page(self) -> str:
        return urllib.request.urlopen(self.base + "/", timeout=10).read().decode()

    def csrf(self) -> str:
        return re.search(r'name="csrf" value="([^"]+)"', self.page()).group(1)

    def post(self, path: str, data: dict[str, str]) -> tuple[int, str]:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):  # noqa: D102
                return None
        request = urllib.request.Request(self.base + path, urllib.parse.urlencode(data).encode(), method="POST")
        try:
            response = urllib.request.build_opener(NoRedirect).open(request, timeout=10)
            return response.status, response.read().decode()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.read().decode()

    def row(self, page: str, who: str) -> str:
        return re.search(rf'<tr><th scope="row">{re.escape(who)}</th>.*?</tr>', page, re.S).group(0)


class AccountsTableTest(LoginWebTest):
    def test_stale_sign_ins_are_flagged_and_can_reauthenticate(self) -> None:
        page = self.page()
        for who in ("ok@example.com", "old@example.com", "fresh@example.com"):
            self.assertIn('action="/reauth-confirm"', self.row(page, who), who)
        self.assertNotIn("sign in again", self.row(page, "ok@example.com"))
        self.assertIn('class="no">legacy - sign in again', self.row(page, "old@example.com"))
        self.assertIn('class="no">re-login needed - sign in again', self.row(page, "fresh@example.com"))

    def test_unknown_status_gets_remove_but_not_reauth(self) -> None:
        row = self.row(self.page(), "odd@example.com")
        self.assertIn('action="/remove-confirm"', row)
        self.assertNotIn('action="/reauth-confirm"', row)


class RemoveAccountTest(LoginWebTest):
    def form(self, email: str = "old@example.com") -> dict[str, str]:
        return {"csrf": self.csrf(), "email": email, "locale": "uk"}

    def test_remove_deletes_only_that_account_and_writes_a_backup(self) -> None:
        status, _ = self.post("/remove", self.form())
        self.assertEqual(status, 303)
        remaining = json.loads((self.cfg / "AccountsSettings.json").read_text(encoding="utf-8"))["Accounts"]
        self.assertEqual([a["AccountId"] for a in remaining], ["ok@example.com"])
        backups = list(self.cfg.glob("AccountsSettings.json.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(len(json.loads(backups[0].read_text(encoding="utf-8"))["Accounts"]), 2)

    def test_remove_needs_the_csrf_token(self) -> None:
        status, _ = self.post("/remove", {**self.form(), "csrf": "wrong"})
        self.assertEqual(status, 403)
        self.assertEqual(len(json.loads((self.cfg / "AccountsSettings.json").read_text())["Accounts"]), 2)

    def test_remove_is_refused_while_a_request_is_queued(self) -> None:
        self.request_file.write_text("scan\n")
        status, _ = self.post("/remove", self.form())
        self.assertEqual(status, 409)
        self.assertEqual(len(json.loads((self.cfg / "AccountsSettings.json").read_text())["Accounts"]), 2)

    def test_remove_of_an_unknown_account_changes_nothing(self) -> None:
        status, _ = self.post("/remove", self.form("nobody@example.com"))
        self.assertEqual(status, 409)
        self.assertEqual(len(json.loads((self.cfg / "AccountsSettings.json").read_text())["Accounts"]), 2)


class RefusedTitlesTest(LoginWebTest):
    def test_panel_lists_live_refusals_soonest_first_and_hides_expired(self) -> None:
        page = self.page()
        self.assertIn("Titles Audible refused", page)
        self.assertIn("B000AAAAA1", page)
        self.assertIn("B000AAAAA2", page)
        self.assertNotIn("B000AAAAA3", page)
        self.assertLess(page.index("B000AAAAA2"), page.index("B000AAAAA1"))
        self.assertIn("Audible denied a download licence (not owned)", page)
        self.assertIn("Possible Audible outage or throttling", page)

    def test_titles_are_html_escaped(self) -> None:
        page = self.page()
        self.assertIn("Dog &lt;b&gt;Training&lt;/b&gt; Revolution", page)
        self.assertNotIn("<b>Training</b>", page)

    def test_missing_database_still_renders(self) -> None:
        self.db.unlink()
        self.assertIn("None waiting", self.page())

    def test_retry_queues_exactly_retry_asin(self) -> None:
        status, _ = self.post("/retry", {"asin": "B000AAAAA1", "csrf": self.csrf()})
        self.assertEqual(status, 303)
        self.assertEqual(self.request_file.read_text(), "retry:B000AAAAA1\n")

    def test_retry_rejects_bad_csrf_unlisted_and_malformed_ids(self) -> None:
        token = self.csrf()
        for data, expected in (
            ({"asin": "B000AAAAA1", "csrf": "wrong"}, 403),
            ({"asin": "B000AAAAA3", "csrf": token}, 409),  # back-off already elapsed
            ({"asin": "x; rm -rf /", "csrf": token}, 409),
        ):
            status, _ = self.post("/retry", data)
            self.assertEqual(status, expected, data)
            self.assertFalse(self.request_file.exists(), data)

    def test_retry_cooldown_and_one_request_at_a_time(self) -> None:
        token = self.csrf()
        self.assertEqual(self.post("/retry", {"asin": "B000AAAAA1", "csrf": token})[0], 303)
        status, body = self.post("/retry", {"asin": "B000AAAAA2", "csrf": token})
        self.assertEqual(status, 409)
        self.assertIn("already waiting", body)
        self.request_file.unlink()
        status, body = self.post("/retry", {"asin": "B000AAAAA1", "csrf": token})
        self.assertEqual(status, 409)
        self.assertIn("retried recently", body)
        self.assertEqual(self.post("/retry", {"asin": "B000AAAAA2", "csrf": token})[0], 303)

    def test_time_until_retry_is_shown_in_words(self) -> None:
        page = self.page()
        self.assertIn("in 2 hours", page)  # B000AAAAA2, backed off for 2 h
        self.assertIn("in 2 days", page)  # B000AAAAA1, backed off for 48 h


class LastOutputTest(LoginWebTest):
    """The page shows the tail of the last run, treating the file as untrusted text."""

    def set_status(self, state: str = "idle") -> None:
        Path(self.mod["STATUS_PATH"]).write_text(f"{state}|full|2026-12-02 10:00:00|ok\n", encoding="utf-8")

    def test_output_is_shown_escaped_and_stripped_of_terminal_codes(self) -> None:
        self.set_status()
        Path(self.mod["LAST_OUTPUT_PATH"]).write_bytes(
            b"Pacing: at most 5 new books per run\r\n\x1b[2K\x1b[31mDownloaded <script>alert(1)</script>\x1b[0m\x07\n")
        page = self.page()
        self.assertIn("Output from the last run", page)
        self.assertIn("Pacing: at most 5 new books per run", page)
        self.assertIn("Downloaded &lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<script>alert", page)
        for junk in ("\x1b", "\x07", "[31m", "[2K"):
            self.assertNotIn(junk, page)

    def test_missing_output_falls_back_to_a_pointer_to_the_log(self) -> None:
        self.set_status()
        page = self.page()
        self.assertNotIn("Output from the last run", page)
        self.assertIn("No output captured yet", page)

    def test_oversized_output_is_capped(self) -> None:
        self.set_status()
        Path(self.mod["LAST_OUTPUT_PATH"]).write_text("x" * 50_000 + "END", encoding="utf-8")
        page = self.page()
        self.assertLess(len(page), 40_000)
        self.assertNotIn("END", page)  # only the first LAST_OUTPUT_MAX bytes are read


class DatabaseHandlesTest(LoginWebTest):
    """Both read-only database helpers release their connection, even when the query fails."""

    def spy_connections(self) -> list[dict]:
        sqlite3_module = self.mod["sqlite3"]
        real_connect = sqlite3_module.connect
        seen: list[dict] = []

        class Spy:
            def __init__(self, con) -> None:
                self.con, self.closed = con, False

            def execute(self, *args):
                return self.con.execute(*args)

            def close(self) -> None:
                self.closed = True
                self.con.close()

        def connect(*args, **kwargs):
            spy = Spy(real_connect(*args, **kwargs))
            seen.append(spy)
            return spy

        patcher = unittest.mock.patch.object(sqlite3_module, "connect", connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def test_connections_are_closed_on_success_and_on_error(self) -> None:
        seen = self.spy_connections()
        self.assertTrue(self.mod["refused_titles"]())  # success path: the fixture has failures
        self.assertEqual(self.mod["book_counts"](), {})  # error path: no LibraryBooks table
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(spy.closed for spy in seen))


@unittest.skipUnless(shutil.which("bash") and os.name != "nt", "needs a POSIX bash")
class SyncLoopTest(unittest.TestCase):
    """Runs the real sync-loop.sh with a fake LibationCli on PATH and records its arguments."""

    def run_loop(self, requests: list[str], extra_env: dict[str, str] | None = None) -> list[str]:
        root = self.root = Path(tempfile.mkdtemp(prefix="libate-loop-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "bin").mkdir()
        (root / "cfg").mkdir()
        (root / "internal").mkdir()
        log = root / "calls.log"
        cli = root / "bin" / "LibationCli"
        # Records its arguments, prints a line (what the page shows), and can be told to fail.
        cli.write_text(f'#!/bin/bash\necho "$*" >> "{log}"\necho "fake LibationCli ran: $*"\n'
                       '[ "${FAKE_FAIL:-}" = "$1" ] && exit 3\nexit 0\n')
        cli.chmod(0o755)
        env = {**os.environ, "PATH": f"{root / 'bin'}:{os.environ['PATH']}", "SYNC_INTERVAL": "60",
               "LIBATION_CONFIG_DIR": str(root / "cfg"), "LIBATION_CONFIG_INTERNAL": str(root / "internal"),
               **(extra_env or {})}
        # Own process group, so stopping the loop also stops its `sleep` child; and wait() so
        # nothing is left running (or warned about) when the test ends.
        loop = subprocess.Popen(["bash", str(HEADLESS / "sync-loop.sh")], env=env, start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def stop_loop() -> None:
            if loop.poll() is None:
                os.killpg(loop.pid, signal.SIGKILL)
            loop.wait()
        self.addCleanup(stop_loop)
        self.wait_for(log, lambda text: "liberate" in text, settle=1.0)  # initial cycle done and published
        for request in requests:
            before = log.read_text().count("\n")
            (root / "cfg" / ".sync-request").write_text(request + "\n")
            self.wait_for(log, lambda text, n=before: text.count("\n") > n, settle=1.5)
        stop_loop()
        return log.read_text().splitlines()

    @staticmethod
    def wait_for(log: Path, condition, settle: float = 0.0) -> None:
        deadline = time.time() + 20
        while time.time() < deadline:
            if log.exists() and condition(log.read_text()):
                time.sleep(settle)
                return
            time.sleep(0.2)
        raise AssertionError("sync loop did not act in time")

    def test_retry_runs_liberate_for_one_asin_without_scanning(self) -> None:
        calls = self.run_loop(["retry:B000AAAAA1"])
        tail = calls[calls.index("liberate") + 1:]  # after the initial full cycle
        self.assertIn("liberate B000AAAAA1", tail)
        self.assertNotIn("scan", tail)

    def test_malformed_retry_is_never_passed_to_the_cli(self) -> None:
        calls = self.run_loop(["retry:b000;rm -rf"])
        self.assertFalse([c for c in calls if "rm" in c or "b000" in c], calls)

    def test_force_runs_liberate_force(self) -> None:
        self.assertIn("liberate --force", self.run_loop(["force"]))

    def wait_for_text(self, name: str, needle: str) -> str:
        """Wait until a file the loop publishes in cfg/ contains `needle`; return its text."""
        path = self.root / "cfg" / name
        deadline = time.time() + 20
        while time.time() < deadline:
            if path.exists() and needle in path.read_text():
                return path.read_text()
            time.sleep(0.2)
        raise AssertionError(f"{name} never contained {needle!r}")

    def test_last_output_is_published_for_the_page(self) -> None:
        self.run_loop([])
        text = self.wait_for_text(".sync-last-output", "fake LibationCli ran: liberate")
        self.assertIn("fake LibationCli ran: scan", text)
        self.assertNotIn("Pacing", text)  # no cap configured

    def test_a_failing_liberate_is_reported_as_failed_not_hidden_by_tee(self) -> None:
        self.run_loop([], {"FAKE_FAIL": "liberate"})
        status = self.wait_for_text(".sync-status", "|failed")
        self.assertTrue(status.startswith("idle|full|"), status)

    def test_limit_books_paces_bulk_runs(self) -> None:
        calls = self.run_loop(["force"], {"LIBERATE_LIMIT_BOOKS": "7"})
        self.assertIn("liberate --limit-books 7", calls)  # the initial full cycle
        self.assertIn("liberate --force --limit-books 7", calls)
        self.assertIn("Pacing: at most 7 new books per run",
                      self.wait_for_text(".sync-last-output", "Pacing"))

    def test_limit_books_is_not_added_to_a_single_title_retry(self) -> None:
        calls = self.run_loop(["retry:B000AAAAA1"], {"LIBERATE_LIMIT_BOOKS": "7"})
        self.assertIn("liberate B000AAAAA1", calls)  # exactly, with no cap added

    def test_an_invalid_limit_is_ignored_and_never_reaches_the_cli(self) -> None:
        for value in ("0", "7;pwned", "-3", "12345", "abc"):
            with self.subTest(value=value):
                calls = self.run_loop([], {"LIBERATE_LIMIT_BOOKS": value})
                self.assertFalse([c for c in calls if "limit" in c or "pwned" in c], calls)

    DAILY = {"LIBERATE_DAILY_LIMIT": "PlusOnly", "LIBERATE_DAILY_QUANTITY": "50"}
    DAILY_ARGS = ("-o DailyDownloadLimit=PlusOnly -o DailyDownloadLimitQuantity=50 "
                  "-o DailyDownloadLimitUnit=Books")

    def test_daily_limit_is_passed_as_overrides_to_bulk_runs(self) -> None:
        calls = self.run_loop(["force"], dict(self.DAILY))
        self.assertIn(f"liberate {self.DAILY_ARGS}", calls)  # the initial full cycle
        self.assertIn(f"liberate --force {self.DAILY_ARGS}", calls)
        note = self.wait_for_text(".sync-last-output", "Daily limit")
        self.assertIn("PlusOnly 50 Books in any 24 hours", note)

    def test_daily_limit_accepts_all_books_and_size_units(self) -> None:
        env = {"LIBERATE_DAILY_LIMIT": "AllBooks", "LIBERATE_DAILY_QUANTITY": "2", "LIBERATE_DAILY_UNIT": "GB"}
        calls = self.run_loop([], env)
        self.assertIn("liberate -o DailyDownloadLimit=AllBooks -o DailyDownloadLimitQuantity=2 "
                      "-o DailyDownloadLimitUnit=GB", calls)

    def test_daily_limit_combines_with_the_per_run_cap_and_shows_both_notes(self) -> None:
        calls = self.run_loop([], {**self.DAILY, "LIBERATE_LIMIT_BOOKS": "7"})
        self.assertIn(f"liberate --limit-books 7 {self.DAILY_ARGS}", calls)
        text = self.wait_for_text(".sync-last-output", "Daily limit")
        self.assertIn("Pacing: at most 7", text)

    def test_daily_limit_is_not_added_to_a_single_title_retry(self) -> None:
        calls = self.run_loop(["retry:B000AAAAA1"], dict(self.DAILY))
        self.assertIn("liberate B000AAAAA1", calls)  # exactly, with nothing added

    def test_no_limit_or_unset_adds_nothing(self) -> None:
        for env in ({}, {"LIBERATE_DAILY_LIMIT": "NoLimit", "LIBERATE_DAILY_QUANTITY": "5"}):
            with self.subTest(env=env):
                calls = self.run_loop([], env)
                self.assertFalse([c for c in calls if "-o " in c or "Daily" in c], calls)

    def test_an_invalid_daily_limit_is_ignored_and_never_reaches_the_cli(self) -> None:
        bad = [
            {"LIBERATE_DAILY_LIMIT": "Everything", "LIBERATE_DAILY_QUANTITY": "5"},
            {"LIBERATE_DAILY_LIMIT": "PlusOnly;pwned", "LIBERATE_DAILY_QUANTITY": "5"},
            {"LIBERATE_DAILY_LIMIT": "PlusOnly"},  # quantity missing
            {"LIBERATE_DAILY_LIMIT": "PlusOnly", "LIBERATE_DAILY_QUANTITY": "0"},
            {"LIBERATE_DAILY_LIMIT": "PlusOnly", "LIBERATE_DAILY_QUANTITY": "5 -o X=1"},
            {"LIBERATE_DAILY_LIMIT": "PlusOnly", "LIBERATE_DAILY_QUANTITY": "1000000"},
            {"LIBERATE_DAILY_LIMIT": "PlusOnly", "LIBERATE_DAILY_QUANTITY": "5", "LIBERATE_DAILY_UNIT": "TB"},
        ]
        for env in bad:
            with self.subTest(env=env):
                calls = self.run_loop([], env)
                self.assertFalse([c for c in calls if "-o " in c or "Daily" in c or "pwned" in c], calls)


if __name__ == "__main__":
    unittest.main()
