"""Interactive multi-file domain export.

Stage 1: add (csv path, batch name) pairs, repeat until the user stops.
Stage 2: select one or more domains from the aggregated list.
Stage 3: stream the matching rows to a new CSV with columns
id,en,fa,domain,batch where batch is the name given for each input file.

Input CSVs are read with utf-8-sig (BOM tolerated); the output is written
utf-8-sig so Windows Excel opens Persian text correctly.
"""

import csv
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.prompt import Prompt
from rich.table import Table

REQUIRED_COLUMNS = ("id", "en", "fa", "domain")
BATCH_COLUMN = "batch"
EXPORT_COLUMNS = (*REQUIRED_COLUMNS, BATCH_COLUMN)

console = Console()


@dataclass
class InputFile:
    path: Path
    batch: str
    rows: int
    domain_counts: Counter = field(default_factory=Counter)


def _domain_label(domain: str) -> str:
    return domain if domain else "(empty)"


def _check_header(fieldnames: list[str] | None) -> list[str]:
    """Return the required columns missing from the CSV header."""
    if not fieldnames:
        return list(REQUIRED_COLUMNS)
    return [c for c in REQUIRED_COLUMNS if c not in fieldnames]


def scan_file(path: Path) -> tuple[int, Counter]:
    """Stream the CSV once; return (row_count, rows_per_domain)."""
    counts: Counter = Counter()
    rows = 0
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    ) as progress:
        task = progress.add_task(f"scanning {path.name} — 0 rows", start=True)
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            missing = _check_header(reader.fieldnames)
            if missing:
                raise ValueError(f"missing columns: {', '.join(missing)}")
            for row in reader:
                rows += 1
                counts[row["domain"]] += 1
                progress.update(
                    task, description=f"scanning {path.name} — {rows:,} rows"
                )
    return rows, counts


def collect_input_files() -> list[InputFile]:
    """Stage 1: prompt for (csv path, batch name) pairs until the user stops."""
    files: list[InputFile] = []
    console.rule("[bold cyan]stage 1 — input files")
    while True:
        raw = Prompt.ask("CSV path [dim](empty to finish stage 1)[/]").strip()
        if not raw:
            break
        path = Path(raw).expanduser()
        if not path.is_file():
            console.print(f"[red]not a file, skipped:[/] {path}")
            continue
        batch = ""
        while not batch:
            batch = Prompt.ask(f"batch name for [bold]{path.name}[/]").strip()
        try:
            rows, counts = scan_file(path)
        except ValueError as e:
            console.print(f"[red]{path.name}: {e}[/] [dim](file not added)[/]")
            continue
        files.append(InputFile(path=path, batch=batch, rows=rows, domain_counts=counts))

        table = Table(show_header=False, box=None, padding=(0, 1))
        table.add_column(style="bold")
        table.add_column()
        table.add_row("path", str(path))
        table.add_row("batch", batch)
        table.add_row("rows", f"{rows:,}")
        for domain, n in counts.most_common():
            table.add_row(f"  · {_domain_label(domain)}", f"{n:,}")
        console.print(
            Panel(table, title=f"[green]added file {len(files)}[/]", expand=False)
        )
    return files


def parse_selection(raw: str, count: int) -> tuple[list[int], list[str]]:
    """Parse '1,3' / '2-4' / 'all' into 0-based indices; errors are returned.

    Out-of-range tokens are reported as errors, never clamped.
    """
    if count < 1:
        return [], ["nothing to select"]
    selected: set[int] = set()
    errors: list[str] = []
    for token in (t.strip() for t in raw.replace(";", ",").split(",")):
        if not token:
            continue
        if token.lower() in ("all", "a"):
            selected.update(range(count))
            continue
        if "-" in token:
            start_s, _, end_s = token.partition("-")
            try:
                start, end = int(start_s), int(end_s)
            except ValueError:
                errors.append(token)
                continue
            if not (1 <= start <= end <= count):
                errors.append(token)
                continue
            selected.update(range(start - 1, end))
            continue
        try:
            idx = int(token)
        except ValueError:
            errors.append(token)
            continue
        if 1 <= idx <= count:
            selected.add(idx - 1)
        else:
            errors.append(token)
    return sorted(selected), errors


