# Accessibility scan of the web login helper

Rule 9 of the operator's build rules: WCAG 2.2 AA is mandatory (AAA is the target), so re-scan
whenever the markup or CSS that `headless/login-web.py` emits changes. **CI runs this on every push
and PR** (the `a11y` job in `checks.yml`); the steps below are the same thing run by hand.

They scan a **fixture** page (fake accounts, refused titles, a finished run with output), not the
live site, and axe-core is an automated scan only. It does not replace a keyboard or screen-reader
pass. The runner also asks for the AAA `color-contrast-enhanced` rule (7:1) and fails if the page
scrolls sideways, and **exits 1 on any violation**.

1. Serve the real page with fixture data:

   ```sh
   python tools/a11y/serve-fixture.py        # http://127.0.0.1:18096/
   ```

2. Start a headless browser with a debugging port. Any Chromium works; Edge on Windows:

   ```sh
   msedge --headless=new --remote-debugging-port=9333 --user-data-dir=/tmp/a11y-profile about:blank
   ```

3. Run axe-core over desktop and phone widths, light and dark. Install the pinned version CI uses
   (`npm install axe-core@4.14.1`), or point at any `axe.min.js` such as the copy Lighthouse bundles:

   ```sh
   node tools/a11y/axe-cdp.mjs <path-to>/axe-core/axe.min.js http://127.0.0.1:18096/ 9333
   ```

   Needs Node 22 or later (built-in `WebSocket`). It prints violations per combination and any
   "incomplete" rules; an incomplete result means axe could not decide, which is not a pass.

Last run (libate 1.9.0, axe-core 4.14.1): 0 violations and nothing incomplete in all four
combinations, including AAA contrast, and with the "Output from the last run" panel expanded. (In
1.8.0 one dark-mode phone contrast check was undecidable; giving the table and its cells explicit
backgrounds fixed that.)

Why not `lighthouse` directly: on the operator's Windows machine Lighthouse could not start Edge
with a debugging port, while launching Edge by hand worked.
