# EFS cost estimate for one user or folder

A Python tool that estimates the Amazon EFS cost of **one user, or one folder**, on a shared
EFS file system. Run it from a Jupyter notebook, a terminal or a scheduled job, and it prints a
month-to-date estimate for storage and, in Elastic throughput mode, for throughput.

It uses only the Python standard library, makes no network calls and needs no AWS permissions.

> **This is an estimate, not the bill.** AWS billing is the source of truth. See
> [Limitations](#limitations).

## Why this exists

Amazon EFS reports usage and cost for the whole file system. CloudWatch metrics have a single
`FileSystemId` dimension, and cost allocation tags apply to the file system, not to the people or
projects who share it. When several users share one file system (for example, data scientists in
notebooks on EC2 or Amazon EKS), a team that wants to show each user their own cost needs to
measure it from the user's side. This tool does that.

## What it measures

| Part | How it is measured | How it is priced |
|---|---|---|
| **Storage** | Walks the folder and sizes each object the way EFS meters it: the size EFS reports (data in 4 KiB steps) plus 2 KiB of metadata per object. | GB x the Standard storage price per GB-month, for the part of the month that has passed. |
| **Throughput** (Elastic mode) | Reads the NFS client counters in `/proc/self/mountstats` for the mount that holds the folder, and adds the change since the last run to monthly totals. | GB read x read price, plus GB written x write price. Data operations count at a 32 KiB minimum, metadata operations at 4 KiB. |

Throughput is attributed to a user only if the node serves **one user**. The counters belong to
the node, not to a user. On a node shared by several users, the storage figure is still correct,
but the throughput figure is the node's total.

## Quick start

Copy `efs_cost_estimate.py` to the machine and run it. There is nothing to install. See
[Where to put the script](#where-to-put-the-script) before you choose a folder.

### Where to put the script

Put `efs_cost_estimate.py` where only an administrator can write it: a Kubernetes ConfigMap
(mounted read-only), a root-owned folder such as `/opt/efs-cost-estimate`, or an installed
package (`pip install .`). Do not put it in a shared folder on EFS that other users can write:
anyone who can change the file can run code as every user who imports it. Python imports from the
current folder first, so this also applies to a notebook's folder.

Check the file against the SHA-256 checksum published for each release in the
[CHANGELOG](CHANGELOG.md):

```bash
sha256sum efs_cost_estimate.py
```

### In a notebook

```python
import efs_cost_estimate as efs

efs.show_efs_cost()  # estimate for the home folder (~)
efs.show_efs_cost(refresh=True)  # rescan storage now
data = efs.get_efs_cost()  # the same numbers as a dict
```

### From a terminal

```bash
python3 efs_cost_estimate.py                       # home folder
python3 efs_cost_estimate.py --path /mnt/efs/home/alice --refresh
```

### In a Kubernetes pod (EFS CSI driver)

Put the script in a ConfigMap, mount it in the pod next to the EFS volume, and run it in the pod:

```bash
kubectl create configmap efs-script --from-file=efs_cost_estimate.py
# mount the ConfigMap at /opt/script and the EFS volume at /data, then:
kubectl exec <pod> -- sh -c 'cd /opt/script && python3 efs_cost_estimate.py --path /data/home/alice'
```

The EFS CSI driver mounts file systems through a local proxy, so the mount appears with the device
name `127.0.0.1:/`. The tool finds the mount by the folder's mount point, so this works.

### Example output

```
EFS cost estimate for /data/home/alice
Region us-east-1 | Standard storage | Elastic throughput | month 2026-12 (UTC)
------------------------------------------------------------------------
STORAGE
  Current size                1.00 GB   (3 objects, scanned 2026-12-05 23:35 UTC)
  Full-month rate       $     0.30      ($0.30 per GB-month)
  Month to date         $     0.05      (current size x 16% of the month)

THROUGHPUT
  Read  (data + metadata)    1.000 GB billed   $   0.0300  ($0.03 per GB)
  Write (data + metadata)    1.000 GB billed   $   0.0600  ($0.06 per GB)
  Month to date         $     0.09      (counted since 2026-12-05)
------------------------------------------------------------------------
TOTAL MONTH TO DATE     $     0.14   (estimate)

Notes
  - Estimate only. The AWS bill is the source of truth.
  - Storage uses the current size for the whole month so far.
  - Throughput counts this node's activity from the first run of the month.
    That first run also includes everything since the node mounted the
    file system. Per-operation minimums and the metadata read/write split
    are approximated. Cross-AZ data transfer charges are not included.
```

## Settings

All settings have defaults, so the tool works with no options in us-east-1 with Elastic throughput.

| Command-line option | Python argument | Default | Meaning |
|---|---|---|---|
| `--path` | `path` | `~` | Folder to measure. Point it at a user's folder on the EFS mount. |
| `--refresh` | `refresh=True` | off | Rescan storage now instead of using the cached scan. |
| `--region` | `region` | `us-east-1` | Region the prices apply to. Shown in the report. |
| `--throughput-mode` | `throughput_mode` | `elastic` | `elastic`, `bursting` or `provisioned`. See [Supported setups](#supported-setups). |
| `--storage-price` | `prices={"storage_gb_month": ...}` | 0.30 | Standard storage, USD per GB-month. |
| `--read-price` | `prices={"read_gb": ...}` | 0.03 | Elastic throughput, USD per GB read. |
| `--write-price` | `prices={"write_gb": ...}` | 0.06 | Elastic throughput, USD per GB written. |
| `--state-file` | `state_file` | `~/.efs_cost_estimate.json` | Where running totals are kept. |
| `--max-scan-age-hours` | `max_scan_age_hours` | `6` | Reuse the last storage scan if it is newer than this. |
| `--version` | `efs.__version__` | | Print the version. |

Python options other than `path` are keyword-only, for example `efs.show_efs_cost(refresh=True)`.

### Prices for other Regions

The built-in prices are the On-Demand prices for **us-east-1** (EFS Regional, Standard storage,
Elastic throughput). Prices differ by Region. If you set `--region` to another Region without
passing prices, the report prints a warning.

To find the prices for your Region, use the [Amazon EFS pricing page](https://aws.amazon.com/efs/pricing/)
or the AWS Price List bulk file:

```
https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEFS/current/<region>/index.json
```

In that file, look for these usage types (the prefix depends on the Region, for example `USE1-` for
us-east-1 and `EUW1-` for eu-west-1):

* `<prefix>-TimedStorage-ByteHrs`: Standard storage, per GB-month.
* `<prefix>-ETDataAccess-Bytes`: Elastic throughput. There is one entry for reads and one for
  writes; the description tells them apart.

### Measuring other users' folders

Run the tool with the least privilege that can read the folder, for example a dedicated account
with read-only access through group permissions or an EFS access point. Do not run it as root over
folders that other users can write.

## Supported setups

| Setup | Status |
|---|---|
| Linux host or container with the folder on an EFS mount (NFS) | Supported |
| EFS Regional, **Standard** storage class | Supported |
| **Elastic** throughput mode | Supported: storage and throughput |
| **Bursting** throughput mode | Storage only. Bursting has no per-GB throughput charge, so none is estimated. |
| **Provisioned** throughput mode | Storage only. This mode is billed for the whole file system by MiB/s provisioned, not per GB transferred, so a per-user share needs an allocation rule that depends on your organization. |
| Infrequent Access and Archive storage classes (Lifecycle tiering) | Not supported. The storage price would be wrong for tiered data. |
| One Zone file systems | Not validated. You can pass your own prices. |
| One user per node (for the throughput figure) | Required. Shared multi-user nodes get a node-level throughput figure. |
| Windows and macOS | Not supported (the throughput counters are Linux only). |

The tool does not detect the throughput mode. You tell it with `--throughput-mode`.

## How it works

**Storage.** The tool walks the folder with `os.scandir` and, for each file, folder, symbolic link
and special file, adds the size that EFS reports in `st_blocks` plus 2 KiB of metadata. A file
with several hard links is stored once, so it is counted once. Symbolic links are not followed,
each folder is opened without following links and checked against what the listing saw (a folder
swapped for a link during the scan is skipped), and other file systems mounted below the folder
are skipped. The scan can be
slow on very large folders, so the result is cached (6 hours by default).

**Throughput.** For the mount that holds the folder, the tool reads the bytes the NFS client sent
to and received from the server, and the operation counts. It adds the change since the last run to
monthly totals saved in the state file. Counters restart at zero when a node reboots or the file
system is remounted, so the tool keeps a separate baseline for each node and treats a counter that
went down as a reset. The totals restart each calendar month (UTC).

**Per-operation minimums.** In Elastic mode, EFS meters data operations at a minimum of 32 KiB and
metadata operations at a minimum of 4 KiB. The tool applies these minimums to the operation counts.

**Month to date.** The storage figure assumes the folder's current size for the whole part of the
month that has passed, because the tool does not track how the size changed during the month.

## Accuracy and validation

The counting logic was compared with Amazon CloudWatch and with the file system's reported size in
us-east-1, in Elastic mode, with sequential 1 MiB direct I/O of 0.5 to 1.8 GiB per run:

| Environment | Measurement | Result |
|---|---|---|
| Amazon EC2 (Amazon Linux 2023, Python 3.9), EFS mounted with `amazon-efs-utils` | Data read, data written | Within 0.1% of CloudWatch `DataReadIOBytes` and `DataWriteIOBytes` |
| | Storage | Equal to the file system `SizeInBytes` |
| | Unmount and remount during the test | Totals kept and not double counted |
| Amazon EKS pod (EFS CSI driver, Python 3.12), plain and TLS mounts | Data read | Within 0.05% of CloudWatch |
| | Data written | CloudWatch was about 2% lower than the tool's figure in one run; the cause is not known. The tool errs on the high side. |
| | Storage | Equal to `SizeInBytes` |
| | Two pods on one node | Each pod reported only its own activity |

Version 1.1.0 was also run end to end on Amazon EC2 with Python 3.9 and Python 3.12: all 44 tests pass on both, and the report for a 1 GiB write and 1 GiB read matched CloudWatch within 0.1%.

Treat the numbers above as a guide to the size of the
difference you may see, not as a guarantee. Reproduce a comparison for your own workload before
you rely on the figures.

## Limitations

* It is an **estimate**. The AWS bill is the source of truth.
* Per-operation minimums are applied to the operation counts, not to each operation. The split of
  NFS operations into metadata reads and writes is an approximation, because AWS does not publish
  which operation counts as which.
* Cross-AZ data transfer charges, replication, backups, and Infrequent Access or Archive access
  charges are not included.
* Throughput counts the node's activity from the first run in a month, and that first run includes
  everything since the node mounted the file system.
* The tool counts what the NFS client sends to the server. Reads served from the client's page
  cache do not reach EFS and are not counted, which matches how EFS bills.
* Folders or files that the user cannot read are left out of the storage figure, and the report
  says how many.
* Two runs at the same moment can overwrite each other's state file update. The next run corrects
  the totals from the counters.

## Using the figures

The estimate is measured from the user's side. The tool runs as the user and keeps its totals in a
file in the user's home folder, so the user can change its inputs: they can edit the state file,
or remove read permission from their own folders (the report then warns that some folders could
not be read).

Use the figures to show users their own cost (showback). Do not use them to charge teams
(chargeback) unless you measure independently: run the tool from an account the user cannot
influence, and keep the state file in a folder the user cannot write (`--state-file`). See
[Measuring other users' folders](#measuring-other-users-folders).

## Security and privacy

* No network calls, no subprocesses, no AWS API calls and no credentials.
* It reads the folder you point it at, `/proc/self/mountstats`, `/proc/sys/kernel/random/boot_id`
  and its own state file. It writes only the state file, with owner-only permissions (mode 0600),
  through a temporary file that is then renamed.
* The state file is treated as untrusted input. It is size-limited (1 MB) and every field is
  validated for type and range before use. A corrupted or tampered file is ignored, not trusted.
  It is opened once, must be a regular file and is read only up to the size limit, so a FIFO, a
  device or a growing file cannot make the run hang or read without limit.
* Text from the file system (paths, error messages) has control characters, Unicode bidirectional
  and invisible format characters replaced before it is printed, so a crafted folder name cannot
  inject terminal escape sequences or display as a different path.
* The storage scan does not follow symbolic links, including a folder swapped for a link during
  the scan.
* Prices, the Region and the throughput mode are validated, including rejecting `NaN`, negative
  and infinite prices.
* The state file contains folder paths and usage totals. Do not share it if the paths are
  sensitive.

To report a security issue, see [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications).

## Running the tests and checks

The unit and robustness tests use only the standard library:

```bash
python3 -m unittest discover -s tests -v
```

The repository is also checked with these tools, configured in `pyproject.toml`:

```bash
python3 -m pip install ruff mypy bandit pylint flake8 pydocstyle detect-secrets pip-audit
ruff check . && ruff format --check .
mypy --strict efs_cost_estimate.py
bandit -r efs_cost_estimate.py -c pyproject.toml
pylint efs_cost_estimate.py
flake8 --max-line-length 100 --max-complexity 10 efs_cost_estimate.py
pydocstyle efs_cost_estimate.py
detect-secrets scan --all-files
pip-audit .
```

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| "Not available: the folder is not on an NFS (EFS) mount" | The folder is not on EFS, or the tool runs in a place that cannot see the mount. Run it where the file system is mounted, and check the path. |
| "Not available: /proc/self/mountstats is not available on this system" | Not Linux. The throughput part needs Linux. |
| Throughput stays at 0.000 GB | There was no I/O that reached EFS since the last run. Reads served from the page cache are not counted. |
| "Region is ... but some prices are the us-east-1 defaults" | Pass prices for your Region. See [Prices for other Regions](#prices-for-other-regions). |
| "N folder(s) or file(s) could not be read" | The user cannot read part of the folder. The storage figure is low by that amount. |
| "Could not save the state file" | The state file's folder is not writable. Use `--state-file` to choose another location. Totals do not carry over until it can be saved. |
| Numbers differ from the bill | Expected within the limits above. Compare with CloudWatch for the same period, and see [Limitations](#limitations). |

## Contributing

See [CONTRIBUTING](CONTRIBUTING.md). This project follows the
[Amazon Open Source Code of Conduct](CODE_OF_CONDUCT.md).

## License

This project is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
