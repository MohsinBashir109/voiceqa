---
name: voiceqa
description: This project's voiceqa setup. Use together with the voiceqa plugin skill whenever testing this app by voice, checking that its screens, API and database agree, or turning a bug found here into a regression test or ticket.
---

# voiceqa in $project

This project's voiceqa profile lives in `.voiceqa/`:

- `.voiceqa/profile.toml`: environments, database, e2e runner and bug sinks.
- `.voiceqa/catalog/`: screens, field maps, SQL and rules learned so far.
- `.voiceqa/known-answers/`: signed-off cases, the only proof a calculation is correct.

Follow the voiceqa plugin skill for how to test. Add rules specific to this project below.
