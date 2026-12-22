"""`coderag gain`: how often searches hit the indexes, and the tokens that saved."""

from __future__ import annotations

import argparse
import json
import shutil
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from coderag import querylog
from coderag.config import load_config
from coderag.status_ui import _BOLD, _DIM, _GREEN, _RED, _YELLOW, _paint, should_color

CHARS_PER_TOKEN = 4
TOP_N = 10
BAR_MAX = 40


@dataclass(slots=True)
class Bucket:
    calls: int = 0
    hit_calls: int = 0
    errors: int = 0
    degraded: int = 0
    latency_ms: int = 0

    @property
    def misses(self) -> int:
        return self.calls - self.hit_calls - self.errors

    @property
    def hit_rate(self) -> float:
        return 100.0 * self.hit_calls / self.calls if self.calls else 0.0

    @property
    def avg_latency_ms(self) -> float:
        return self.latency_ms / self.calls if self.calls else 0.0

    def add(self, e: dict[str, Any]) -> None:
        self.calls += 1
        self.latency_ms += int(e.get("latency_ms") or 0)
        if e.get("error"):
            self.errors += 1
        elif int(e.get("hits") or 0) > 0:
            self.hit_calls += 1
        if e.get("degraded"):
            self.degraded += 1


@dataclass(slots=True)
class GainReport:
    days: int
    repo: str | None
    total: Bucket = field(default_factory=Bucket)
    by_tool: dict[str, Bucket] = field(default_factory=dict)
    by_repo: dict[str, Bucket] = field(default_factory=dict)
    by_day: dict[date, Bucket] = field(default_factory=dict)
    top_misses: list[tuple[str, int]] = field(default_factory=list)
    returned_chars: int = 0
    file_chars: int = 0  # only of calls that had hits

    @property
    def returned_tokens(self) -> int:
        return self.returned_chars // CHARS_PER_TOKEN

    @property
    def file_tokens(self) -> int:
        return self.file_chars // CHARS_PER_TOKEN

    @property
    def saved_tokens(self) -> int:
        return max(0, self.file_tokens - self.returned_tokens)

    @property
    def saved_pct(self) -> float:
        return 100.0 * self.saved_tokens / self.file_tokens if self.file_tokens else 0.0


def read_entries(data_dir: Path) -> list[dict[str, Any]]:
    """Entries of the rotated log, then the live one; malformed lines are skipped."""
    out = []
    for name in (querylog.ROTATED_NAME, querylog.LOG_NAME):
        try:
            text = (data_dir / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict):
                out.append(e)
    return out


def _ts(e: dict[str, Any]) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(e["ts"]))
    except (KeyError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def aggregate(
    entries: list[dict[str, Any]],
    *,
    days: int = 30,
    repo: str | None = None,
    now: datetime | None = None,
) -> GainReport:
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=days)
    want = repo.lower() if repo else None
    rep = GainReport(days=days, repo=repo)
    misses: Counter[str] = Counter()
    for e in entries:
        t = _ts(e)
        if t is None or t < cutoff:
            continue
        if want and str(e.get("repo") or "").lower() != want:
            continue
        rep.total.add(e)
        rep.by_tool.setdefault(str(e.get("tool") or "?"), Bucket()).add(e)
        rep.by_repo.setdefault(str(e.get("repo") or "(all)"), Bucket()).add(e)
        rep.by_day.setdefault(t.astimezone(UTC).date(), Bucket()).add(e)
        rep.returned_chars += int(e.get("returned_chars") or 0)
        if e.get("error"):
            continue
        if int(e.get("hits") or 0) > 0:
            rep.file_chars += int(e.get("file_chars") or 0)
        else:
            misses[str(e.get("query") or "").strip().lower()] += 1
    rep.top_misses = misses.most_common(TOP_N)
    return rep


def _fmt_ms(ms: float) -> str:
    return f"{ms:.0f} ms" if ms < 1000 else f"{ms / 1000:.1f} s"


def _bar(b: Bucket, scale: float, color: bool) -> str:
    hits, errs = round(b.hit_calls * scale), round(b.errors * scale)
    miss = round(b.misses * scale)
    return (
        _paint("█" * hits, _GREEN, color=color)
        + _paint("░" * miss, _YELLOW, color=color)
        + _paint("▒" * errs, _RED, color=color)
    )


def _table(rows: list[tuple[str, Bucket]], width: int) -> list[str]:
    return [
        f"  {name[:width]:<{width}} {b.calls:>6} {b.hit_rate:>6.1f}% {_fmt_ms(b.avg_latency_ms):>9}"
        for name, b in rows
    ]


