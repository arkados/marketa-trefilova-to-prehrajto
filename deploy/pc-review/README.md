# Marketa review queue on the PC

The PC services `marketa-collect.service` and `marketa-review.service` run
`~/.local/lib/marketa-review/review.py`. Install the checked-out version of
`review.py` at that path. On first use the script adds its local tables and
keeps existing leases and decisions.

## Pausing local review

The presence of `~/.local/state/marketa-review/paused` stops collection and
dispatch even if a service is started manually. A stale batch request returns
an empty list. Writes are refused and the read-only report remains available.
The marker belongs to this queue only and survives script upgrades. Existing
cases and decisions are preserved. Keep the collector timer disabled while
paused. Only after an explicit request to resume, remove this marker and
enable the timer again. Server uploads are controlled separately.

## Batch selection

Films that have never been assigned are picked first. Previously assigned
films rotate by lease age across all their case sequences, including when a
rejected answer opens a new case. Ties retain the existing priorities.
Running `review.py batch BATCH` records a fingerprint of each returned
case. Once its lease expires, an unchanged case stays pending and is
skipped by dispatch. A changed payload, a reopened case or a new sequence
is eligible again. Unread batches remain eligible after their lease expires.
Reads from before this version could not be recorded and might recur once.
A reported finding leaves the case pending without publishing a server decision.

Use `review.py keep BATCH` with a JSON array on standard input. Each entry
contains the assigned `film_id`, `seq` and a nonempty `finding`. The usual
`review.py report` displays findings for current pending cases.

For open cases without a language, collection checks the title cache and
backlog from the same Git revision as the case. Matching film ID, title,
year and TMDB source allow the collector to fill the original title and
language and include the English alias in `search_titles`. Search these
aliases with and without the year alongside the original case names.
Conflicting or unavailable metadata leaves the server payload intact.
This enrichment is local and does not change the case sequence or decision.
