# Changelog

All notable changes to **libate** (the Docker packaging for [Libation](https://github.com/rmcrackan/Libation))
are documented here.

The format is based on [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

> **Two version numbers, kept separate.** `libate` has its OWN version — the git tag / GitHub release
> (e.g. `v1.0.0`) — tracking the *packaging*: the Dockerfiles, scripts, CI and docs. It is independent of
> the **Libation** version it packages (e.g. `13.7.5`), which is only ever a Docker image tag. A Libation
> bump is a libate patch/minor; a change to the container contract is the SemVer bump it warrants on its own.

## [Unreleased]

## [1.10.0] - 2026-12-05

### Added
- `sync-loop.sh`: optional **daily download limit**. `LIBERATE_DAILY_LIMIT` (`PlusOnly` or `AllBooks`), `LIBERATE_DAILY_QUANTITY` (1-999999) and `LIBERATE_DAILY_UNIT` (`Books`, `MB` or `GB`) turn on Libation's own rolling-24-hour limit for bulk liberate runs, passed as `-o` overrides so `Settings.json` is never edited (the CLI uses in-memory settings; confirmed in upstream v14.2.5 source). Off by default, not applied to a single-title Retry now, invalid or incomplete values are ignored with a warning, and the active limit is noted in "Output from the last run". Documented in the README and `AGENTS.md`; seven new tests.
- `checks.yml`: an **`a11y` job** that serves the real login page with fixture data and runs axe-core (4.14.1) over it at desktop and phone width, light and dark, including the AAA 7:1 contrast rule and a no-horizontal-scroll check. Any violation fails the build.
- `checks.yml`: the unit tests now run as a **Python matrix** (3.11, 3.12, 3.14): the lowest version still in security support (3.10 reached EOL 2026-10-01), the version the headless image actually ships (Ubuntu 24.04's `python3`), and the newest.

### Changed
- GUI `Dockerfile`: the `lsiobase/kasmvnc:debianbookworm` base is now **pinned by digest** (same image as the tag today), so Dependabot can propose bumps. Research recorded in the file: LinuxServer has not rebuilt this base since 2025-07-12 and offers no Debian 13 variant, so the GUI image stays on a frozen Debian 12 (supported to 2028-06-30).
- `checks.yml`: ruff 0.15.9 -> 0.17.6 (no new findings); lint now also covers `tools/` and `node --check`s the a11y runner.
- `.github/dependabot.yml`: lists the version pins Dependabot cannot see.

### Fixed
- Tests no longer leave the sync loop (or its `sleep`) running after a test ends.

## [1.9.0] - 2026-12-02

### Added
- `login-web.py`: **Output from the last run**, an expandable panel under Library actions showing the tail of what LibationCli printed in the last cycle, so you no longer need the container log to see what a sync did. The file is treated as untrusted text: HTML-escaped, terminal control codes stripped, capped at 8 KiB.
- `login-web.py`: the refused-titles table now says how long until each automatic retry ("in 2 hours", "in 2 days") beside the date.
- `sync-loop.sh`: optional `LIBERATE_LIMIT_BOOKS` (1-9999) adds LibationCli's `--limit-books N` to bulk liberate runs (scheduled, Download pending books, Retry refused books), to pace a large backlog and avoid Audible throttling. Off by default; an invalid value is ignored with a warning; never applied to a single-title Retry now. The cap in force is noted at the top of the last-run output.
- `sync-loop.sh`: each cycle's output tail is published atomically to `/config/.sync-last-output`. A failing `LibationCli` is still reported as `failed` (tests cover this).

### Changed
- `login-web.py`: text, link, button and status colours raised from AA to AAA contrast (7:1 or better) in light and dark, backgrounds made explicit, and a visible 3px focus ring added. The one contrast check axe could not decide in 1.8.0 (dark mode, 390px) now resolves and passes.

### Fixed
- `login-web.py`: the database reads behind the accounts table and the refused-titles panel release their SQLite connection on every path, including when a query fails (previously only on success).

## [1.8.0] - 2026-12-01

### Added
- `login-web.py`: a **Titles Audible refused** panel listing every title Libation is currently backing off on (title, Audible's reason, number of tries, last try, and the date Libation will try again by itself). Read-only from Libation's `DownloadAttemptFailures` table; if the table or database is missing the panel simply shows none.
- `login-web.py`: a per-title **Retry now** button, which runs `LibationCli liberate <ASIN>` for that one title through the sync loop. Much gentler on Audible than **Retry refused books**, which re-asks for everything. CSRF-guarded, only offered for titles currently in the refused list, one retry per title per hour, and refused while the sync service is busy or a sign-in is in progress.
- `sync-loop.sh`: accepts a `retry:<ASIN>` request. It skips the scan for a single-title retry, and only a bare ASIN (10 uppercase letters or digits) is passed to LibationCli.

## [1.7.1] - 2026-12-01

### Fixed
- `login-web.py`: accounts whose Authenticated status is `legacy` or `re-login needed` (Libation's wording for an obsolete Audible device registration, which makes Audible refuse download licences) showed "Unavailable" with no way to sign in again. They now get the **Re-authenticate** button and a "sign in again" flag in the Authenticated column (text, not colour alone).

## [1.7.0] - 2026-12-01

### Added
- `login-web.py`: **Remove** button on every account row (with a confirmation page), for starting an account over cleanly. It deletes the account and its saved sign-in from `AccountsSettings.json`; books already imported and the audiobook files are kept, and Amazon-side devices are not touched. CSRF-guarded, refused while a sign-in is in progress or the sync service is running, and it writes a protected `AccountsSettings.json.bak-*` copy first. Sign-out and removal now share one backup-and-atomic-replace routine.

### Changed
- `login-web.py`: the accounts table's last column is now headed "Actions".

## [1.6.0] - 2026-11-30

### Added
- `login-web.py`: **Retry refused books** button, which runs `LibationCli liberate --force` through the sync loop. Libation backs off (about a day, up to 30 days) on titles Audible refused a licence for, so Download pending books skips them; `--force` is Libation's documented override, and it does not re-download books you already have. Manual only, with a one-per-hour cooldown to avoid adding Audible throttling. `sync-loop.sh` accepts a `force` request.

## [1.5.1] - 2026-11-30

### Changed
- `login-web.py`: page max width raised from 50rem to 64rem so the accounts table (now with Books / Downloaded / Pending and Re-authenticate columns) fits without scrolling.

### Fixed
- `login-web.py`: text inputs no longer overflow their container (`box-sizing: border-box`).

### Added
- `build.yml` also pushes the headless image to a **private** GHCR package, `ghcr.io/mdhmatt/libate` (`:headless`, `:headless-<libation-ver>`, `:headless-sha-<commit>`), so the homelab's Arcane can pull a CI-built image instead of building from git on the deploy host. Docker Hub tags are unchanged and stay public.

## [1.5.0] - 2026-11-30

### Fixed
- v1.4.0's **Download pending books** ran `LibationCli liberate` inside the login-helper container, which has no audiobook library or hook mounted, so files would have landed in its own filesystem and skipped the post-sync hook. The buttons now only queue a request (`/config/.sync-request`); `sync-loop.sh` runs it (scan-only, or liberate + post-sync hook) and reports through `/config/.sync-status`. Requires the web helper and sync loop to share `/config` (they do in the homelab stack).

### Changed
- The `flock` job lock added in 1.4.0 is removed: the sync loop is now the only thing that runs scan/liberate, so nothing can overlap. The loop clears a stale request and a stale `running` status on start.


## [1.4.0] - 2026-11-30

### Added
- `login-web.py`: **Refresh accounts** (`LibationCli scan`) and **Download pending books**
  (`LibationCli liberate`) buttons. Jobs run in the background, one at a time, CSRF-protected,
  with the last result and output tail shown on the page. They share an `flock` job lock
  (`/config/.libation-job.lock`, override with `LIBATION_JOB_LOCK`) with `sync-loop.sh`, so a manual
  job and a scheduled cycle never run `LibationCli` against the database together.

### Changed
- `login-web.py`: page max width raised from 44rem to 50rem.

## [1.3.0] - 2026-10-05

### Added
- Per-account Re-authenticate buttons with confirmation: back up credentials, sign out only the
  selected email/marketplace, then start fresh browser authentication. Preserve account preferences
  and library data; serialise helper login flows and protect the sign-out POST against cross-site forms.

### Fixed
- Recognise Linux PTY end-of-file (EIO) when completing browser sign-in, then check the
  child exit status rather than reporting a successful login as failed.

## [1.2.0] - 2026-09-22

### Security
- **`login-web.py` hardening** (closes #61) — the request-body read is capped at 64 KiB and an
  oversized/malformed `Content-Length` is rejected with 413 + connection close, so it can no longer
  exhaust memory; the shared session map is guarded by a `threading.Lock`.

### Changed
- **`login-web.py`** — the bind address is configurable via `LOGIN_WEB_BIND` (default `0.0.0.0`,
  still required to sit behind the SSO gate); login success is judged by LibationCli's **exit status**
  instead of scanning its output for "error"/"fail" (which flipped on benign strings like "0 errors");
  child processes are now reaped, fixing a zombie-process leak.

## [1.1.0] - 2026-09-21

### Changed
- **Libation 13.7.5 → 14.2.2** (major upstream release). Both image variants now package
  14.2.2; both Dockerfiles bumped in lockstep (the version guard asserts they match). The
  libate container contract (ports, volumes, env, image tags) is unchanged, so this is a
  libate minor bump. Clears the ~month-old backlog of unmerged upstream bumps (#47–#59).

## [1.0.0] - 2026-09-20

First tagged release. Packages **Libation 13.7.5**. Two image variants are published to
[`mdhmatt/libate`](https://hub.docker.com/r/mdhmatt/libate): the GUI/KasmVNC image (`:latest`,
`:<libation-version>`) and the headless image (`:headless`, `:headless-<libation-version>`).

It also brings the repository in line with the current build principles: a Keep-a-Changelog history and
tagged releases, a static-analysis CI gate, an accessible (WCAG 2.2 AA) web login helper, and a canonical
`AGENTS.md`.

### Added
- **Headless variant** (`Dockerfile.headless`): the official upstream `rmcrackan/libation` CLI image plus a
  sync loop with a post-cycle hook (`/hooks/post-sync.sh`), published as `:headless` / `:headless-<ver>`.
  Scans every configured Audible account and liberates into the Audiobookshelf layout.
- **Browser login helper** (`headless/login-web.py`): drives `LibationCli login-external` under a pty so
  accounts can be added from a browser with no terminal; renders configured accounts as an HTML table with
  per-account book counts.
- **GUI/KasmVNC container** (`Dockerfile`): web VNC on port 3000, PUID/PGID mapping, `/config/Books` +
  `/config/Libation` volumes.
- **CI / automation**: multi-arch (amd64 + arm64) build-and-push with GHA layer caching and concurrency
  control; a daily upstream update-checker that opens auto-PRs (API retry + duplicate-PR guard + `.deb`
  verification); a version-consistency guard; Renovate + Dependabot (Docker daily, GitHub Actions weekly).
- **Static-analysis CI gate** (`.github/workflows/checks.yml`): actionlint, ShellCheck, ruff + `py_compile`,
  hadolint, `docker compose config` and JSON validation on every push and PR.
- **Accessibility**: the web login helper now meets WCAG 2.2 AA — a document language, a labelled form with
  `autocomplete`, a captioned accounts table with header scopes, and AA-contrast text/borders in both themes.
- Housekeeping: `AGENTS.md` as the canonical cross-agent guide (with a thin `@AGENTS.md` `CLAUDE.md`), a
  `.gitignore`, and a `.hadolint.yaml` baseline.

### Changed
- **Image-size optimisation** (GUI): aggressive cleanup (docs/man/locales/.NET debug symbols) and
  config-copy-after-install layer ordering — image ~1 GB → ~850 MB, config-change rebuilds ~10 min → ~30 s.
- Single-sourced `LIBATION_VERSION` to the `Dockerfile` ARG; `build.yml` derives it (so the update-checker
  never edits a workflow file). Both Dockerfiles are now kept in lockstep by the updater and the guard.
- Headless image built **amd64-only** (arm64 QEMU apt-install ground for 15 min and got cancelled); the GUI
  image stays multi-arch.
- CI actions bumped to current majors (checked at source 2026-09-20); `docker/build-push-action` held at v6
  deliberately (v7 changes the pushed image's attestation manifest — a measured, separate bump).

### Fixed
- **`compose.yml`** did not parse: `ports` was a scalar (must be a sequence), so the documented
  `docker compose up -d` failed off the committed file. Fixed, plus the PUID/PGID + TZ the README documents.
- Headless: pre-create `/config` and `/db` world-writable so named volumes are writable under an arbitrary
  uid; delegate to upstream's entrypoint (env initialised) and run the loop as CMD; install full `python3`
  (not `python3-minimal`, which omits `html` / `http.server`).
- CI: restored `check-libation-updates` after a column-0 heredoc broke its YAML; dropped an invalid
  `workflows:` permission scope.
- Docs: `CLAUDE.md` / `README` corrected — they claimed Libation 13.1.1 (actual 13.7.5) and described only
  the GUI container.

[Unreleased]: https://github.com/MDHMatt/libate/compare/v1.10.0...HEAD
[1.10.0]: https://github.com/MDHMatt/libate/compare/v1.9.0...v1.10.0
[1.9.0]: https://github.com/MDHMatt/libate/compare/v1.8.0...v1.9.0
[1.8.0]: https://github.com/MDHMatt/libate/compare/v1.7.1...v1.8.0
[1.7.1]: https://github.com/MDHMatt/libate/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/MDHMatt/libate/compare/v1.6.0...v1.7.0
[1.6.0]: https://github.com/MDHMatt/libate/compare/v1.5.1...v1.6.0
[1.5.1]: https://github.com/MDHMatt/libate/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/MDHMatt/libate/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/MDHMatt/libate/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/MDHMatt/libate/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/MDHMatt/libate/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/MDHMatt/libate/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/MDHMatt/libate/releases/tag/v1.0.0
