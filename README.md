# block-bench

Linux CLI for benchmarking block storage. Runs raw `fio` workloads (4k random read, sync WAL writes, 128k sequential writes), optionally compares stock vs. tuned PostgreSQL with `pgbench`, and traces slow block-layer I/O spikes with `bpftrace`. Progress checkpoints after every step so you can `Ctrl-C` and resume, or re-render reports later without `sudo`.

![block-bench demo](assets/demo.gif)

## Install

Works on Debian/Ubuntu, Fedora/RHEL/Rocky/Alma, Arch, openSUSE, and Alpine:

```bash
curl -fsSL https://raw.githubusercontent.com/ultran1te/block-bench/main/block-setup.sh | bash
```

Skip PostgreSQL if you only need raw `fio` benchmarks:

```bash
curl -fsSL https://raw.githubusercontent.com/ultran1te/block-bench/main/block-setup.sh | bash -s -- --no-pg
```

## Usage

```bash
# Raw fio baseline on /dev/sdb (default: 20s per phase, 20ms eBPF threshold)
sudo .venv/bin/python block_bench.py --device /dev/sdb

# Full raw + stock/tuned Postgres run (30s per phase)
sudo .venv/bin/python block_bench.py --type all --device /dev/sdb --runtime 30

# Check against SLA targets
sudo .venv/bin/python block_bench.py --device /dev/sdb --expected-write-mb 250 --expected-iops 3000

# Resume an interrupted run (arrow-key picker if multiple .bbench files exist)
sudo .venv/bin/python block_bench.py --resume

# Re-render a saved report (no sudo needed; >=150 cols for side-by-side charts)
.venv/bin/python block_bench.py --report
```

## Options

```text
--type {raw,pg,all}      Benchmark mode (default: raw)
--device PATH            Target block device (default: /dev/sdb)
--mount PATH             Postgres data mountpoint metadata (default: /mnt/pgdata)
--runtime SEC            Seconds per benchmark phase (default: 20)
--threshold-ms MS        eBPF slow I/O threshold in ms (default: 20)
--expected-write-mb MB   Expected/SLA sequential write MiB/s
--expected-iops IOPS     Expected/SLA sync-write IOPS
--pg-scale N             Override pgbench scale factor (default: ~2.5x RAM)
--skip-ebpf              Disable bpftrace LBA tracing
--resume [BBENCH_FILE]   Resume a .bbench checkpoint (auto-discovers if omitted)
--report [BBENCH_FILE]   Re-render report from a .bbench file (no sudo required)
```

## Notes

- **Mounted vs. unmounted devices:** If `--device` is mounted, `fio` runs against a temporary `.blockbench_fio.tmp` file on the mountpoint and deletes it when done. If `--device` is **not** mounted, `fio` writes directly to the raw block device — only target a scratch volume.
- **Postgres mode:** Drops/recreates a `pgbench_test` database and temporarily modifies settings via `ALTER SYSTEM` (restored via `ALTER SYSTEM RESET ALL` when finished). Don't run `--type pg` or `--type all` on a production instance.

## License

[Apache 2.0](LICENSE) — do whatever you want with it, it's just a shitty tool anyway.
