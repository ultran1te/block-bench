#!/usr/bin/env python3
import argparse
import collections
import csv
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import termios
import time
import tty
from datetime import datetime
from pathlib import Path

import plotext as plt
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

console = Console()


# -----------------------------
# Helpers & Arrow-Key Selector
# -----------------------------
def get_kernel_dev_t(device_path: str) -> int:
    st = os.stat(device_path)
    return (os.major(st.st_rdev) << 20) | os.minor(st.st_rdev)


def is_device_mounted(device_path: str) -> str | None:
    real_dev = os.path.realpath(device_path)
    with open("/proc/mounts", "r") as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2 and os.path.realpath(parts[0]) == real_dev:
                return parts[1]
    return None


def get_ram_gb() -> float:
    with open("/proc/meminfo", "r") as f:
        for line in f:
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) / (1024 * 1024)
    return 4.0


def select_bbench_interactive(files: list[Path]) -> Path:
    """Zero-dependency arrow-key selector for up to 99 .bbench files."""
    files = files[:99]
    idx = 0

    def summarize(p: Path) -> str:
        try:
            d = json.loads(p.read_text())
            status = "DONE" if d.get("completed") else "INCOMPLETE"
            done_steps = len(d.get("completed_steps", []))
            return f"{p.name}  [{status} | type={d.get('type', '?')} | {done_steps} steps done]"
        except Exception:
            return f"{p.name}  [unreadable]"

    labels = [summarize(f) for f in files]
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)

    try:
        tty.setraw(fd)
        while True:
            sys.stdout.write("\r\033[2J\033[H")
            sys.stdout.write("Select a .bbench file (Up/Down arrows, Enter to confirm, q to quit):\r\n\r\n")
            for i, label in enumerate(labels):
                prefix = "> " if i == idx else "  "
                highlight = "\033[7m" if i == idx else ""
                reset = "\033[0m" if i == idx else ""
                sys.stdout.write(f"{prefix}{highlight}{i + 1:2d}. {label}{reset}\r\n")
            sys.stdout.flush()

            ch = sys.stdin.read(1)
            if ch in ("\r", "\n"):
                return files[idx]
            if ch in ("q", "\x03"):
                sys.stdout.write("\r\nAborted.\r\n")
                sys.exit(0)
            if ch == "\x1b":
                seq = sys.stdin.read(2)
                if seq == "[A":
                    idx = (idx - 1) % len(files)
                elif seq == "[B":
                    idx = (idx + 1) % len(files)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        sys.stdout.write("\n")


