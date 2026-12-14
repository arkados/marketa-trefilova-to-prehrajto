# Forpsi deployment (uploaders-2)

Production runs on the Forpsi server `uploaders-2` as three instances of
`marketa-trefilova-to-prehrajto@.service`: `prepare` (catalog, titles and source
verification), `continuous` (transfers to Prehraj.to) and `repair` (replacement
sources). The host also runs the FastShare films uploader (`uploaders-films2`),
which keeps CPU priority; this pipeline streams media and needs no local disk
beyond its clones.

GitHub `main` remains the only durable state. Each pass of `run` fetches the
newest checkpoint (shallow), resets its clone to it, and the pipeline pushes its
own checkpoints as before, so the ledger, identities and deduplication are the
same as on Actions. Each pass sets its own `GITHUB_RUN_ID` (`forpsi-…`), so leases
of a crashed pass are released by the next one.

Setup:

- System user `marketa-sync` with home `/var/lib/marketa-trefilova-to-prehrajto`,
  a repository deploy key with write access and the GitHub host key verified
  against the GitHub Meta API.
- Three shallow clones of `main` in the home directory, named `prepare`,
  `continuous` and `repair`, each with a checkpoint commit identity.
- The project with the `whisper` and `visual` extras in
  `/opt/marketa-trefilova-to-prehrajto/venv`; FFmpeg and Tesseract (`ces`, `eng`)
  on the host; `run` in `/opt/marketa-trefilova-to-prehrajto`; the unit template in
  `/etc/systemd/system`.
- `runtime.env.example` filled in as `/etc/marketa-trefilova-to-prehrajto/runtime.env`
  (root, 0600). FastShare is Markéta's own account; never another uploader's.

Switching hosts: set the repository variable `AUTOMATION_ENABLED` to `false`,
disable the `continuous-upload`, `prepare-sources` and `repair-missing-sources`
workflows and wait until none of their runs is active before enabling the
services. Never run both places against the same Prehraj.to account. To go back,
stop and disable the three services first.