def select_domains(files: list[InputFile]) -> list[str] | None:
    """Stage 2: show the aggregated domain table; return chosen keys or None."""
    totals: Counter = Counter()
    for f in files:
        totals.update(f.domain_counts)
    keys = sorted(totals, key=lambda d: (-totals[d], d))

    console.rule("[bold cyan]stage 2 — domain selection")
    table = Table(title="domains across all input files")
    table.add_column("#", justify="right", style="bold")
    table.add_column("domain")
    table.add_column("rows", justify="right")
    for i, domain in enumerate(keys, 1):
        table.add_row(str(i), _domain_label(domain), f"{totals[domain]:,}")
    console.print(table)

    raw = Prompt.ask(
        "select [bold]1,3[/], a range [bold]2-4[/], or [bold]all[/] "
        "[dim](empty to cancel)[/]"
    ).strip()
    if not raw:
        return None
    indices, errors = parse_selection(raw, len(keys))
    for token in errors:
        console.print(f"[red]bad selection:[/] {token}")
    if not indices:
        console.print("[yellow]nothing valid selected — cancelled[/]")
        return None
    return [keys[i] for i in indices]


def export_rows(
    files: list[InputFile], domains: list[str], out_path: Path
) -> tuple[int, Counter]:
    """Stage 3: stream every file, keep selected-domain rows, write the CSV."""
    keep = set(domains)
    totals: Counter = Counter()
    written = 0
    with (
        Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            "[progress.percentage]{task.percentage:>3.0f}%",
            TimeElapsedColumn(),
            console=console,
        ) as progress,
        open(out_path, "w", newline="", encoding="utf-8-sig") as f,
    ):
        writer = csv.writer(f)
        writer.writerow(EXPORT_COLUMNS)
        for f_ in files:
            task = progress.add_task(f"exporting {f_.path.name}", total=f_.rows)
            with open(f_.path, newline="", encoding="utf-8-sig") as src:
                reader = csv.DictReader(src)
                missing = _check_header(reader.fieldnames)
                if missing:
                    raise ValueError(
                        f"{f_.path.name} missing columns: {', '.join(missing)}"
                    )
                for row in reader:
                    progress.advance(task, 1)
                    domain = row["domain"]
                    if domain not in keep:
                        continue
                    writer.writerow([row["id"], row["en"], row["fa"], domain, f_.batch])
                    written += 1
                    totals[domain] += 1
            progress.remove_task(task)
    return written, totals


def main() -> int:
    try:
        files = collect_input_files()
        if not files:
            console.print("[yellow]no input files — nothing to do[/]")
            return 1
        domains = select_domains(files)
        if not domains:
            console.print("[yellow]no domains selected — nothing to do[/]")
            return 1

        default_out = (
            Path("exports") / f"domain_export_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        )
        raw_out = Prompt.ask("output CSV path", default=str(default_out)).strip()
        out_path = Path(raw_out or default_out).expanduser()
        if out_path.parent != Path(""):
            out_path.parent.mkdir(parents=True, exist_ok=True)

        console.print(f"[bold]exporting {len(domains)} domain(s) -> {out_path}[/]")
        written, totals = export_rows(files, domains, out_path)

        table = Table(show_header=False, box=None, padding=(0, 1))
        table.add_column(style="bold")
        table.add_column()
        table.add_row("output", str(out_path))
        table.add_row("rows written", f"{written:,}")
        for domain, n in totals.most_common():
            table.add_row(f"  · {_domain_label(domain)}", f"{n:,}")
        console.print(Panel(table, title="[green]export complete[/]", expand=False))
        return 0
    except KeyboardInterrupt:
        console.print("\n[yellow]interrupted — nothing written or partial export[/]")
        return 130


if __name__ == "__main__":
    sys.exit(main())