def render(rep: GainReport, *, color: bool = False, misses: bool = False) -> str:
    t = rep.total
    scope = f"last {rep.days} days" + (f", repo {rep.repo}" if rep.repo else "")
    if not t.calls:
        return f"No searches logged yet ({scope}). Run a search, then try again."
    head = lambda s: _paint(s, _BOLD, color=color)  # noqa: E731
    lines = [head(f"coderag gain ({scope})"), ""]
    lines.append(
        f"  calls {t.calls}   hit rate {t.hit_rate:.1f}%   misses {t.misses}"
        f"   errors {t.errors}   degraded {t.degraded}"
    )
    lines += [
        "",
        head("By tool"),
        _paint(f"  {'':<22} {'calls':>6} {'hit':>7} {'latency':>9}", _DIM, color=color),
    ]
    lines += _table(sorted(rep.by_tool.items(), key=lambda kv: -kv[1].calls), 22)
    lines += ["", head("By repo (top)")]
    lines += _table(sorted(rep.by_repo.items(), key=lambda kv: -kv[1].calls)[:TOP_N], 22)

    days = sorted(rep.by_day)
    first, last = days[0], max(days[-1], datetime.now(UTC).date())
    peak = max(b.calls for b in rep.by_day.values())
    width = min(BAR_MAX, max(10, shutil.get_terminal_size((100, 24)).columns - 40))
    scale = width / peak
    legend = (
        f"{_paint('█', _GREEN, color=color)} hits  {_paint('░', _YELLOW, color=color)} misses"
        f"  {_paint('▒', _RED, color=color)} errors"
    )
    lines += ["", f"{head('Per day (UTC)')}  {legend}"]
    day = first
    while day <= last:
        b = rep.by_day.get(day, Bucket())
        pad = " " * (
            width - round(b.hit_calls * scale) - round(b.misses * scale) - round(b.errors * scale)
        )
        counts = (
            f"{b.hit_calls}/{b.misses}" + (f"/{b.errors}" if b.errors else "") if b.calls else ""
        )
        lines.append(f"  {day:%m-%d} {_bar(b, scale, color)}{pad} {counts}")
        day += timedelta(days=1)

    lines += ["", head("Tokens (estimate)")]
    lines.append(
        f"  returned ~{rep.returned_tokens:,}   file-equivalent ~{rep.file_tokens:,}"
        f"   saved ~{rep.saved_tokens:,} tokens ({rep.saved_pct:.0f}%)"
    )
    lines.append(
        _paint(
            "  Estimate: chars / 4; file-equivalent = the hit files read whole instead.",
            _DIM,
            color=color,
        )
    )
    if misses:
        lines += ["", head("Top missed queries")]
        lines += [f"  {n:>4}x  {q}" for q, n in rep.top_misses] or ["  none"]
    return "\n".join(lines)


def to_json(rep: GainReport) -> str:
    def b(x: Bucket) -> dict[str, Any]:
        return {
            "calls": x.calls,
            "hit_calls": x.hit_calls,
            "misses": x.misses,
            "errors": x.errors,
            "degraded": x.degraded,
            "hit_rate": round(x.hit_rate, 1),
            "avg_latency_ms": round(x.avg_latency_ms),
        }

    return json.dumps(
        {
            "days": rep.days,
            "repo": rep.repo,
            "total": b(rep.total),
            "by_tool": {k: b(v) for k, v in rep.by_tool.items()},
            "by_repo": {k: b(v) for k, v in rep.by_repo.items()},
            "by_day": {d.isoformat(): b(v) for d, v in sorted(rep.by_day.items())},
            "top_misses": [{"query": q, "count": n} for q, n in rep.top_misses],
            "tokens": {
                "returned": rep.returned_tokens,
                "file_equivalent": rep.file_tokens,
                "saved": rep.saved_tokens,
                "saved_pct": round(rep.saved_pct, 1),
            },
        },
        indent=2,
    )


def add_parser(sub: Any) -> None:
    p = sub.add_parser("gain", help="search hit rate and estimated token savings")
    p.add_argument("--days", type=int, default=30, help="look back this many days (default 30)")
    p.add_argument("--repo", help="only searches limited to this repo")
    p.add_argument("--misses", action="store_true", help="list the top queries without hits")
    p.add_argument("--json", action="store_true", help="print the report as JSON")


def run(args: argparse.Namespace) -> int:
    cfg = load_config()
    rep = aggregate(read_entries(cfg.data_dir), days=args.days, repo=args.repo)
    if args.json:
        print(to_json(rep))
    else:
        print(render(rep, color=should_color(), misses=args.misses))
    return 0
