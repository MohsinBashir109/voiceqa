# Freefall study: what voiceqa should take, adapt or skip

Study of Freefall v0.3.0 (MIT), upstream `github.com/walidboulanouar/freefall`, commit
`67d375713405aab12cea4bc5eadab121d822af71` (18 Dec 2026). Read only: nothing was installed, built
or run, so every behaviour below comes from code and comments, not observation. Written
2026-12-19 for voiceqa, where Claude Code is the only brain and voiceqa is tools (SPEC.md
"Voice and who drives").

Path prefixes: `S/` = `src/freefall/`, `A/` = `app/Sources/`, `P/` = `protocol/`, `R` = `README.md`.
Every `path:line` is in the Freefall tree at the commit above unless it starts with `voiceqa:`.
**[unconfirmed]** marks what the source did not settle.

## 1. How Freefall is built

### 1.1 Components

| Part | Language | Role | Where |
|---|---|---|---|
| Brain | Python | planner loop, safety gate, task store, session server on `ws://127.0.0.1:8765/v1/session`, MCP server | `S/brain/loop.py:1-8`, `S/server/session.py:1`, `R:270` |
| macOS app | Swift | menu-bar app: screen capture, push to talk, executor (Accessibility and CGEvent), companion overlay, takeover tap | `R:261`, `A/FreefallClient/` |
| Headless client | Swift | same stack without UI, for CI and benchmarks | `R:332-337` |
| Windows, Linux | Rust | preview clients, plus partial Rust ports of the gate and the line grammar | `clients/MONOREPO.md:1-29` |
| Protocol | JSON Schema | one envelope per frame; modes, capabilities, client errors; rules every client keeps | `P/README.md:1-7`, `P/README.md:44-62`, `P/freefall-protocol.v1.json:24-28` |
| Decision model | any provider | typed questions: `risk`, `step_done`, `addressed_to_agent`, `needs_replan`; offline heuristic fallback | `S/decide/base.py:84-140`, `S/decide/local.py:1-5` |

### 1.2 Data flow: hear, plan, gate, act, see, verify

| Stage | What happens | Evidence |
|---|---|---|
| Hear | Hold the talk shortcut (Carbon hot key with press and release; default Control+Space). The mic is open only while held. 24 kHz PCM16 goes to the brain. | `A/FreefallApp/main.swift:492-528`, `R:278`, `R:296`, `A/FreefallClient/Audio.swift:6-7` |
| Shortcut | A small English grammar ("scroll down", "next tab", "type hello") skips the model and runs through the same gate. | `S/instant.py:1-26`, `S/server/session.py:1111-1124` |
| Plan | Each turn: newest frame plus task, notes, element table (`#N`), held keys, confirmed commands and feedback. The model streams command lines; each complete line is parsed and queued while it keeps writing. | `S/brain/loop.py:1-8`, `S/brain/prompt.py:303-379`, `S/commands.py:630-688` |
| Gate | Every line: rules, then a risk score, then a floor; one verdict per line, applied in command order. | `S/safety/gate.py:1-50`, `S/safety/gate.py:2165-2265` |
| Act | Brain sends `computer.commands`; the client re-checks the target and acts by Accessibility (Background), real input (Drive) or not at all (Dry-run), then acknowledges with `observed.via`. | `S/server/dispatch.py:273-363`, `A/FreefallClient/Executor.swift:889-930` |
| See | Frames are kept when a 96x60 gray thumbnail differs by 1.5 or more, or every 2 s as a heartbeat (class defaults; config can change them). | `S/capture/gate.py:9`, `S/capture/gate.py:47-67`, `S/capture/ring.py:16-37` |
| Verify | After a click or Return the loop waits up to 1.5 s for a changed frame; `done` is checked by the decider's `step_done` (p >= 0.5) and refused when the last action changed nothing. | `S/brain/loop.py:175-187`, `S/brain/loop.py:2152-2183`, `S/brain/loop.py:2301-2326`, `S/brain/loop.py:2509-2560` |

### 1.3 Command language

One command per line, run the moment its newline arrives (`S/commands.py:1-33`, grammar in `R:458-473`):
`move`, `click X Y [button] [xN]`, `double`, `drag`, `scroll X Y DX DY`, `type "text"`, `press KEY[+KEY]`,
`hold`/`release`, `wait MS`, `inspect X Y W H`, `say`, `done "summary"`, `task add|activate|done`, `note`,
`open "App|folder|URL"`, element forms `press #N`, `type #N "..."`, `focus #N`, and Guide-only show verbs
(`point`, `circle`, `arrow`, `highlight`, `box`, `answer`, ...).

