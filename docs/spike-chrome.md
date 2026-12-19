# Spike: shared Chrome and capture (task 3)

> Update: Freefall was dropped after this spike; Claude Code drives the browser through
> `driver.py`. The browser choice still holds (the user's own Chrome is never touched), and
> `--force-renderer-accessibility` was removed because only Freefall needed it.

Findings from 2026-12-19 on macOS (arm64), Google Chrome 159.0.8154.108, Playwright 1.66.1 with
Chrome for Testing 161.0.8219.4. Code: `src/voiceqa/chrome.py`, `capture.py`, `redact.py`,
`scripts/spike_capture.py`, `tests/test_capture_live.py`.

## Decision: Playwright's Chrome for Testing, not the user's Google Chrome

voiceqa launches Chrome for Testing (installed by `playwright install chromium`) on a dedicated
profile, `~/.voiceqa/browser-profile`, and Freefall targets it as `Google Chrome for Testing`.

| | Google Chrome, own `--user-data-dir` | Chrome for Testing |
|---|---|---|
| Bundle id | `com.google.Chrome` | `com.google.chrome.for.testing` |
| Name in NSWorkspace | `Google Chrome` | `Google Chrome for Testing` |
| Next to the user's Chrome | a second `Google Chrome` with the same bundle id and name | its own app |
| Debugging port on a non-default profile | works on 159; binds 127.0.0.1 only | works; binds 127.0.0.1 only |
| Version | auto-updates under us | pinned by the Playwright version |

Evidence:
- NSWorkspace, listed while both ran: the user's Chrome as `com.google.Chrome | Google Chrome`,
  and the launched instance with the same bundle id and name. Chrome for Testing appeared as
  `com.google.chrome.for.testing | Google Chrome for Testing`, a regular app.
- Freefall's `Apps.find` (`app/Sources/FreefallClient/AX.swift`) takes the first running app
  whose bundle id, then name, then executable matches. With two `Google Chrome` instances,
  the target "Google Chrome" can resolve to the user's own browser, with their real logins.
  Only a pid would tell them apart. Chrome for Testing is matched unambiguously by name or id.
- Expected, not tried: with the user's Chrome closed, a running voiceqa Google Chrome would
  receive the links the user opens from other apps, so personal browsing would be recorded.
- Chrome 159 with `--user-data-dir` and `--remote-debugging-port=0` (headless) wrote
  `DevToolsActivePort`, answered `/json/version`, and `lsof` showed `127.0.0.1` only. The
  default profile was not tried: with the user's Chrome running, that would open a tab in it.

## Launch and discovery (`chrome.py`)

- Flags: `--user-data-dir`, `--remote-debugging-port=0`, `--no-first-run`,
  `--no-default-browser-check`, `--use-mock-keychain`, `--force-renderer-accessibility`.
- Port 0 means no fixed port to collide on. Chrome writes the chosen port and browser id to
  `<profile>/DevToolsActivePort`. `find_running` reads it and checks that `/json/version`
  reports the same browser id, so a stale file whose port another browser took is ignored.
- The browser starts in its own session, so it outlives voiceqa and Ctrl+C in the terminal.
  Every endpoint, including the WebSocket URL Chrome returns, must be on loopback.
- `--use-mock-keychain`: Chrome for Testing is ad-hoc signed (`codesign`: `Signature=adhoc`), and a
  `Chromium Safe Storage` keychain item already exists on this Mac, so the real keychain is
  expected (not observed) to prompt now and after every browser update, which would block a
  voice run. Playwright uses the same flag. The cost: cookies in the profile are encrypted with
  a fixed key. The profile folder is created mode 0700.
- `--force-renderer-accessibility`: Freefall turns on Chromium's accessibility tree
  (`AXManualAccessibility`) up front only for bundle ids in its `chromiumBrowsers` list
  (`SecureFieldMask.swift`). Chrome for Testing is not in that list, so Freefall turns the tree on
  only after it finds a focused page empty. The flag builds the tree from the start, for
  Freefall's element search and password-field masking. **Check in task 4.**

## Capture (`capture.py`)

- `connect_over_cdp`, listening on the default browser context: requests, responses, console
  and page errors from every tab, including new tabs, reloads and navigations.
- Full request and response headers come from `all_headers()` and are redacted before storage.
  Only JSON bodies up to 2 MiB are kept, parsed and redacted.
- **Response bodies die with the page.** A POST whose body was read after the page navigated
  (save, then go to the list) failed every time with `No resource with given identifier
  found`, whether read on the `response` or the `requestfinished` event. A GET body survived
  through Chrome's memory cache. Fix: a CDP session per tab sends
  `Network.configureDurableMessages` (an experimental command, in 161), so Chrome keeps bodies
  outside the renderer. The live test fails without it and passes with it. A body that still
  cannot be read is recorded as `body_error`, and capture continues.
- A request the navigation aborted mid-body is recorded with `failure: net::ERR_ABORTED`.
- Disconnecting goes through `playwright.stop()`, never `Browser.close()`. The live test checks
  that the browser is still running afterwards.
- Screenshots on demand are taken of the visible tab, or of the last tab when none reports
  visible.

## Steps and time windows

Events carry wall-clock times (`time.time()`), so windows from another process line up with them.
- `start_step(name, at=None)` closes the open step and opens a new one. `end_step(at=None)`.
  `at` takes a time reported later, such as Freefall's task start.
- `between(start, end)` returns the calls, console messages, errors and screenshots that began
  in `[start, end)`. This is the API for task 14's `watch_task`.
- `summary()` tags every event with the step it began in, or null when it began in no step.
  A request belongs to the step it started in, even if it finished in a later one.

## Limits found

- Requests already in flight when the recorder attaches are not recorded.
- Only the default browser context is observed, so incognito windows are not.
- Service-worker requests have no tab.
- Form-encoded and other non-JSON request bodies are not kept.
- Redaction errs towards hiding data. Keys such as `key`, `pin` and `sid`, and anything
  containing `token`, are masked, even a `tokens` list.

## Changes to the design in `docs/SPEC.md`

- Stack, Browser: "Chrome with a debugging port" becomes Playwright's Chrome for Testing,
  launched by voiceqa on `~/.voiceqa/browser-profile`. Capture therefore needs the `browser`
  extra plus `playwright install chromium`, which task 5 (doctor) should check.
- Freefall's target app for voice runs is `Google Chrome for Testing`.
