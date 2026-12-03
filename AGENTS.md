# AGENTS.md

Canonical guidance for AI coding agents (Claude Code, Codex, and any other) working in this repository.
**This is the single source of truth** — `CLAUDE.md` imports this file (`@AGENTS.md`) so every agent shares
one set of instructions. Edit this file, not a per-agent copy.

## What this repo is

**libate** is a Docker **packaging** repo (no application source) for
[Libation](https://github.com/rmcrackan/Libation), the Audible audiobook library manager. It builds and
publishes images to Docker Hub at [`mdhmatt/libate`](https://hub.docker.com/r/mdhmatt/libate). GPLv3.

### Two image variants

| Variant | Dockerfile | Base image | Arch | Tags | What it is |
| --- | --- | --- | --- | --- | --- |
| **Headless** (primary) | `Dockerfile.headless` | `rmcrackan/libation:<ver>` (official CLI) | amd64 only | `:headless`, `:headless-<ver>` | LibationCli + a sync loop + a browser login helper. What the homelab's `libation-sync` stack runs. |
| **GUI** | `Dockerfile` | `lsiobase/kasmvnc:debianbookworm` | amd64 + arm64 | `:latest`, `:<ver>` | Libation's desktop UI over web VNC (KasmVNC) on port 3000. General/manual use. |

The headless variant is the **primary, maintained deployment path** (the homelab's KasmVNC GUI container
was retired 2026-08-10 in favour of it). The GUI image is still built and published for general Docker Hub
users.

**Headless internals:**
- `headless/sync-loop.sh` — each cycle re-stages config from the persistent volume, scans every configured
  Audible account, liberates new books, then runs `/hooks/post-sync.sh` if one is mounted (downstream
  integrations — AudioBookRequest reconcile, Audiobookshelf scan — live in the hook, OUTSIDE the image, so
  the deploying stack evolves them via GitOps without an image rebuild). `SYNC_INTERVAL` controls the sleep
  (`-1` = single cycle then exit). `LIBERATE_LIMIT_BOOKS` (optional, 1-9999, validated in bash) adds
  LibationCli's `--limit-books N` to bulk liberate runs (not to a single-title retry).
  `LIBERATE_DAILY_LIMIT` (`PlusOnly`|`AllBooks`) + `LIBERATE_DAILY_QUANTITY` (1-999999) +
  `LIBERATE_DAILY_UNIT` (`Books`|`MB`|`GB`) apply Libation's rolling-24-hour limit to the same bulk runs as
  `-o DailyDownloadLimit…=` overrides; the CLI runs with ephemeral settings (checked in upstream v14.2.5
  source), so `Settings.json` is never written. Every value is matched against a fixed list or pattern in
  bash before it reaches the command line; invalid or incomplete = ignored with a warning. Each cycle's
  output tail is published atomically to `/config/.sync-last-output` (via `run_logged`, which keeps the
  CLI's own exit status past `tee`); the page reads it as untrusted text (escaped, ANSI/control
  characters stripped, 8 KiB cap).
- `headless/login-web.py` — a stdlib-only web helper to add Audible accounts from a browser. It drives
  `LibationCli login-external` under a pty (the PKCE verifier must stay alive across the two POSTs) and
  writes to the persistent `/config` via `--libationFiles`. **Security contract: it binds `0.0.0.0:8099`
  with NO authentication of its own** — anyone who can reach it can add/list accounts. It MUST sit behind
  the SSO gate (the homelab's Caddy config). It never sees an Amazon password (you log in on Amazon's own
  page); it only relays the post-login URL. `LOGIN_WEB_BIND` (default `0.0.0.0`) and `LOGIN_WEB_PORT`
  (default `8099`) override the bind address and port; the request body is capped at 64 KiB, the session
  map is thread-locked, and login success is judged by LibationCli's exit status. `POST /scan`, `POST /liberate` and `POST /force` (CSRF-token-guarded, 303 back to `/`; `/force` = `liberate --force`, one per hour). Account rows also have **Re-authenticate** (`/reauth`: clears that account's saved sign-in, then signs in again) and **Remove** (`/remove-confirm` then `/remove`: deletes the account from `AccountsSettings.json`, keeps imported books and files, refused during a sign-in or a running sync). Both write a `AccountsSettings.json.bak-*` copy first via the shared `_edit_account()` helper do NOT run LibationCli themselves - this container has no audiobook library mounted. They write a request file (`/config/.sync-request`) on the shared volume; `sync-loop.sh` (libation-sync, which has the right mounts) wakes from its sleep within ~2 s, runs scan-only or liberate+hook, and publishes `/config/.sync-status` (`state|mode|time|result`) for the page to show. The page also lists **Titles Audible refused** (read-only from Libation's `DownloadAttemptFailures` table in `/db`) with a per-title **Retry now**: `POST /retry` writes `retry:<ASIN>` to the same request file and `sync-loop.sh` runs `LibationCli liberate <ASIN>` (no scan; ASIN validated as `[A-Z0-9]{10}` on both sides). Both containers must share `/config`.

## The two version numbers — do not conflate them

- **libate version** — the repo's OWN SemVer, as a git tag / GitHub release (`vX.Y.Z`). Tracks the
  *packaging*: Dockerfiles, scripts, CI, docs. This is what `CHANGELOG.md` and releases use.
- **Libation version** — the upstream app version (e.g. `13.7.5`) that an image packages. This is only ever
  a Docker image tag (`:<ver>`, `:headless-<ver>`) and a build arg. **Never treated as the repo version.**

A Libation bump is a libate patch/minor; a container-contract change is the SemVer bump it warrants on its
own. State the mapping in release notes ("libate v1.0.0 packages Libation 13.7.5").

### Updating the Libation version — SINGLE SOURCE OF TRUTH

The pinned Libation version lives in **exactly one place agents edit**: the `ARG LIBATION_VERSION=X.Y.Z`
line in **`Dockerfile`** (near the top, before `FROM`).

- `build.yml` **derives** it from the Dockerfile with `sed` and passes it as a build-arg to *both* images —
  so **never edit `build.yml` for the version** (the default `GITHUB_TOKEN` cannot push workflow-file
  changes anyway; that constraint is why the value was single-sourced).
- `Dockerfile.headless` carries the same `ARG` default so it is buildable standalone; the update-checker
  seds **both** files in lockstep and `libation-guard` **asserts they are equal**, so they cannot drift.
- Manual bump: edit `Dockerfile`'s `ARG LIBATION_VERSION=` and `Dockerfile.headless`'s to match, commit
  `chore: Update Libation to version X.Y.Z`. Or just let the daily `check-libation-updates` workflow open
  the PR. Do **not** hard-code the version in docs — link to Docker Hub tags / the changelog instead.

## CI / automation (`.github/workflows/`)

- **`build.yml`** — builds + pushes both images on push to `main` / manual dispatch, and builds (no push) on
  PRs. The headless image is ALSO pushed to private `ghcr.io/mdhmatt/libate` (GITHUB_TOKEN,
  `packages: write`) - that copy is what the homelab Arcane pulls; keep that package private. Derives `LIBATION_VERSION` from the Dockerfile. GUI is multi-arch; headless is amd64-only (arm64 QEMU
  apt-install ground for 15 min and got the job cancelled, 2026-08-06).
- **`checks.yml`** — the gate on every push + PR, in three jobs. **`lint`**: actionlint, ShellCheck, ruff +
  `py_compile`, `node --check`, hadolint (reads `.hadolint.yaml`), `docker compose config`, JSON validation.
  **`tests`**: the `tests/` unit tests (`python3 -m unittest discover -s tests`) on Python 3.11 (lowest
  version still in security support), 3.12 (what the headless image ships) and 3.14 (newest); the
  sync-loop tests need POSIX bash, so they skip on Windows and run in CI. **`a11y`**: axe-core over the real
  page served with fixture data (`tools/a11y/`), desktop + phone, light + dark, incl. AAA contrast.
  Tool versions are pinned; re-check them at source when touching this file (see the accessibility/build
  rules below) - Dependabot cannot see them, and `.github/dependabot.yml` lists the pins it misses.
  **Keep it green on the committed state.** What it CANNOT run — and must stay a live/manual check — is a
  real container smoke test (LibationCli + KasmVNC + the pty browser-login flow need a live container, a
  browser and real Audible credentials), and a keyboard / screen-reader pass.
- **`libation-guard.yml`** — enforces "on the newest upstream Libation" (warns on PRs, fails on `main`,
  skips `update/libation-*` automation PRs) AND asserts the two Dockerfiles pin the same version. NB: `main`
  can flip red on an upstream Libation release with no code change here — a deliberate ratchet.
- **`check-libation-updates.yml`** — daily: queries upstream, verifies the `.deb` exists, checks for a
  duplicate PR, then seds **both** Dockerfiles and opens an `update/libation-<ver>` PR. The PR-body heredoc
  must keep the YAML block indentation — a column-0 heredoc breaks the block scalar and silently disables
  cron + `workflow_dispatch` (learned 2026-08-06; actionlint now guards this).
- **Renovate** (`renovate.json`) tracks `rmcrackan/Libation` GitHub releases (high priority, `deps:libation`
  label); **Dependabot** (`.github/dependabot.yml`) covers Docker (daily) + GitHub Actions (weekly). Both
  Dockerfiles carry the same Renovate annotation so they are treated as one.

## Standing build rules (the operator's, applied here)

- **Changelog & releases (Rule 7):** keep `CHANGELOG.md` in [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/)
  format (`## [Unreleased]` on top, dated SemVer sections, Added/Changed/Deprecated/Removed/Fixed/Security).
  Cut a tagged GitHub release on a real milestone. Say in the PR whether a release was cut.
- **Build & checking automation (Rule 8):** work is guarded by `checks.yml` with no manual step. A bug that
  slips through becomes a new check. **Base versions:** never pin a base image or action version from memory
  — check the current support state at source and record the date; note that Dependabot/Renovate watch
  package feeds, not OS/language support calendars (the GUI's `debianbookworm` = Debian 12 is now
  digest-pinned so Dependabot can bump it, but it will never warn that Debian 12 reaches EOL).
- **Accessibility (Rule 9):** the web login helper (`login-web.py`) ships HTML, so **WCAG 2.2 AA is
  non-negotiable, AAA the target**. It is currently AA-clean, with 7:1 (AAA) text contrast in both
  themes, a visible focus ring, document language, labelled form with `autocomplete`, captioned
  accounts table with header scopes. `tools/a11y/` scans the real page with axe-core (desktop and
  phone, light and dark, including the enhanced-contrast rule) and fails on any violation. Keep it so
  when changing the emitted markup. A scan is automated only; keyboard and screen-reader passes are
  manual.

## Conventions

- **Never modify application code** — there is none; this repo is deployment configuration only.
- **Branches:** manual/AI branches use the `claude/<description>-<session-id>` prefix; automation uses
  `update/libation-<version>`. **`main` has no direct pushes without the operator's say-so** — open a PR.
- **Git push retry** with exponential backoff (2s, 4s, 8s, 16s).
- **All output escaping stays via `html.escape`** in `login-web.py` — every interpolation is escaped and the
  login URL is regex-locked to `https://…amazon…`; keep that discipline for any new interpolation.
- **Docker builds:** test locally before committing Dockerfile changes —
  `docker build --build-arg LIBATION_VERSION=<ver> -t test .` (GUI) or `-f Dockerfile.headless`.
- UK English; the operator is UK-based (`£`, `Europe/London`).

## Ask before

Architecture changes (base image, VNC setup, container structure), breaking changes to an existing
deployment's contract, removing/disabling a CI workflow, pinning to a non-latest Libation version (fights
the guard), and security changes (user permissions, network, secrets).

## Known follow-ups

- **GUI image and its base.** The GUI variant (`Dockerfile`, KasmVNC) is no longer used by the operator's
  homelab (retired 2026-08-10) and is kept only for Docker Hub users. Its base is now digest-pinned
  (`lsiobase/kasmvnc:debianbookworm@sha256:…`). Evaluated 2026-12-02: LinuxServer's kasmvnc base has had
  no build since 2025-07-12 and publishes **no Debian 13 (trixie) variant** on Docker Hub or ghcr.io, so
  a move to Debian 13 would mean a different base family (an architecture change - ask first). Debian 12
  is supported to 2028-06-30. **Open decision for the operator:** keep the GUI image on a frozen base,
  or stop publishing it. Re-check the LinuxServer repo when this file is next touched.

(The `login-web.py` hardening — bind config, body cap, session lock, exit-status success check — landed in
the Unreleased changelog / issue #61.)
