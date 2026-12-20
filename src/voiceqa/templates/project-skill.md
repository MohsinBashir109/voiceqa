---
name: voiceqa
description: This project's voiceqa setup. Use together with the voiceqa plugin skill whenever testing this app by voice ("/voiceqa watch", "test this page", "watch me"), checking that its screens, API and database agree, or turning a bug found here into a regression test or ticket.
---

# voiceqa in $project

Follow the voiceqa plugin skill for how to test; this file only says where things are and what is
special about this project.

## Where things live

- `.voiceqa/profile.toml`: the environments (URL, `database` local, ask or none, `writes` allow,
  test-accounts or observe), the local database, the e2e command and the bug sinks.
  `voiceqa init` never writes a database on its own: the user names the local one.
- `.voiceqa/catalog/fields/`: field maps from screen to API to database.
- `.voiceqa/catalog/rules/`: this app's rules; proposed until the user accepts each by id.
- `.voiceqa/known-answers/`: signed-off cases, the only proof a calculation is correct.
  Unsigned snapshots wait in `.voiceqa/known-answers/snapshots/`.
- `.voiceqa/bugs/`: bug reports. Run evidence is kept outside the project, in
  `~/Desktop/voiceqa-runs/` (or `VOICEQA_RUNS_DIR`).

## Environments

The names and URLs are in `.voiceqa/profile.toml`; `voiceqa init` writes `dev` for the local app.
A deployed environment stays `writes = "observe"` with `database = "none"`, and never loosens.
Only a local database is read (loopback, unix socket or sqlite file), and only the one the user
named as this project's local database.

## How to start

Say or type `/voiceqa watch`, then what to test, for example "open the orders and check the
totals". `/voiceqa check <flow>` runs the same without speech.

## Project notes

Add rules specific to this project below: screens to skip, test accounts the user logs in with
(never their passwords), data that must not be touched. Notes never relax the plugin skill's
safety rules.
