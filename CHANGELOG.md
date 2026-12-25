# Changelog

## 1.1.1

Security fixes from the application security review. No change to settings, output or the state
file format.

* The state file is opened once, must be a regular file and is read only up to the 1 MB limit, so
  a FIFO, a device or a file that grows during the read cannot make a run hang or exhaust memory.
* Very large integers in the state file are treated as invalid instead of raising
  `OverflowError`. Very large integer prices or scan ages raise `ValueError`.
* Printed text also replaces Unicode bidirectional, invisible format and line separator
  characters, so a crafted folder name cannot display as a different path.
* The storage scan opens each folder without following symbolic links and checks that it is the
  folder that was listed, so a folder swapped for a link during the scan is skipped.
* A file with several hard links is counted once, as EFS stores it once.
* README: new sections on where to install the script, using the figures (showback, not
  chargeback) and measuring other users' folders.
* CONTRIBUTING: the vulnerability reporting link uses HTTPS.

SHA-256 of `efs_cost_estimate.py`:
`c2e7453775c05a24de3652596b0fd914e3ba88fdf08aa5c537192fe6f963421c`

## 1.1.0

Initial public release.

* Per-user (or per-folder) Amazon EFS cost estimate for a shared file system, from a notebook, a
  terminal or a scheduled job.
* Storage: sizes the folder the way EFS meters it and prices it per GB-month.
* Throughput (Elastic mode): reads the NFS client counters in `/proc/self/mountstats`, keeps a
  baseline per node so remounts and restarts are handled, and prices reads and writes per GB.
* `throughput_mode` setting: `elastic` (default), `bursting` (storage only) and `provisioned`
  (storage only, with an explanation).
* `region` and price overrides, with a warning when prices may not match the Region.
* Warnings for unreadable folders and for folders that are not on an NFS mount.
* The state file is size-limited and fully validated; displayed text has control characters
  removed.
