"""Serve the real headless/login-web.py on 127.0.0.1:18096 with a fixture, for accessibility scans.

The fixture has two accounts (one `legacy`), two refused titles and a fake LibationCli, so every
part of the page renders. Windows-friendly: stubs the POSIX-only pieces (pty, fchown, fchmod).
Run:  python tools/a11y/serve-fixture.py     (see tools/a11y/README.md)
"""
import json
import os
import runpy
import sqlite3
import sys
import tempfile
import time
import types

ROOT = tempfile.mkdtemp(prefix="libate-a11y-")
CFG = os.path.join(ROOT, "cfg")
os.makedirs(CFG)
DB = os.path.join(ROOT, "LibationContext.db")
T0 = 621_355_968_000_000_000
now = int(time.time() * 10_000_000) + T0
hour = 3600 * 10_000_000
con = sqlite3.connect(DB)
con.executescript(
    "CREATE TABLE Books (BookId INTEGER PRIMARY KEY, AudibleProductId TEXT, Title TEXT);"
    "CREATE TABLE DownloadAttemptFailures (DownloadAttemptFailureId INTEGER PRIMARY KEY, "
    "AudibleProductId TEXT, Account TEXT, Kind INTEGER, ConsecutiveFailures INTEGER, "
    "LastFailedAtUtcTicks INTEGER, RetryAfterUtcTicks INTEGER, Reason TEXT);")
con.execute("INSERT INTO Books VALUES (1,'B000AAAAA1','The Example Audiobook')")
con.execute("INSERT INTO Books VALUES (2,'B000AAAAA2','Another Title')")
con.execute("INSERT INTO DownloadAttemptFailures VALUES (1,'B000AAAAA1','a@x.com',0,3,?,?,'not owned')",
            (now - hour, now + 48 * hour))
con.execute("INSERT INTO DownloadAttemptFailures VALUES (2,'B000AAAAA2','a@x.com',2,1,?,?,NULL)",
            (now - hour, now + 2 * hour))
con.commit()
con.close()
fake_py = os.path.join(ROOT, "fakecli.py")
open(fake_py, "w", encoding="utf-8").write(
    "import sys\nsys.stdout.reconfigure(encoding='utf-8')\n"
    "if sys.argv[1] == 'list-accounts':\n"
    "    print('│ Account ID │ Locale │ Authenticated │ Scan library │')\n"
    "    print('│ ok@example.com │ uk │ yes │ yes │')\n"
    "    print('│ old@example.com │ uk │ legacy │ yes │')\n")
fake_cmd = os.path.join(ROOT, "LibationCli.cmd")
open(fake_cmd, "w").write(f'@"{sys.executable}" "{fake_py}" %*\r\n')
open(os.path.join(CFG, "AccountsSettings.json"), "w").write(json.dumps({"Accounts": []}))
os.environ.update(LIBATION_CLI=fake_cmd, LIBATION_FILES=CFG, LOGIN_WEB_BIND="127.0.0.1",
                  LOGIN_WEB_PORT="18096", LIBATION_DB=DB)
sys.modules["pty"] = types.ModuleType("pty")
os.fchown = os.fchmod = lambda *a, **k: None
import subprocess  # noqa: E402
_run = subprocess.run
subprocess.run = lambda *a, **k: _run(*a, **{**k, "encoding": "utf-8"})
HERE = os.path.dirname(os.path.abspath(__file__))
runpy.run_path(os.path.join(HERE, "..", "..", "headless", "login-web.py"), run_name="__main__")
