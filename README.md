# block-bench

A lightweight Linux CLI for benchmarking block storage (especially network-attached volumes), testing stock vs. tuned PostgreSQL throughput, and spotting block-layer latency spikes with eBPF.

![Block Bench demo](assets/demo.gif)

## What it does

- **Raw storage baseline (`fio`)** — Runs four `libaio` direct-I/O workloads (`randread_qd1`, `randread_qd32`, `wal_sync_write`, and `seqwrite_128k`), compares actual IOPS against Little's Law p50 expectations to highlight tail-latency loss, and plots the results in the terminal.
- **PostgreSQL benchmark (`pgbench`)** — Auto-scales a `pgbench_test` database to ~2.5× system RAM, benchmarks stock PostgreSQL, applies network-storage tuning (`shared_buffers`, `effective_io_concurrency`, `wal_compression`, `commit_delay`, etc.), benchmarks again, and restores your original config afterward.
- **eBPF block-layer spike analysis (`bpftrace`)** — Traces slow block requests (`>= 20ms` by default) on the target device, flags broad stalls vs. hot 4 MiB chunks, lists the slowest LBAs (including disk-wide `FLUSH` ops), and plots spikes over time.
- **Checkpoint, resume, and re-render** — Saves progress after every phase to a `.bbench` file so you can `Ctrl-C` and `--resume` later, or re-render reports anytime with `--report` (no `sudo` needed).

## Requirements

- **Linux** with Python 3.10+
- `fio` (required for `raw` / `all` modes)
- `bpftrace` (optional — enables eBPF spike analysis; automatically skipped if not installed)
- PostgreSQL with `pgbench` and `systemd` (only required for `pg` / `all` modes)
- `sudo` / root privileges when running benchmarks (not required for `--report`)

## Setup

Clone the repo and run the setup script (supports Debian/Ubuntu, Fedora/RHEL/Rocky/Alma, Arch, openSUSE, and Alpine):

```bash
git clone git@github.com:ultran1te/block-bench.git
cd block-bench

./block-setup.sh          # installs fio, bpftrace, PostgreSQL, and .venv
# or skip PostgreSQL if you only need raw storage benchmarks:
./block-setup.sh --no-pg
```

Or set up the Python environment manually:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Usage

Run a raw storage benchmark (default):

```bash
sudo .venv/bin/python block_bench.py --device /dev/sdb
```

Run both raw `fio` and PostgreSQL (`pgbench`) suites:

```bash
sudo .venv/bin/python block_bench.py --type all --device /dev/sdb --runtime 30
```

Compare results against expected SLA targets:

```bash
sudo .venv/bin/python block_bench.py --device /dev/sdb \
  --expected-write-mb 250 \
  --expected-iops 3000
```

Resume an interrupted run (opens an interactive arrow-key picker if multiple `.bbench` files exist):

```bash
sudo .venv/bin/python block_bench.py --resume
```

Re-render a saved report without `sudo` (works on any wide terminal, >= 150 cols for side-by-side charts):

```bash
.venv/bin/python block_bench.py --report
```

## Options

| Flag | Default | Description |
| --- | --- | --- |
| `--type {raw,pg,all}` | `raw` | Which benchmark suite to run |
| `--device PATH` | `/dev/sdb` | Target block device |
| `--mount PATH` | `/mnt/pgdata` | Mountpoint metadata recorded in the checkpoint |
| `--runtime SEC` | `20` | Duration in seconds per benchmark phase |
| `--threshold-ms MS` | `20` | Latency threshold for eBPF slow I/O logging |
| `--expected-write-mb MB` | — | Optional sequential write SLA target (MiB/s) |
| `--expected-iops IOPS` | — | Optional sync-write SLA target (IOPS) |
| `--pg-scale N` | auto (~2.5× RAM) | Override `pgbench` scale factor |
| `--skip-ebpf` | off | Disable `bpftrace` tracing |
| `--resume [FILE]` | — | Resume from a `.bbench` checkpoint (auto-discovers if omitted) |
| `--report [FILE]` | — | Re-render report from a `.bbench` checkpoint (no `sudo` required) |

## Safety notes

- **Mounted vs. unmounted devices:** If `--device` is mounted, `block_bench.py` runs `fio` against a temporary file (`.blockbench_fio.tmp`) on that mountpoint and deletes it when done. If `--device` is **not** mounted, `fio` writes directly to the raw block device — only target a scratch/non-production volume.
- **PostgreSQL mode:** Drops and recreates a database named `pgbench_test`, temporarily changes settings via `ALTER SYSTEM`, and restarts `postgresql`. Original settings are restored via `ALTER SYSTEM RESET ALL` in a `finally` block. Do not run `--type pg` or `--type all` against a production database instance.

## Output files

Each run creates two files in the current working directory:

- `blockbench_<timestamp>.bbench` — JSON checkpoint containing run config, completed steps, and raw/`pgbench` results.
- `blockbench_<timestamp>_slow_io.csv` — Raw eBPF slow I/O samples (`ts_ns,lba,bytes,op,lat_ms`).

## License

Licensed under the [Apache License 2.0](LICENSE).
