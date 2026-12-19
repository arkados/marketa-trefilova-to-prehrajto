# Marketa review queue on the PC

The PC services `marketa-collect.service` and `marketa-review.service` run
`~/.local/lib/marketa-review/review.py`. Install the checked-out version of
`review.py` at that path. The collector adds the local findings table on first
use and keeps existing leases and decisions.

Films that have never been assigned are picked first. Previously assigned
films rotate by lease age across all their case sequences, including when a
rejected answer opens a new case. Ties retain the existing priorities. A
reported finding leaves the case eligible for future review without
publishing a server decision.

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
