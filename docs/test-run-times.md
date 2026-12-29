# Test run times

Append-only log of non-live test suite wall times. Add rows only at the end;
never edit or remove earlier rows. Record a run with
`uv run python scripts/record_test_times.py --note "..."` (all suites) or
`--suite root` for one suite. The `root` suite is the coverage gate's command
(`-n auto --maxprocesses=4 --dist=worksteal --cov`, live and performance
excluded); each `tth-*` row is that split's `uv run pytest -q`. Wall seconds
include `uv run` start-up. Machine: 12th Gen Intel i7-12700K (20 threads),
WSL2, unless the note says otherwise.

| Date (UTC) | Commit | Suite | Tests passed | Wall (s) | Note |
| --- | --- | --- | --- | --- | --- |
| 2026-11-15 19:58 | 2168073+dirty | root | 1667 | 31.7 | baseline before optimizing |
| 2026-11-15 19:58 | 2168073+dirty | tth-antigravity | 187 | 3.1 | baseline before optimizing |
| 2026-11-15 19:58 | 2168073+dirty | tth-claude | ? | 12.3 | baseline before optimizing |
| 2026-11-15 19:58 | 2168073+dirty | tth-codex | 166 | 3.2 | baseline before optimizing |
| 2026-11-15 19:58 | 2168073+dirty | tth-cursor | 172 | 2.2 | baseline before optimizing |
| 2026-11-15 19:58 | 2168073+dirty | tth-grok | ? | 4.1 | baseline before optimizing |
| 2026-11-15 19:58 | 2168073+dirty | tth-muse | 130 | 2.4 | baseline before optimizing |
| 2026-11-15 19:58 | 2168073+dirty | tth-opencode | 217 | 10.8 | baseline before optimizing |
| 2026-11-15 19:58 | 2168073+dirty | tth-prime-agent | 83 | 1.5 | baseline before optimizing |
| 2026-11-15 19:58 | 2168073+dirty | tth-types | 156 | 0.5 | baseline before optimizing |
| 2026-11-15 19:58 | 2168073+dirty | total (serial) | | 71.8 | baseline before optimizing |
| 2026-11-15 20:00 | 2168073+dirty | tth-claude | 319 | 12.4 | baseline before optimizing (re-run: the first rows' summary was not parsed) |
| 2026-11-15 20:00 | 2168073+dirty | tth-grok | 220 | 3.9 | baseline before optimizing (re-run: the first rows' summary was not parsed) |
| 2026-11-15 20:00 | 2168073+dirty | total (serial) | | 16.3 | baseline before optimizing (re-run: the first rows' summary was not parsed) |
| 2026-11-15 20:54 | 08e034b+dirty | root | 1666 | 67.5 | after optimizing; machine loaded by another session (loadavg 31.77 at start) |
| 2026-11-15 20:54 | 08e034b+dirty | tth-antigravity | 187 | 11.8 | after optimizing; machine loaded by another session (loadavg 31.77 at start) |
| 2026-11-15 20:54 | 08e034b+dirty | tth-claude | 319 | 9.1 | after optimizing; machine loaded by another session (loadavg 31.77 at start) |
| 2026-11-15 20:54 | 08e034b+dirty | tth-codex | 169 | 14.1 | after optimizing; machine loaded by another session (loadavg 31.77 at start) |
| 2026-11-15 20:54 | 08e034b+dirty | tth-cursor | 172 | 7.2 | after optimizing; machine loaded by another session (loadavg 31.77 at start) |
| 2026-11-15 20:54 | 08e034b+dirty | tth-grok | 220 | 7.9 | after optimizing; machine loaded by another session (loadavg 31.77 at start) |
| 2026-11-15 20:54 | 08e034b+dirty | tth-muse | 130 | 10.1 | after optimizing; machine loaded by another session (loadavg 31.77 at start) |
| 2026-11-15 20:54 | 08e034b+dirty | tth-opencode | 218 | 11.0 | after optimizing; machine loaded by another session (loadavg 31.77 at start) |
| 2026-11-15 20:54 | 08e034b+dirty | tth-prime-agent | 83 | 6.0 | after optimizing; machine loaded by another session (loadavg 31.77 at start) |
| 2026-11-15 20:54 | 08e034b+dirty | tth-types | 156 | 2.7 | after optimizing; machine loaded by another session (loadavg 31.77 at start) |
| 2026-11-15 20:54 | 08e034b+dirty | total (serial) | | 147.4 | after optimizing; machine loaded by another session (loadavg 31.77 at start) |
| 2026-11-15 21:30 | 08e034b (unoptimized) | root | 1670 | 94.2 / 70.9 | same-load A/B, loadavg 44-50: HEAD as committed, two runs; user CPU 176 s / 123 s |
| 2026-11-15 21:30 | 08e034b+dirty | root | 1666 | 55.8 / 73.8 | same-load A/B, interleaved with the row above; user CPU 84 s / 90 s |
| 2026-11-15 21:40 | 08e034b (unoptimized) | tth-claude | 319 | 30.5 | same-load A/B, loadavg 55; user CPU 9.8 s |
| 2026-11-15 21:40 | 08e034b+dirty | tth-claude | 319 | 16.3 | same-load A/B, loadavg 55; user CPU 6.2 s |
| 2026-11-15 21:40 | 08e034b (unoptimized) | tth-opencode | 217 | 23.0 | same-load A/B, loadavg 47; user CPU 6.4 s |
| 2026-11-15 21:40 | 08e034b+dirty | tth-opencode | 218 | 11.3 | same-load A/B, loadavg 45; user CPU 4.0 s |
| 2026-12-29 21:12 | 11940b2 | command processor | 70 | 9.35 | Isolated review workspace, focused pytest run with the existing virtualenv, production replacement waits |
| 2026-12-29 21:12 | 11940b2+dirty | command processor | 78 | 3.75 | Isolated review workspace, focused pytest run with the existing virtualenv, replacement waits intercepted |