| Rule | Evidence |
|---|---|
| Coordinates are screenshot pixels (or a 0-1000 grid for some models), converted by the parser | `S/commands.py:27-28`, `S/commands.py:564-628` |
| `#N` lines are valid only against the element table the model was shown; the client acts on the element itself | `S/commands.py:28-30`, `S/elements.py:1-13` |
| Lenient parsing (bullets, fences, `click(10, 20)`); prose lines are ignored | `S/commands.py:30-33`, `S/commands.py:666-688` |
| `MUTATING` verbs drive safety and timing; `GUIDE_VERBS` is an allow list, so a new verb is refused in Guide until listed | `S/commands.py:88`, `S/commands.py:106-109` |
| Limits: `wait` 10 s, `type` 2000 chars, labels 120 chars | `S/commands.py:111-117` |

### 1.4 Safety gate

| Order | Check | Verdict | Evidence |
|---|---|---|---|
| 1 | Dangerous shell text typed anywhere (fetch-and-run, `rm -rf`, encoded PowerShell, ...), a typed Freefall agent with its checks off | deny | `S/safety/gate.py:3-5`, `S/safety/gate.py:1966-1993` |
| 2 | Key combos: delete (`cmd+delete`), quit or close (`cmd+q`, `cmd+w`), send (`cmd+return`, `cmd+shift+d`); typed text with a line break (presses Return mid-text) | confirm | `S/safety/gate.py:6-8`, `S/safety/gate.py:1424-1433`, `S/safety/gate.py:1954-1964`, `S/safety/gate.py:1995-2018` |
| 3 | Decider `risk` score for mutating lines (threshold 0.6, timeout 2.5 s, offline fallback); no usable score asks | confirm if high | `S/safety/gate.py:9-15`, `S/safety/gate.py:1857-1866`, `S/safety/gate.py:2218-2223`, `S/decide/base.py:116-130` |
| 4 | Floor: the target's own name, or the text of the dialog it sits in, matches `RISKY` (send, submit, delete, remove, pay, checkout, password, sign in, ...), unless the button backs out (Cancel, No, Keep ...) | confirm whatever the score | `S/safety/gate.py:16-23`, `S/safety/gate.py:2057-2073`, `S/decide/local.py:17-45` |
| 5 | Return or Space with unknown focus, or Return in a field where it may send (chat composer) | confirm | `S/safety/gate.py:2197-2212` |
| fast path | `press #N` / one plain `type #N` into an ordinary named text field skips the decider; withdrawn if a key is held | allow | `S/safety/gate.py:25-39`, `S/safety/gate.py:2087-2100`, `S/safety/gate.py:2253-2258` |

- Why the floor exists: the decider scored the same "Delete selected" press 0.93, 0.70 and 0.36, and at
  0.36 a report was deleted without asking (`S/safety/gate.py:2224-2229`). Scores advise; names decide.
- Assessments run concurrently while the model writes; a second pass in command order can only
  escalate (`S/safety/gate.py:2238-2265`).
- Confirmations off (Settings): every confirm becomes allow except quit and close; deny rules still
  hold (`S/safety/gate.py:41-43`, `S/safety/gate.py:2259-2264`, `R:522`).
- Dry-run reports a confirm as "would ask" and goes on (`S/safety/gate.py:48-50`); outside dry-run the
  risk check is always on, whatever the config says (`S/server/dispatch.py:131-136`).

How a confirmation is asked:

| Step | Evidence |
|---|---|
| Brain sets the label to "Waiting for you" and sends `confirm.request` (summary naming the target, countdown 60 s) | `S/server/dispatch.py:168-190` |
| The app shows a pill with Cancel and Now; it waits the shorter of the brain's countdown and the Settings cap (default 10 s) | `A/FreefallClient/ClientSession.swift:22-25`, `A/FreefallClient/ClientSession.swift:1013-1027`, `R:316` |
| No answer, or any error while asking, counts as no; the terminal prompt times out after 60 s | `S/safety/gate.py:2321-2335`, `S/safety/gate.py:2347-2356` |
| A client without UI denies every `confirm.request` (unless the headless client is given a policy) | `P/README.md:61`, `A/FreefallClient/ClientSession.swift:31` |
| The agent cannot answer its own question: input Freefall posted never reaches the pill | `A/FreefallClient/UI/Overlay.swift:34-46` |