def resolve_bbench_path(arg_val: str) -> Path:
    if arg_val == "AUTO":
        found = sorted(Path.cwd().glob("*.bbench"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not found:
            console.print("[red]No .bbench files found in current directory.[/red]")
            sys.exit(1)
        return found[0] if len(found) == 1 else select_bbench_interactive(found)
    chosen = Path(arg_val)
    if not chosen.exists():
        console.print(f"[red]Checkpoint file not found: {chosen}[/red]")
        sys.exit(1)
    return chosen


# -----------------------------
# Checkpoint State Manager
# -----------------------------
class BenchState:
    def __init__(self, path: Path, data: dict):
        self.path = path
        self.data = data

    @classmethod
    def create_new(cls, args) -> "BenchState":
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = Path.cwd() / f"blockbench_{ts}.bbench"
        csv_path = Path.cwd() / f"blockbench_{ts}_slow_io.csv"
        data = {
            "version": 1,
            "created_at": ts,
            "type": args.type,
            "device": args.device,
            "mount": args.mount,
            "runtime": args.runtime,
            "threshold_ms": args.threshold_ms,
            "pg_scale": args.pg_scale,
            "slow_io_csv": str(csv_path),
            "completed": False,
            "completed_steps": [],
            "raw_results": {},
            "pg_results": {},
        }
        st = cls(path, data)
        st.save()
        return st

    @classmethod
    def load(cls, path: Path) -> "BenchState":
        return cls(path, json.loads(path.read_text()))

    def save(self):
        tmp = self.path.with_suffix(".bbench.tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)

    def is_done(self, step: str) -> bool:
        return step in self.data["completed_steps"]

    def mark_done(self, step: str):
        if step not in self.data["completed_steps"]:
            self.data["completed_steps"].append(step)
        self.save()


# -----------------------------
# eBPF Sidecar Tracer
# -----------------------------
class BpfTracer:
    def __init__(self, device: str, threshold_ms: int, out_csv: Path, enabled: bool = True):
        self.device = device
        self.threshold_ms = threshold_ms
        self.out_csv = out_csv
        self.enabled = enabled and (shutil.which("bpftrace") is not None)
        self.proc = None
        self.file_handle = None

    def __enter__(self):
        if not self.enabled:
            return self
        dev_t = get_kernel_dev_t(self.device)
        script = f"""
        tracepoint:block:block_rq_issue /args->dev == {dev_t}/ {{
            @start[args->sector, args->nr_sector] = nsecs;
        }}
        tracepoint:block:block_rq_complete /@start[args->sector, args->nr_sector]/ {{
            $lat_ms = (nsecs - @start[args->sector, args->nr_sector]) / 1000000;
            if ($lat_ms >= {self.threshold_ms} && $lat_ms < 30000) {{
                printf("%llu,%llu,%u,%s,%llu\\n", nsecs, args->sector, args->nr_sector * 512, args->rwbs, $lat_ms);
            }}
            delete(@start[args->sector, args->nr_sector]);
        }}
        END {{
            clear(@start);
        }}
        """
        write_header = not self.out_csv.exists() or self.out_csv.stat().st_size == 0
        self.file_handle = open(self.out_csv, "a")
        if write_header:
            self.file_handle.write("ts_ns,lba,bytes,op,lat_ms\n")
            self.file_handle.flush()
        self.proc = subprocess.Popen(
            ["bpftrace", "-q", "-e", script],
            stdout=self.file_handle,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(1.0)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.proc:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.file_handle:
            self.file_handle.close()


# -----------------------------
# Raw FIO Benchmarks
# -----------------------------
def run_fio_job(name: str, target: str, rw: str, bs: str, iodepth: int, size: str, runtime: int, fsync: int = 0) -> dict:
    cmd = [
        "fio",
        f"--name={name}",
        f"--filename={target}",
        "--ioengine=libaio",
        "--direct=1",
        f"--rw={rw}",
        f"--bs={bs}",
        f"--iodepth={iodepth}",
        f"--size={size}",
        f"--runtime={runtime}",
        "--time_based",
        "--group_reporting",
        "--output-format=json",
    ]
    if fsync:
        cmd.append(f"--fsync={fsync}")

    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    job = data["jobs"][0]
    mode = "read" if "read" in rw else "write"
    stats = job[mode]
    pcts = stats.get("clat_ns", {}).get("percentile", {})

    p50_ms = pcts.get("50.000000", 0) / 1e6
    p95_ms = pcts.get("95.000000", 0) / 1e6
    p99_ms = pcts.get("99.000000", 0) / 1e6
    iops = stats.get("iops", 0.0)
    bw_mb = stats.get("bw_bytes", 0.0) / (1024 * 1024)
    littles_expected_iops = (iodepth / (p50_ms / 1000.0)) if p50_ms > 0 else 0.0

    return {
        "name": name,
        "qd": iodepth,
        "iops": iops,
        "bw_mb": bw_mb,
        "p50_ms": p50_ms,
        "p95_ms": p95_ms,
        "p99_ms": p99_ms,
        "littles_expected_iops": littles_expected_iops,
    }


def run_raw_suite(state: BenchState):
    device = state.data["device"]
    runtime = state.data["runtime"]
    mounted_at = is_device_mounted(device)
    cleanup_file = None

    if mounted_at:
        target = str(Path(mounted_at) / ".blockbench_fio.tmp")
        cleanup_file = Path(target)
        console.print(f"[yellow]Device {device} is mounted at {mounted_at}; running fio against {target} to protect filesystem.[/yellow]")
    else:
        target = device

    jobs = [
        ("randread_qd1", "randread", "4k", 1, "2G", 0),
        ("randread_qd32", "randread", "4k", 32, "2G", 0),
        ("wal_sync_write", "write", "4k", 1, "512M", 1),
        ("seqwrite_128k", "write", "128k", 16, "2G", 0),
    ]

    try:
        for name, rw, bs, qd, size, fsync in jobs:
            step = f"fio:{name}"
            if state.is_done(step):
                console.print(f"[dim]Skipping completed step: {step}[/dim]")
                continue
            console.print(f"[cyan]Running fio:[/cyan] {name} (bs={bs}, qd={qd}, {runtime}s)...")
            state.data["raw_results"][name] = run_fio_job(name, target, rw, bs, qd, size, runtime, fsync)
            state.mark_done(step)
    finally:
        if cleanup_file and cleanup_file.exists():
            try:
                cleanup_file.unlink()
            except OSError:
                pass


# -----------------------------
# Postgres / pgbench Suite
# -----------------------------
def run_psql(sql: str):
    subprocess.run(["sudo", "-u", "postgres", "psql", "-c", sql], check=True, stdout=subprocess.DEVNULL)


def run_pgbench(clients: int, threads: int, runtime: int) -> dict:
    cmd = ["sudo", "-u", "postgres", "pgbench", "-c", str(clients), "-j", str(threads), "-T", str(runtime), "pgbench_test"]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    out = res.stdout

    tps_match = re.search(r"tps = ([\d.]+)", out)
    lat_match = re.search(r"latency average = ([\d.]+) ms", out)
    return {
        "tps": float(tps_match.group(1)) if tps_match else 0.0,
        "lat_avg_ms": float(lat_match.group(1)) if lat_match else 0.0,
    }


def run_pg_suite(state: BenchState):
    runtime = state.data["runtime"]
    scale = state.data.get("pg_scale")
    if scale is None:
        scale = max(50, int((get_ram_gb() * 2.5 * 1024) / 15))
        state.data["pg_scale"] = scale
        state.save()

    if not state.is_done("pg:init"):
        console.print(f"[cyan]Initializing pgbench_test (scale={scale}, ~{scale * 15 / 1024:.1f} GB)...[/cyan]")
        subprocess.run(["sudo", "-u", "postgres", "dropdb", "--if-exists", "pgbench_test"], check=True)
        subprocess.run(["sudo", "-u", "postgres", "createdb", "pgbench_test"], check=True)
        subprocess.run(["sudo", "-u", "postgres", "pgbench", "-i", "-s", str(scale), "pgbench_test"], check=True, stdout=subprocess.DEVNULL)
        state.data["pg_results"]["scale"] = scale
        state.mark_done("pg:init")
    else:
        console.print("[dim]Skipping completed step: pg:init[/dim]")

    if not state.is_done("pg:stock"):
        console.print(f"[cyan]Running Stock Postgres pgbench ({runtime}s)...[/cyan]")
        state.data["pg_results"]["stock"] = run_pgbench(clients=16, threads=4, runtime=runtime)
        state.mark_done("pg:stock")
    else:
        console.print("[dim]Skipping completed step: pg:stock[/dim]")

    if not state.is_done("pg:tuned"):
        console.print("[cyan]Applying Network-Storage Postgres tuning...[/cyan]")
        tuning_applied = False
        try:
            tuning_sql = [
                "ALTER SYSTEM SET shared_buffers = '1GB';",
                "ALTER SYSTEM SET effective_io_concurrency = 32;",
                "ALTER SYSTEM SET wal_compression = 'lz4';",
                "ALTER SYSTEM SET max_wal_size = '4GB';",
                "ALTER SYSTEM SET checkpoint_completion_target = 0.9;",
                "ALTER SYSTEM SET commit_delay = 1000;",
                "ALTER SYSTEM SET commit_siblings = 4;",
            ]
            for stmt in tuning_sql:
                try:
                    run_psql(stmt)
                    tuning_applied = True
                except subprocess.CalledProcessError:
                    if "lz4" in stmt:
                        run_psql("ALTER SYSTEM SET wal_compression = 'pglz';")
                        tuning_applied = True
                    else:
                        raise

            subprocess.run(["sudo", "systemctl", "restart", "postgresql"], check=True)
            time.sleep(2)

            console.print(f"[cyan]Running Tuned Postgres pgbench ({runtime}s)...[/cyan]")
            state.data["pg_results"]["tuned"] = run_pgbench(clients=16, threads=4, runtime=runtime)
            state.mark_done("pg:tuned")
        finally:
            if tuning_applied:
                console.print("[dim]Restoring stock Postgres configuration...[/dim]")
                try:
                    run_psql("ALTER SYSTEM RESET ALL;")
                    subprocess.run(["sudo", "systemctl", "restart", "postgresql"], check=True)
                except subprocess.CalledProcessError as e:
                    console.print(f"[yellow]Warning: failed to reset Postgres config cleanly: {e}[/yellow]")
    else:
        console.print("[dim]Skipping completed step: pg:tuned[/dim]")


# -----------------------------
# Analysis, Plots & Report
# -----------------------------
def load_slow_ios(csv_path: Path) -> list[dict]:
    if not csv_path.exists():
        return []
    rows = []
    with open(csv_path, "r") as f:
        for r in csv.DictReader(f):
            try:
                lat_ms = float(r["lat_ms"])
                if lat_ms >= 30000:
                    continue
                rows.append({
                    "ts_ns": int(r["ts_ns"]),
                    "lba": int(r["lba"]),
                    "bytes": int(r["bytes"]),
                    "op": r["op"].strip(),
                    "lat_ms": lat_ms,
                })
            except (ValueError, KeyError, TypeError):
                continue
    return rows


def build_iops_plot(raw_results: list[dict], width: int, height: int) -> Panel | None:
    if not raw_results or not hasattr(plt, "multiple_bar"):
        return None
    try:
        plt.clear_figure()
        plt.theme("clear")
        names = [r["name"] for r in raw_results]
        actuals = [round(r["iops"], 1) for r in raw_results]
        cap = max(actuals) * 2.5 if actuals else 1000
        expecteds = [round(min(r["littles_expected_iops"], cap), 1) for r in raw_results]

        plt.multiple_bar(
            names,
            [actuals, expecteds],
            labels=["Actual IOPS", "Expected IOPS (p50, capped)"],
            color=["green", "yellow"],
        )
        plt.plotsize(width, height)
        ansi = plt.build()
        return Panel(Text.from_ansi(ansi), title="Actual vs. p50-Expected IOPS", border_style="dim")
    except Exception as e:
        return Panel(f"[yellow]Plot skipped: {e}[/yellow]", title="IOPS Chart", border_style="dim")


def build_spikes_plot(slow_ios: list[dict], threshold_ms: int, width: int, height: int) -> Panel | None:
    if not slow_ios or not hasattr(plt, "scatter"):
        return None
    try:
        t0 = slow_ios[0]["ts_ns"]
        xs = [(r["ts_ns"] - t0) / 1e9 for r in slow_ios]
        ys = [r["lat_ms"] for r in slow_ios]

        plt.clear_figure()
        plt.theme("clear")
        plt.scatter(xs, ys, marker="braille", color="cyan")
        plt.xlabel("Elapsed Time (s)")
        plt.ylabel("Latency (ms)")
        plt.plotsize(width, height)
        ansi = plt.build()
        return Panel(Text.from_ansi(ansi), title=f"Latency Spikes Over Time (>= {threshold_ms}ms)", border_style="dim")
    except Exception as e:
        return Panel(f"[yellow]Plot skipped: {e}[/yellow]", title="Latency Spikes", border_style="dim")


def render_side_by_side(left_renderables: list, right_panel: Panel | None):
    if not right_panel or console.width < 150:
        for item in left_renderables:
            console.print(item)
        if right_panel:
            console.print(right_panel)
        return

    left_stack = Table.grid(padding=(1, 0))
    for item in left_renderables:
        left_stack.add_row(item)

    grid = Table.grid(expand=True, padding=(0, 2))
    grid.add_column(ratio=55)
    grid.add_column(ratio=45)
    grid.add_row(left_stack, right_panel)
    console.print(grid)


def render_report(state: BenchState, args):
    raw_map = state.data.get("raw_results", {})
    raw_results = list(raw_map.values())
    pg_results = state.data.get("pg_results", {})
    slow_ios = load_slow_ios(Path(state.data["slow_io_csv"]))
    threshold_ms = state.data["threshold_ms"]

    chart_w = max(55, int(console.width * 0.42) - 4) if console.width >= 150 else min(85, console.width - 6)

    console.rule("[bold green]Block Bench — Storage & Postgres Report[/bold green]")

    left_top = []

    # 1. Raw Baseline Table
    if raw_results:
        t = Table(title="Raw Storage Baseline (fio)")
        t.add_column("Workload", style="cyan")
        t.add_column("QD", justify="right")
        t.add_column("Actual IOPS", justify="right", style="green")
        t.add_column("Expected (p50)", justify="right", style="yellow")
        t.add_column("Tail Loss", justify="right", style="red")
        t.add_column("BW (MiB/s)", justify="right")
        t.add_column("p50 (ms)", justify="right")
        t.add_column("p99 (ms)", justify="right", style="magenta")

        for r in raw_results:
            exp = r["littles_expected_iops"]
            loss = f"-{((exp - r['iops']) / exp * 100):.1f}%" if exp > 0 and exp > r["iops"] else "0.0%"
            t.add_row(
                r["name"], str(r["qd"]), f"{r['iops']:,.1f}", f"{exp:,.1f}",
                loss, f"{r['bw_mb']:.2f}", f"{r['p50_ms']:.2f}", f"{r['p99_ms']:.2f}",
            )
        left_top.append(t)

    # 2. Throughput & Postgres Summary
    exp_table = Table(title="Throughput & Postgres Summary")
    exp_table.add_column("Metric", style="cyan")
    exp_table.add_column("Baseline / Target", justify="right")
    exp_table.add_column("Actual", justify="right", style="green")
    exp_table.add_column("Delta", justify="right", style="yellow")

    if args.expected_write_mb and "seqwrite_128k" in raw_map:
        act = raw_map["seqwrite_128k"]["bw_mb"]
        delta = ((act - args.expected_write_mb) / args.expected_write_mb) * 100
        exp_table.add_row("Seq Write Throughput (SLA)", f"{args.expected_write_mb:.1f} MiB/s", f"{act:.2f} MiB/s", f"{delta:+.1f}%")

    if args.expected_iops and "wal_sync_write" in raw_map:
        act = raw_map["wal_sync_write"]["iops"]
        delta = ((act - args.expected_iops) / args.expected_iops) * 100
        exp_table.add_row("Sync Write IOPS (SLA)", f"{args.expected_iops:,.1f} IOPS", f"{act:,.1f} IOPS", f"{delta:+.1f}%")

    if "stock" in pg_results and "tuned" in pg_results:
        stock_tps = pg_results["stock"]["tps"]
        tuned_tps = pg_results["tuned"]["tps"]
        gain = ((tuned_tps - stock_tps) / stock_tps * 100) if stock_tps > 0 else 0.0
        exp_table.add_row("Postgres TPS (Stock vs Tuned)", f"{stock_tps:,.1f} TPS (stock)", f"{tuned_tps:,.1f} TPS (tuned)", f"{gain:+.1f}%")

        if "wal_sync_write" in raw_map and raw_map["wal_sync_write"]["iops"] > 0:
            ceil = raw_map["wal_sync_write"]["iops"]
            exp_table.add_row("PG Stock vs Raw QD=1 Sync", f"{ceil:,.1f} IOPS", f"{stock_tps:,.1f} TPS", f"{(stock_tps / ceil):.1f}x (group commit)")
            exp_table.add_row("PG Tuned vs Raw QD=1 Sync", f"{ceil:,.1f} IOPS", f"{tuned_tps:,.1f} TPS", f"{(tuned_tps / ceil):.1f}x (group commit)")

    if exp_table.row_count > 0:
        left_top.append(exp_table)

    iops_panel = build_iops_plot(raw_results, width=chart_w, height=18)
    render_side_by_side(left_top, iops_panel)

    # 3. Block-Layer Spike Analysis
    console.rule("[bold yellow]Block-Layer Spike Analysis (eBPF)[/bold yellow]")
    if not slow_ios:
        console.print(Panel(f"No I/Os exceeded {threshold_ms}ms (or eBPF tracing was skipped).", title="Findings"))
        return

    sec_buckets = collections.defaultdict(set)
    t0 = slow_ios[0]["ts_ns"]
    for r in slow_ios:
        sec = int((r["ts_ns"] - t0) // 1e9)
        chunk_4mb = (r["lba"] * 512) // (4 * 1024 * 1024)
        sec_buckets[sec].add(chunk_4mb)

    wide_stalls = [s for s, chunks in sec_buckets.items() if len(chunks) >= 3]
    chunk_hits = collections.Counter((r["lba"] * 512) // (4 * 1024 * 1024) for r in slow_ios)
    top_chunk, top_chunk_count = chunk_hits.most_common(1)[0]
    top_chunk_share = (top_chunk_count / len(slow_ios)) * 100

    findings = [f"Slow I/Os (>= {threshold_ms}ms): [bold]{len(slow_ios)}[/bold]"]
    if wide_stalls:
        findings.append(
            f"[yellow]Broad stalls:[/yellow] {len(wide_stalls)} 1s windows hit >=3 distinct 4MB ranges "
            "(points to network congestion, throttling, or noisy neighbor)."
        )
    if top_chunk_share >= 35.0 and len(chunk_hits) > 1:
        findings.append(
            f"[red]Hot 4MB range:[/red] chunk #{top_chunk} accounts for {top_chunk_share:.1f}% of slow I/Os "
            "(points to a hot or degraded backend disk/replica)."
        )
    if len(findings) == 1:
        findings.append("Spikes were spread out with no single dominant time burst or 4MB hotspot.")

    findings_panel = Panel("\n".join(findings), title="Findings", border_style="yellow")

    lba_stats = collections.defaultdict(lambda: {"count": 0, "max_ms": 0.0, "op": ""})
    for r in slow_ios:
        entry = lba_stats[r["lba"]]
        entry["count"] += 1
        entry["max_ms"] = max(entry["max_ms"], r["lat_ms"])
        entry["op"] = r["op"]

    top_lbas = sorted(lba_stats.items(), key=lambda x: (x[1]["max_ms"], x[1]["count"]), reverse=True)[:10]
    lba_table = Table(title="Slowest LBAs (Top 10)")
    lba_table.add_column("LBA (Sector)", justify="right", style="cyan")
    lba_table.add_column("4MB Chunk", justify="right")
    lba_table.add_column("Op", justify="center")
    lba_table.add_column("Hits", justify="right")
    lba_table.add_column("Max (ms)", justify="right", style="red")

    for lba, st in top_lbas:
        if lba == 0:
            lba_table.add_row("FLUSH", "disk-wide", st["op"], str(st["count"]), f"{st['max_ms']:.1f}")
        else:
            chunk_id = (lba * 512) // (4 * 1024 * 1024)
            lba_table.add_row(str(lba), str(chunk_id), st["op"], str(st["count"]), f"{st['max_ms']:.1f}")

    spikes_panel = build_spikes_plot(slow_ios, threshold_ms, width=chart_w, height=20)
    render_side_by_side([findings_panel, lba_table], spikes_panel)


# -----------------------------
# Main Entrypoint
# -----------------------------
def main():
    parser = argparse.ArgumentParser(description="Block Bench — Network Block Storage & Postgres Diagnostic CLI")
    parser.add_argument("--type", choices=["raw", "pg", "all"], default="raw", help="Benchmark mode")
    parser.add_argument("--device", default="/dev/sdb", help="Target block device (default: /dev/sdb)")
    parser.add_argument("--mount", default="/mnt/pgdata", help="Mountpoint for Postgres data")
    parser.add_argument("--runtime", type=int, default=20, help="Seconds per benchmark phase (default: 20)")
    parser.add_argument("--threshold-ms", type=int, default=20, help="eBPF slow I/O threshold in ms (default: 20)")
    parser.add_argument("--expected-write-mb", type=float, default=None, help="Expected/SLA sequential write MiB/s")
    parser.add_argument("--expected-iops", type=float, default=None, help="Expected/SLA sync-write IOPS")
    parser.add_argument("--pg-scale", type=int, default=None, help="Override pgbench scale factor")
    parser.add_argument("--skip-ebpf", action="store_true", help="Disable bpftrace LBA tracing")
    parser.add_argument("--resume", nargs="?", const="AUTO", default=None, metavar="BBENCH_FILE", help="Resume a .bbench file (auto-discovers in CWD if omitted)")
    parser.add_argument("--report", nargs="?", const="AUTO", default=None, metavar="BBENCH_FILE", help="Re-render report from a .bbench file (no sudo required)")
    args = parser.parse_args()

    # Report-only mode (no sudo needed)
    if args.report is not None:
        state = BenchState.load(resolve_bbench_path(args.report))
        render_report(state, args)
        return

    if os.geteuid() != 0:
        console.print("[red]Please run with sudo (required for raw fio, bpftrace, and postgres restarts).[/red]")
        sys.exit(1)

    state = None
    try:
        if args.resume is not None:
            state = BenchState.load(resolve_bbench_path(args.resume))
            console.print(f"[green]Resuming checkpoint:[/green] {state.path.name} ({len(state.data['completed_steps'])} steps already done)")
        else:
            unfinished = []
            for p in sorted(Path.cwd().glob("*.bbench"), key=lambda x: x.stat().st_mtime, reverse=True):
                try:
                    if not json.loads(p.read_text()).get("completed"):
                        unfinished.append(p.name)
                except Exception:
                    continue
            if unfinished:
                console.print(Panel(
                    f"Found unfinished checkpoint(s) in this directory: [bold]{', '.join(unfinished[:5])}[/bold]\n"
                    "Tip: Run with [cyan]--resume[/cyan] next time to pick up where you left off. Starting a fresh run now...",
                    title="Resume Available",
                    border_style="yellow",
                ))
            state = BenchState.create_new(args)
            console.print(f"[dim]Checkpoint file: {state.path.name}[/dim]")

        run_type = state.data["type"]
        csv_path = Path(state.data["slow_io_csv"])

        with BpfTracer(state.data["device"], state.data["threshold_ms"], csv_path, enabled=not args.skip_ebpf):
            if run_type in ("raw", "all"):
                run_raw_suite(state)
            if run_type in ("pg", "all"):
                run_pg_suite(state)

        state.data["completed"] = True
        state.save()

        render_report(state, args)
        console.print(f"\n[dim]Checkpoint: {state.path.name} | eBPF CSV: {csv_path.name}[/dim]")
    except KeyboardInterrupt:
        console.print()
        if state is not None:
            console.print(Panel(
                f"Benchmark interrupted. Progress saved to [bold]{state.path.name}[/bold].\n"
                f"Resume anytime with: [cyan]sudo .venv/bin/python {Path(sys.argv[0]).name} --resume {state.path.name}[/cyan]",
                title="Interrupted",
                border_style="yellow",
            ))
        else:
            console.print("[yellow]Aborted.[/yellow]")
        sys.exit(130)


if __name__ == "__main__":
    main()
