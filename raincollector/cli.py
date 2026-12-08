"""SSH-friendly CLI for viewing rain history, validating config, and checking SSE health."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from pathlib import Path
import sys
from typing import List, Optional
from zoneinfo import ZoneInfo

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from raincollector.api.sse_client import check_sse_stream
from raincollector.config import ConfigError, ConfigManager
from raincollector.storage.history import HistoryStorage, RainEventRecord

STATUS_STYLES = {
    "CONFIRMED": "[bold green]CONFIRMED[/bold green]",
    "PARTIAL": "[bold magenta]PARTIAL[/bold magenta]",
    "SKIPPED": "[yellow]SKIPPED[/yellow]",
    "ERROR": "[bold red]ERROR[/bold red]",
    "PENDING": "[cyan]PENDING[/cyan]",
}


def _format_timestamp(iso_str: str, tz_name: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_str)
        if tz_name and tz_name.lower() != "local":
            dt = dt.astimezone(ZoneInfo(tz_name))
        else:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return iso_str[:19]


def _resolve_root(config_arg: str) -> tuple[Path, Path]:
    cfg_path = Path(config_arg)
    if cfg_path.is_absolute():
        return cfg_path.parent, cfg_path
    root = Path.cwd()
    return root, root / cfg_path


def _load_manager(config_arg: str) -> tuple[Path, ConfigManager]:
    root, cfg_path = _resolve_root(config_arg)
    example_path = root / "config.example.yaml"
    return root, ConfigManager(
        config_path=cfg_path,
        example_path=example_path if example_path.exists() else None,
    )


def render_stats(
    console: Console,
    history: HistoryStorage,
    hours: Optional[float],
    status: str,
    limit: Optional[int],
    tz_name: str,
) -> None:
    """Render summary metrics and recent rain table to the terminal."""
    summary = history.get_summary(hours=hours, limit=limit)
    rains: List[RainEventRecord] = history.query_recent_rains(
        hours=hours,
        status=status,
        limit=limit,
    )
    attempts_map = history.get_account_attempts_for_rains([r.id for r in rains])

    if hours is not None and limit is not None:
        window_label = f"last {hours:g}h (max {limit})"
    elif hours is not None:
        window_label = f"last {hours:g}h"
    elif limit is not None:
        window_label = f"last {limit} rain(s)"
    else:
        window_label = "all time"

    summary_text = (
        f"[bold]Window:[/bold] {window_label}   "
        f"[bold]Total:[/bold] {summary.total_rains}   "
        f"[bold green]Confirmed:[/bold green] {summary.confirmed}   "
        f"[bold magenta]Partial:[/bold magenta] {summary.partial}   "
        f"[yellow]Skipped:[/yellow] {summary.skipped}   "
        f"[bold red]Errors:[/bold red] {summary.errors}\n"
        f"[bold]Total Scrap Seen:[/bold] {summary.total_scrap_seen:.2f}"
    )
    console.print(Panel(summary_text, title="RainCollector Summary", border_style="cyan"))

    if not rains:
        console.print(f"[dim]No rain events recorded for {window_label} (filter={status}).[/dim]")
        return

    table = Table(
        box=box.SIMPLE_HEAVY,
        show_header=True,
        header_style="bold white",
        padding=(0, 1),
        expand=False,
    )
    table.add_column("ID", style="dim", justify="right", no_wrap=True)
    table.add_column("Time", no_wrap=True)
    table.add_column("Dur", justify="right", no_wrap=True)
    table.add_column("Scrap", justify="right", no_wrap=True)
    table.add_column("Usr", justify="right", no_wrap=True)
    table.add_column("Ch/Roll", justify="right", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Details / Short Log", overflow="fold")

    for rec in rains:
        time_disp = _format_timestamp(rec.started_at, tz_name)
        if len(time_disp) == 19 and time_disp[4] == "-":
            time_disp = time_disp[5:16]  # MM-DD HH:MM fits 80-col SSH terminals
        dur_disp = f"{rec.duration_s:.0f}s" if rec.duration_s is not None else "-"
        chance_disp = f"{rec.chance * 100:.0f}%" if rec.chance is not None else "-"
        roll_disp = f"{rec.roll:.2f}" if rec.roll is not None else "-"
        prob_disp = f"{chance_disp}/{roll_disp}"
        status_disp = STATUS_STYLES.get(rec.status.upper(), rec.status)

        details = rec.summary or ""
        acc_rows = attempts_map.get(rec.id, [])
        if acc_rows and len(acc_rows) > 1:
            acc_parts = [
                f"{a.profile_name}={a.status}"
                + (f" ({a.error_short})" if a.error_short else "")
                for a in acc_rows
            ]
            details = f"{details} [{', '.join(acc_parts)}]" if details else ", ".join(acc_parts)
        elif acc_rows and len(acc_rows) == 1 and acc_rows[0].error_short and not details:
            details = f"{acc_rows[0].profile_name}: {acc_rows[0].error_short}"

        table.add_row(
            str(rec.id),
            time_disp,
            dur_disp,
            f"{rec.scrap:.2f}",
            str(rec.users),
            prob_disp,
            status_disp,
            details or "-",
        )

    console.print(table)


def cmd_stats(args: argparse.Namespace, console: Console) -> int:
    root, manager = _load_manager(args.config)
    try:
        cfg = manager.load()
        db_path = Path(cfg.storage.history_db)
        if not db_path.is_absolute():
            db_path = root / db_path
        tz_name = cfg.rain.timezone
    except ConfigError as exc:
        console.print(f"[bold red]Config error:[/bold red] {exc}")
        db_path = root / "data/history.db"
        tz_name = "local"

    history = HistoryStorage(db_path)

    # Resolve window selection:
    # - --all: no time cutoff, optional --last/--limit
    # - --last / -n without --hours: exact last N rains regardless of age
    # - --hours without --last: last H hours (default limit 200 unless --limit given)
    # - default (neither flag): last 24h (max 50 rows)
    count_limit = args.last if args.last is not None else args.limit
    if args.all:
        effective_hours = None
        effective_limit = count_limit
    elif args.last is not None and args.hours is None:
        effective_hours = None
        effective_limit = args.last
    elif args.hours is not None:
        effective_hours = args.hours
        effective_limit = count_limit
    else:
        effective_hours = 24.0
        effective_limit = count_limit if count_limit is not None else 50

    render_stats(
        console=console,
        history=history,
        hours=effective_hours,
        status=args.status,
        limit=effective_limit,
        tz_name=tz_name,
    )
    return 0


def cmd_config(args: argparse.Namespace, console: Console) -> int:
    _, manager = _load_manager(args.config)
    try:
        cfg = manager.load()
    except ConfigError as exc:
        console.print(f"[bold red]Invalid config ({manager.config_path}):[/bold red] {exc}")
        return 1

    info = (
        f"[bold]Config Path:[/bold] {manager.config_path}\n"
        f"[bold]SSE URL:[/bold] {cfg.sse.url} (heartbeat timeout {cfg.sse.heartbeat_timeout_s}s)\n"
        f"[bold]Rain:[/bold] min_scrap={cfg.rain.min_scrap}, duration={cfg.rain.duration_s}s, tz={cfg.rain.timezone}\n"
        f"[bold]Delays:[/bold] reaction={cfg.delays.reaction_range_s}, "
        f"long_chance={cfg.delays.long_delay_chance:.2f}, "
        f"long={cfg.delays.long_delay_range_s}, short_page={cfg.delays.short_page_delay_range_s}\n"
        f"[bold]Retries:[/bold] page_sessions={cfg.retries.page_sessions}, "
        f"attempts_per_page={cfg.retries.attempts_per_page}, "
        f"cf_timeout={cfg.retries.cloudflare_timeout_s}s, post_timeout={cfg.retries.post_check_timeout_s}s"
    )
    console.print(Panel(info, title="Configuration Valid", border_style="green"))

    table = Table(title="Chance Schedule", box=box.SIMPLE_HEAVY)
    table.add_column("Time Range", style="cyan")
    table.add_column("Thresholds (min scrap -> probability)")
    for time_range, thresholds in cfg.chances.items():
        formatted = ", ".join(
            f"{k:g}: {v * 100:.0f}%" for k, v in sorted(thresholds.items(), key=lambda x: x[0])
        )
        table.add_row(time_range, formatted)
    console.print(table)
    return 0


def cmd_sse_check(args: argparse.Namespace, console: Console) -> int:
    _, manager = _load_manager(args.config)
    try:
        cfg = manager.load()
        url = cfg.sse.url
    except ConfigError as exc:
        console.print(f"[bold red]Config error:[/bold red] {exc}")
        return 1

    console.print(f"Checking SSE stream at [cyan]{url}[/cyan] (timeout {args.timeout}s)...")
    ok, message = asyncio.run(check_sse_stream(url, timeout_s=args.timeout))
    if ok:
        console.print(f"[bold green]OK:[/bold green] {message}")
        return 0
    console.print(f"[bold red]FAILED:[/bold red] {message}")
    return 1


def cmd_run(args: argparse.Namespace) -> int:
    from main import run_collector

    try:
        asyncio.run(run_collector(config_path=args.config))
    except KeyboardInterrupt:
        pass
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rainctl",
        description="RainCollector CLI for inspecting stats, validating config, and checking SSE.",
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to YAML configuration file (default: config.yaml)",
    )

    subparsers = parser.add_subparsers(dest="command")

    stats_parser = subparsers.add_parser(
        "stats", aliases=["list"], help="Show rain events and stats table"
    )
    stats_parser.add_argument(
        "-H",
        "--hours",
        type=float,
        default=None,
        help="Lookback window in hours (default: 24 when --last/--all are not set)",
    )
    stats_parser.add_argument(
        "-n",
        "--last",
        "--count",
        dest="last",
        type=int,
        default=None,
        help="Show the last N rain events regardless of time window (or within --hours)",
    )
    stats_parser.add_argument(
        "--all",
        action="store_true",
        help="Show all recorded rain events without a time cutoff",
    )
    stats_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional maximum number of rows to display",
    )
    stats_parser.add_argument(
        "--status",
        default="ALL",
        choices=["ALL", "CONFIRMED", "PARTIAL", "SKIPPED", "ERROR", "PENDING"],
        help="Filter by rain status (default: ALL)",
    )

    subparsers.add_parser("config", help="Validate config.yaml and display chance schedule")

    sse_parser = subparsers.add_parser("sse-check", help="Probe RainBot SSE stream endpoint")
    sse_parser.add_argument(
        "--timeout", type=float, default=10.0, help="Connection timeout in seconds (default: 10)"
    )

    subparsers.add_parser("run", help="Start the RainCollector daemon")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    console = Console()

    if args.command is None:
        # Default to `stats` for ergonomic SSH inspection (`./rainctl`)
        args = parser.parse_args(["--config", args.config, "stats"])
        return cmd_stats(args, console)
    if args.command in ("stats", "list"):
        return cmd_stats(args, console)
    if args.command == "config":
        return cmd_config(args, console)
    if args.command == "sse-check":
        return cmd_sse_check(args, console)
    if args.command == "run":
        return cmd_run(args)
    parser.print_help()
    return 2