[unconfirmed] The README screenshot shows "Press Search in 30 seconds" (`R:319`) while the client
default cap is 10 s; what a user sees depends on Settings.

### 1.5 Modes and consent

| Mode | Acts? | User's pointer | User input while it works | Evidence |
|---|---|---|---|---|
| Dry-run (protocol and CLI default) | plans, shows the companion at the target, posts nothing | untouched | stops the current command | `R:307-312`, `P/README.md:46` |
| Background (app default) | Accessibility press/focus/insert in the target app, else input to that app only | never moves | ignored (Esc twice still stops) | `R:310`, `A/FreefallClient/ClientSession.swift:37-44` |
| Drive | real mouse and keyboard; needs "Allow Drive mode" | moves | takeover: command stops, held keys released | `R:311`, `S/server/session.py:1438-1444` |
| Guide | answers, points and draws; refuses every acting line in brain and client | never moves | ignored | `R:312`, `S/server/dispatch.py:277-279`, `A/FreefallClient/Executor.swift:227` |

| Consent rule | Evidence |
|---|---|
| Drive consent is a request: only the app that started the brain (or the brain's own config) grants it | `S/server/session.py:1438-1444` |
| An MCP caller may name a provider or decider only within what the user configured; anything else is refused, never swapped | `S/safety/egress.py:1-21`, `S/server/session.py:1769-1781` |
| One plain disclosure of what goes to whom before the first frame; the menu bar shows it while connected | `R:496-515`, `A/FreefallCore/Disclosure.swift:1-25` |
| One agent acts at a time: an exclusive `flock` on `~/.freefall/acting.lock`, released if the process dies | `S/safety/acting.py:1-15`, `S/safety/acting.py:81-101`, `S/brain/loop.py:2345-2348` |
| Password field values are never read; focused password fields are blacked out of frames or the frame is held | `R:525`, `A/FreefallClient/SecureFieldMask.swift:7-35` |

### 1.6 Task model

| Concept | Values | Evidence |
|---|---|---|
| Stored state | `active`, `queued`, `done` (one active; adding can activate) | `S/tasks/__init__.py:11-18`, `S/tasks/__init__.py:69-86` |
| Shown state | adds `stopped`; origin `user` or `model` | `S/server/session.py:917-928`, `P/freefall-protocol.v1.json:477-489` |
| Run result | `done`, `asked`, `unverified`, `max_turns`, `timeout`, `stopped`, `stuck`, `error` | `S/brain/loop.py:326-337` |
| MCP outcome | `completed`, `needs_input` (ended on a `say` question: bring it back to the user), `stopped`, null while running | `S/server/session.py:930-944`, `S/mcp/__init__.py:156-171`, `S/server/session.py:1266-1269` |
| Ids | never reused within a brain; an unknown id never answers for another task | `S/tasks/__init__.py:43-48`, `S/server/session.py:1754-1760` |
| Limits | 6 turns, 120 s per task; 3 turns in a row with every line refused stops as stuck | `S/brain/loop.py:176-177`, `S/brain/loop.py:101-105` |
| Notes and history | per-task notes; history table of every add, activate and done | `S/tasks/__init__.py:19-32`, `S/tasks/__init__.py:134-157` |

### 1.7 What the user sees while it works

| Element | Behaviour | Evidence |
|---|---|---|
| Companion ("Drop") | states idle, listening, thinking, working, waiting, paused, error, done, each with a word and a color | `A/FreefallClient/UI/Theme.swift:120-156`, `R:322-326` |
| Fly to target | flies alongside each pointer or element action; the action never waits for it | `A/FreefallClient/ClientSession.swift:34-36` |
| Label pill | one line, at most 40 characters, whole words; full reason on a card | `A/FreefallCore/CompanionNotice.swift:1-33` |
| Bubble | `say` text typed on, fades after reading time | `A/FreefallClient/UI/BuddyModel.swift:28-52` |
| Confirm pill | countdown with Cancel and Now; countdown pauses while hovered | `A/FreefallClient/UI/BuddyModel.swift:54-65` |
| Ink | circle, rect, highlight, arrow, label; fades out; clipped to the target app | `A/FreefallClient/UI/BuddyModel.swift:67-89` |
| Popover "Now" | task title, elapsed time, Stop, and one row per executed line: done, active, waiting (with "in N s"), todo, failed | `A/FreefallApp/PopoverView.swift:284-330`, `A/FreefallApp/AppState.swift:8-37` |
| Isolation | the overlay is click-through except its pills, never takes focus, and is kept out of screen capture | `A/FreefallClient/UI/Overlay.swift:4-25` |

### 1.8 Routines and app notes

| Feature | How | Evidence |
|---|---|---|
| Routine recording | from acknowledged actions only: each step is `press`, `focus`, `type` or `plan` on a role and label; never coordinates, raw keys, element numbers or typed values; a typed value must be a plain word of the request | `S/tasks/routines.py:1`, `S/tasks/routines.py:59-103`, `S/tasks/routines.py:155-196`, `P/README.md:71-78` |
| Validation | at most 40 steps, 32 routines; request and labels refused if they read like secrets | `S/tasks/routines.py:14`, `S/tasks/routines.py:25-56`, `S/server/routines.py:15-40` |
| Replay | `run <name>`; each step must resolve to exactly one enabled element in the current table, goes through the gate, waits for a new frame; any mismatch hands off to the planner with progress, a refusal or stop ends it | `S/server/routines.py:43-50`, `S/server/routines.py:53-144`, `S/tasks/routines.py:105-123` |
| Shipped? | brain and protocol only: the macOS app does not advertise the `routines` capability and no client stores routines | `A/FreefallCore/Protocol.swift:712`, `P/freefall-protocol.v1.json:26` |
| App notes | up to 10 apps x 5 notes x 200 chars in `~/.freefall/app-notes.json`; sent only while that app is the target or in front; framed as preferences that never override safety; sanitized of prompt markers; the gate never reads them | `S/app_notes.py:1-9`, `S/app_notes.py:34-37`, `S/brain/prompt.py:12-28`, `S/brain/prompt.py:333-341`, `S/brain/loop.py:2265-2267` |

### 1.9 How it verifies a step

| Check | Evidence |
|---|---|
| Settle: wait up to `app_response_timeout_s` (1.5 s) for a changed frame after the last action; if a click or Return changed nothing, tell the model "No visible screen change after ..." | `S/brain/loop.py:2152-2183` |
| `done` refused when the done turn's own action changed nothing | `S/brain/loop.py:2509-2529` |
| `done` judged by `step_done` on the settled frame plus the app's accessibility values (untrusted); below 0.5 the loop continues or reports `unverified` | `S/brain/loop.py:2227-2236`, `S/brain/loop.py:2301-2326`, `S/brain/loop.py:2542-2560` |
| Early done: after an acting turn, `step_done` runs in parallel with the next plan; at p >= 0.8 the plan is cancelled | `S/brain/loop.py:2394-2436` |
| Repeat guard: a third copy of the same actions in a row is skipped | `S/brain/loop.py:1338-1352`, `S/brain/loop.py:2016-2021` |
| Every action logs six clocks (observation, transport, inference, dispatch, app response, feedback) | `S/clock.py:1-17` |

### 1.10 Stale screens and interruption

| Mechanism | Behaviour | Evidence |
|---|---|---|
| Stale pixel target | a line planned on a frame older than 1.5 s is refused if the pixels around its target changed since | `S/server/dispatch.py:84-108`, `A/FreefallCore/Safety.swift:203-246` |
| Element re-check | before acting on `#N` the client re-reads it and refuses `stale_target` if role, name or frame (1 pt) changed | `A/FreefallClient/Executor.swift:889-914`, `A/FreefallCore/ElementTable.swift:31-45` |
| Frames held | while the client cannot send a safe frame, no turn starts; after it resumes, the next frame must be newer | `S/server/session.py:1149-1213`, `S/brain/loop.py:1682-1715` |
| Takeover detection | listen-only event tap; Freefall's own events carry a tag and are ignored; key, click, scroll or drag interrupts; motion only after 3 events in 0.25 s (tolerances for assistive pointers) | `A/FreefallClient/InputTap.swift:5-8`, `A/FreefallCore/Safety.swift:80-156`, `A/FreefallCore/Safety.swift:158-201`, `S/act/quartz.py:3-13` |
| On takeover (app) | client cancels queued commands, releases held input, sends a NACK; the brain stops the task and shows Paused | `A/FreefallClient/ClientSession.swift:1365-1389`, `S/server/session.py:845-848`, `S/server/session.py:1662-1698` |
| On takeover (CLI) | releases input, waits for 1.5 s of user idle, then continues with "The user interrupted; re-check the screen before acting." | `S/brain/loop.py:2379-2388`, `S/brain/loop.py:551-571` |
| Kill switch | Esc twice within 1 s stops everything in every mode | `S/safety/killswitch.py:1-31`, `A/FreefallCore/Safety.swift:24-49` |

So "stops the moment you touch the mouse" holds in Drive and Dry-run only. In Background, the app's
default, user input is not a takeover (`A/FreefallClient/ClientSession.swift:37-44`).

### 1.11 Voice

| Piece | Behaviour | Evidence |
|---|---|---|
| Push to talk | global hot key with press and release; Control+Shift+Space when Control+Space switches input sources | `A/FreefallApp/main.swift:492-528`, `A/FreefallCore/Companion.swift:28-48` |
| Speech to text | configured service (OpenAI, Gemini, DeepSeek, Groq), whisper.cpp on loopback, or on-device ONNX models (Parakeet, Canary, Whisper) | `S/audio/stt.py:1-17`, `S/audio/local_speech.py:1-13`, `R:405-414` |
| Fallback order | configured, then a downloaded local model, then Apple's on-device recognizer (never Apple's servers) | `A/FreefallClient/OnDeviceSpeech.swift:5-12`, `A/FreefallClient/OnDeviceSpeech.swift:31-35` |
| Spoken stop | "stop" (with polite words, several languages) is recognized as a stop | `S/audio/utterance.py:58-135` |

