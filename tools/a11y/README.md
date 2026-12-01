# Accessibility scan of the web login helper

Rule 9 of the operator's build rules: WCAG 2.2 AA is mandatory, so re-scan whenever the markup that
`headless/login-web.py` emits changes. These two scripts do it with no installs beyond what a
machine with Node, Edge or Chrome and Lighthouse already has.

They scan a **fixture** page (fake accounts and refused titles), not the live site, and axe-core
is an automated scan only. It does not replace a keyboard or screen-reader pass.

1. Serve the real page with fixture data:

   ```sh
   python tools/a11y/serve-fixture.py        # http://127.0.0.1:18096/
   ```

2. Start a headless browser with a debugging port. Any Chromium works; Edge on Windows:

   ```sh
   msedge --headless=new --remote-debugging-port=9333 --user-data-dir=/tmp/a11y-profile about:blank
   ```

3. Run axe-core over desktop and phone widths, light and dark. Lighthouse bundles axe-core, so
   point at its copy (or any `axe.min.js`):

   ```sh
   node tools/a11y/axe-cdp.mjs <path-to>/axe-core/axe.min.js http://127.0.0.1:18096/ 9333
   ```

   Needs Node 22 or later (built-in `WebSocket`). It prints violations per combination and any
   "incomplete" rules; an incomplete result means axe could not decide, which is not a pass.

Last run (libate 1.8.0): 0 violations in all four combinations; one `color-contrast` item
incomplete at 390px in dark mode, where axe cannot resolve the background of table cells partly
outside the horizontally scrollable wrapper.

Why not `lighthouse` directly: on the operator's Windows machine Lighthouse could not start Edge
with a debugging port, while launching Edge by hand worked.
