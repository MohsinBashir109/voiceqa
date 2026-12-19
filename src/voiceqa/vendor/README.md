# Vendored files

`axe.min.js` is axe-core 4.14.1 by Deque Systems, unmodified, from the npm package
`axe-core@4.14.1` (registry integrity
`sha512-FHfa+lmNjQZfJz1q8wKqIDwC6DExcHt/pkjNQb09a3NPjCKg2rhu5qb2S4r76ASyFNNtuFooJpZe37OgudVGtQ==`,
file sha256 `29348999450cdf2849a8e70b7912fc2da85a849da39c0d0d5394f51d4a9ed95c`).

It is licensed under the Mozilla Public License 2.0 (`axe-core.LICENSE`); the third-party
notices it carries are in `axe-core.LICENSE-3RD-PARTY.txt`. The source code is at
https://github.com/dequelabs/axe-core (tag `v4.14.1`).

voiceqa only injects it into the page under test (`checks/ui.py`); it is never run elsewhere.
To update: `npm pack axe-core@<version>`, check the integrity, copy `axe.min.js` and both
license files, and update this note.