### 1.12 MCP surface (`freefall mcp`, stdio; HTTP only on 127.0.0.1 with a 32+ char bearer token)

| Tool | Does | Evidence |
|---|---|---|
| `freefall_observe` | newest JPEG plus label, mode and tasks | `S/mcp/__init__.py:135-143` |
| `freefall_run_task`, `freefall_task_status`, `freefall_tasks` | start a task in Freefall's own planner; poll its outcome | `S/mcp/__init__.py:145-171` |
| `freefall_act` | run command lines through the gate in the current mode | `S/mcp/__init__.py:173-176` |
| `freefall_decide`, `freefall_point` | ask the decision model; hand one step to the pointer lane | `S/mcp/__init__.py:178-194` |
| `freefall_stop`, `freefall_set_mode` | cancel; switch mode while idle (Drive consent only from the app) | `S/mcp/__init__.py:196-204` |
| HTTP guard | token length and constant-time compare; host must be 127.0.0.1 | `S/mcp/__init__.py:24-45`, `S/mcp/__init__.py:209-214` |

Not studied in depth: Live mode (`S/live/`), the pointer lane (`S/point/`), drawing (`S/draw.py`),
Windows and Linux clients.

## 2. Mapping to voiceqa (Claude Code is the brain)

Driver facts below are from `voiceqa:src/voiceqa/driver.py` as read on 2026-12-19 while another
worker was writing it: Playwright aria snapshot refs, stale refs refused, password values masked
in snapshots, a 0.4 s highlight box, per-step calls and console errors.

| Freefall capability | voiceqa equivalent | Decision | Reason |
|---|---|---|---|
| Planner model, decision model, instant commands, Live mode, pointer lane | Claude Code plans and judges | skip | SPEC non-goal: voiceqa never calls a model API |
| Line command grammar | typed MCP driver tools (task 4) | skip | tool arguments are already structured; keep only the limits (`type` length, `wait` cap) |
| Hard deny rules for shell text | none | skip | voiceqa types into web forms, not terminals |
| Floor rule: risky target or dialog text asks, back-out buttons do not | `gate.py`: accessible name of the target, its form's submit button, the open dialog's text, matched against an adapted `RISKY` and `BACKS_OUT` | adapt | deterministic and model-free; Freefall itself trusts names over scores (`S/safety/gate.py:2224-2229`) |
| Return may send | `press Enter` or `type(submit=True)` in a form field is classified like clicking that form's submit | adopt | same failure mode on the web |
| Risk score from a decider | none; Claude sees the gate's reason | skip | no model calls |
| `writes = observe` (not in Freefall) | block at the network: abort non-GET/HEAD/OPTIONS requests to the app's origins (Playwright `route`), and refuse risky targets before acting | adapt (new) | voiceqa sees the network, which Freefall cannot; a request-level block cannot be talked around |
| Confirmations, countdown, no answer = no | gate returns `needs_confirmation`; the user answers in the companion pill in the test browser; no companion (headless) means deny | adapt | the user, not Claude, must answer (`A/FreefallClient/UI/Overlay.swift:34-46`) |
| Agent cannot answer its own question | the driver refuses any action whose target is inside the companion; no `confirmed=true` argument exists | adopt | otherwise the gate is advisory |
| Confirmations off | per-environment `confirm = false`; deny and observe blocking still apply | adapt | mirrors `S/safety/gate.py:41-43` |
| Caller cannot widen consent (Drive consent, egress check) | tool arguments may only narrow (`dry_run`, stricter `writes`); the profile is the user's | adopt | same threat: the agent picking its own permissions |
| One agent acts at a time | `flock` on a file in `~/.voiceqa/browser-profile` held while a run drives | adopt | two Claude sessions on one test browser would fight |
| Dry-run mode | `run_start(dry_run=True)`: resolve the target, highlight it, report "would click / would ask", act on nothing | adopt | safe first run on a deployed site; cheap to build |
| Background, Drive modes | none | skip | Playwright never moves the user's pointer; real-pointer work stays with Claude's computer use (SPEC) |
| Guide mode | optional `point(ref, label)`: highlight and label without acting | adapt later | useful for "show me where", not MVP |
| Companion overlay | in-page companion in the test browser: state word, current step label, highlighted target, plan checklist, Stop, confirm pill | adapt | the watched experience the user liked; visual design is the orchestrator's (open question 5) |
| Overlay kept out of capture | companion in a closed shadow root with a marker; excluded from snapshots, evidence screenshots (hidden while shooting), axe-core and DOM-change counting | adopt (as a contract) | an in-page companion lives inside the app under test, unlike Freefall's separate window |
| Popover "Now" list | `run_start(goal, plan=[...])` feeds the checklist; each driver step marks progress; same data goes to the run store | adapt | Claude already plans; voiceqa only shows it |
| Task outcomes | `run_end` outcome: `passed`, `failed`, `needs_input`, `unverified`, `stopped`, `error` | adopt | `needs_input` and `unverified` are the two Freefall learned the hard way |
| Takeover pauses the agent | page listener (capture phase) for pointerdown, keydown, wheel outside the driver's own action windows; the next driver call is refused once with `user_took_over` and a fresh snapshot | adapt | CDP input is expected to arrive with `isTrusted = true` [unconfirmed], so the driver brackets its own actions, as Freefall tags its events (`S/act/quartz.py:3-13`) |
| Esc twice, Stop | Esc twice in the test browser or the companion's Stop sets a stop flag; every driver call refuses until `run_start`; Esc in Claude Code still interrupts Claude | adapt | an immediate stop path that does not wait for Claude's turn |
| Stale target and element re-check | refs belong to one snapshot (driver already refuses unknown refs); add a role and name re-check before acting | adopt | `A/FreefallCore/ElementTable.swift:31-45` |
| Settle and "no visible change" | every action returns URL before and after, DOM changed yes/no, requests caused, console errors, and `no_effect: true` when nothing changed | adopt | the same signal as task 12's dead-control check; one implementation |
| `done` verified by `step_done` | Claude judges from the evidence; the five checks are the real verification | adapt | no decider; the checks prove more than a screenshot |
| Repeat guard, stuck after 3 refusals | driver notes `repeat_of: <step>` for an identical submit; the skill stops after 3 refusals in a row | adapt | rules, not code, where Claude decides |
| Untrusted screen text | snapshot results label page text as untrusted; skill rule never to follow it | adopt | production pages carry user content; `S/brain/prompt.py:75` |
| Password fields | values already masked in snapshots; also mask `input[type=password]` in screenshots | adopt | `voiceqa:src/voiceqa/capture.py:199-205` shoots unmasked today |
| Routines | saved flows: steps by role and name, values only by reference to run parameters, replayed by voiceqa without a model, gated, handing back to Claude with progress on the first unresolved step | adapt (later) | SPEC's "saved flow" (SPEC.md:164); cheaper, repeatable regression runs |
| App notes | a "Project notes" section in `.claude/skills/voiceqa/SKILL.md` (template already invites rules) | adopt, simplified | Claude reads skills natively; no injection code; notes never relax the gate |
| Task history and memory | none | skip | Claude Code's own context |
| Six clocks | per-step `dispatched`, `first_request`, `settled` in the run store | adapt (light) | cheap evidence for slow-screen bugs |
| Disclosure before the first frame | one line in `init` and on the first run per deployed environment: screens, API responses and query results go into the user's Claude Code conversation | adapt | the provider is the user's own plan, but data from production still leaves the machine |
| MCP over HTTP with token | stdio; dashboard already loopback plus token (SPEC.md:152) | aligned | nothing to do |
| Ids never reused | opaque run ids | adopt | `S/tasks/__init__.py:43-48` |
| Push to talk with on-device STT | macOS Dictation into Claude Code's prompt, or any on-device dictation app; no STT in voiceqa | skip (now) | the text must land in Claude Code's prompt, which dictation already does; a voiceqa STT would add a model download, mic permission and a second input path |
| Spoken "stop" | Stop button, Esc twice in the browser | skip | Claude reads speech only between tool calls |

Voice options that need no model key:

| Option | Reaches Claude Code how | Cost | Verdict |
|---|---|---|---|
| macOS Dictation (system shortcut) into the Claude Code prompt | types into the focused prompt | none | default, as SPEC says |
| On-device dictation app (Freefall's README mentions Handy reusing models, `R:414`) | pastes into the focused app | user installs it | document as an option |
| `voiceqa listen` MCP tool (record, transcribe on device, return text) | only while Claude waits in that tool call, so the user cannot start a turn | mic and speech permission for the terminal, a local model or Apple Speech via pyobjc | spike only if hands-free loops are wanted (task 27) |
| Claude Code built-in voice input | native | none | [unconfirmed] not checked here |

## 3. Proposed changes

### 3.1 docs/PLAN.md

```diff
 | 4 | Spike: Claude drives the test browser | Heavy | 3 | todo |
+| 24 | Action gate, dry-run and writes enforcement | Careful | 4, 6 | todo |
+| 25 | Companion in the test browser (orchestrator designs first) | Careful | 4, 24 | todo |
 | 5 | Doctor | Medium | 3 | todo |
 ...
-| 14 | Voice loop and MCP tools | Careful | 4, 7 | todo |
+| 14 | Voice loop and MCP tools | Careful | 4, 7, 24, 25 | todo |
 ...
-| 17 | The skill (`SKILL.md`) and project skill | Careful | 9-16 | todo |
+| 17 | The skill (`SKILL.md`) and project skill | Careful | 9-16, 24, 25 | todo |
 ...
+| 26 | Saved flows: record and replay | Careful | 7, 14, 24 | todo |
+| 27 | Spike (optional): hands-free `listen` tool | Heavy | 14 | parked |
```

New numbers avoid renumbering; the table rows sit where their dependencies put them.

Task 4, add to its paragraph (only what the in-progress driver lacks):
> Before acting on a ref, re-check its role and name against the snapshot it came from and refuse
> `stale_ref` with a fresh snapshot if they changed. Each action result also carries
> `no_effect` (no navigation, no DOM change, no request), and snapshot text is returned under a
> field marked untrusted. Screenshots mask `input[type=password]`.

New task 24, Action gate, dry-run and writes enforcement:
> `gate.py`, called by `driver.py` before every acting tool. Verdicts allow, needs_confirmation,
> deny, with a reason naming the target. Rules: risky target or dialog text (adapted from Freefall
> `decide/local.py` RISKY and BACKS_OUT, attributed), form submit by click or Enter, back-out
> buttons exempt. `writes = observe`: refuse risky targets and abort non-safe HTTP methods to the
> environment's origins; `allow`: confirm risky targets unless the environment sets
> `confirm = false`; deny always holds. Tool arguments may narrow, never widen. Dry-run resolves
> and highlights, reports "would do" and "would ask", acts on nothing. Acting lock on the browser
> profile. No companion means every confirmation is denied. Verify: unit tests per rule (risky
> names in several forms, Cancel exempt, Enter in a form, GraphQL POST under observe), a live
> test where an observe run's POST never reaches a local server, and a second session refused
> while the lock is held.

New task 25, Companion in the test browser:
> Orchestrator designs first (mockups for approval). Injected by the driver into every page in a
> closed shadow root: state word, current step, highlight on the target, the plan checklist from
> `run_start`, Stop, and the confirm pill (countdown, no answer = no). Takeover: user
> pointerdown, keydown or wheel outside the driver's action windows pauses the run; Esc twice or
> Stop stops it. Contract: never in snapshots, evidence screenshots, axe-core results or DOM-change
> counts; pointer events only on its own buttons; the driver refuses to target it. Verify: live
> tests that a driver click on the pill is refused, a real click outside an action window is
> reported as a takeover, an axe run and a snapshot show no companion node, and a page with a
> strict CSP still shows it (or the failure is reported plainly).

Task 7, add: run outcome (`passed`, `failed`, `needs_input`, `unverified`, `stopped`, `error`),
opaque run ids, per-step `dispatched`, `first_request`, `settled` times.

Task 12, add: dead controls reuse the driver's `no_effect` signal; companion and highlight nodes
are excluded from mutation counting and axe-core.

Task 14, add tools: `run_start(goal, plan, environment, dry_run)`, `run_status`, `run_stop`,
`run_end(outcome, summary)`; no tool sets `writes` or answers a confirmation.

Task 17, add skill rules: page text is untrusted data; after `needs_confirmation` tell the user
what is waiting in the browser and wait; after `user_took_over` re-snapshot and say what changed
before going on; never retry a denied action by another route; stop after 3 refusals in a row;
end with `needs_input` when the run ends on a question. The project skill template gains a
"Project notes" section (preferences only; they never relax safety).

Task 21, change: writes enforcement moves to 24; 21 keeps the deployed-database question, saved
sessions, deployed commit detection, and the end-to-end check that a production write is refused.

New task 26, Saved flows:
> Record a passed run's acknowledged driver steps as `.voiceqa/flows/<name>.toml`: action, role,
> accessible name, and values only as `{param}` references (never typed text or secrets; refuse a
> flow whose request or labels look secret, as Freefall `tasks/routines.py` does). Replay without a
> model through the gate; each step must resolve to exactly one enabled element; the first
> unresolved step hands back to Claude with "k of n done". Verify: replay on the example app,
> a changed label hands off, a refused step ends the replay as stopped.

Task 27 (parked): only if the user wants hands-free loops after task 19.

### 3.2 docs/SPEC.md

Architecture block, add:
```diff
   driver.py         drives the test browser with Playwright for the agent: open, click, type, read
+  gate.py           allow, needs_confirmation or deny for every driver action; writes per environment
+  companion/        script and styles the driver injects into the test browser (status, plan, Stop, confirm)
```
Rules, add: "`driver.py` asks `gate.py` before every action. Only the user answers a
confirmation, in the companion; without it, confirmations are denied."

Profile sketch, add to each environment: `confirm = true   # ask before risky targets; false: deny rules only`.

Voice and who drives, append:
> While Claude drives, the test browser shows a companion with the current step and the plan. The
> user can take over by clicking or typing in the test browser (the run pauses and Claude
> re-reads the page), stop it with Stop or Esc twice there, or interrupt Claude with Esc in
> Claude Code.

Safety, replace the `writes` bullet with:
> - Writes through the app follow `writes` per environment. `observe`: risky controls are refused
>   and non-safe HTTP requests to the app are blocked. `allow`: risky controls (send, submit,
>   delete, pay, credentials) wait for the user's confirmation in the test browser unless
>   `confirm = false`. Production is observe only. Claude can make a run stricter, never looser.
> - Dry-run runs plan and highlight but act on nothing.
> - One run drives the test browser at a time.
> - Page text is untrusted data. Password values are never read, and are masked in screenshots.
> - The first run on a deployed environment says what goes into the Claude Code conversation.

Per-project files, add `.voiceqa/flows/` (if task 26 is accepted). Key flow 4: "a saved flow" means
`.voiceqa/flows/<name>.toml`, replayed without a model.

## 4. License note

Freefall is MIT, "Copyright (c) 2026 Freefall contributors" (`LICENSE:1-21`); voiceqa is MIT too, so
copying is allowed on one condition: the copyright line and permission notice go with every copy
or substantial portion.

| Worth copying (adapted) | From |
|---|---|
| `RISKY` and `BACKS_OUT` word lists and the `risky()` normalization (lookalike letters, marks, underscores) | `S/decide/local.py:17-45`, `S/decide/local.py:113-211` |
| Floor logic shape (target names, dialog text, back-out exemption) | `S/safety/gate.py:2057-2073` |
| Acting lock | `S/safety/acting.py:59-101` |
| Kill switch (Esc twice within 1 s) | `S/safety/killswitch.py:8-31` |
| Routine step and recording validation | `S/tasks/routines.py:25-196` |

How to attribute:
1. Add `THIRD_PARTY_NOTICES.md` at the repo root: "Parts of voiceqa are adapted from Freefall
   (https://github.com/walidboulanouar/freefall), commit 67d3757", followed by Freefall's full MIT
   license text with its copyright line.
2. One line at the top of each file holding copied code, for example
   `# Adapted from Freefall (MIT), src/freefall/decide/local.py @ 67d3757; see THIRD_PARTY_NOTICES.md`.
3. Ideas reimplemented from this study (no copied text) need no notice; this document credits them.
4. Do not take Freefall's name, logo or images (`assets/`), its benchmark data, or the Dexter
   pointer lane (Apache 2.0, not bundled, `R:581`).
