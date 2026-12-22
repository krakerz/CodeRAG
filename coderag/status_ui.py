from __future__ import annotations

import json
import os
import sys
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from coderag import osutil
from coderag.config import Config
from coderag.search import server_states
from coderag.store import list_index_files, read_index_meta
from coderag.updatecheck import update_notice
from coderag.version import __version__

SORT_FIELDS = ("name", "size", "vectors", "pending", "indexed")

_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"
_RED = "\033[31m"
_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_CYAN = "\033[36m"


@dataclass(slots=True)
class RepoRow:
    repo: str
    slug: str
    filename: str
    files: int | None
    chunks: int | None
    symbols: int | None
    vectors: int | None
    pending: int | None
    model: str | None
    dim: int | None
    last_indexed_at: str | None
    size_bytes: int
    schema_version: int | None


@dataclass(slots=True)
class StatusReport:
    version: str
    data_dir: Path
    embed_port: int | None
    backends: list[tuple[str, str, str]]
    repos: list[RepoRow]
    update_notice: str | None = None


def _opt_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _index_size(path: Path) -> int:
    total = 0
    for suffix in ("", "-wal"):
        with suppress(OSError):
            total += Path(str(path) + suffix).stat().st_size
    return total


def _split_backend_label(label: str) -> tuple[str, str]:
    if " " in label:
        name, url = label.split(" ", 1)
        return name, url
    if label.startswith(("http://", "https://")):
        return label, label
    return label, ""


def sort_repos(repos: list[RepoRow], sort_by: str = "name") -> list[RepoRow]:
    if sort_by == "name":
        return sorted(repos, key=lambda r: (r.repo.lower(), r.slug))
    if sort_by == "size":
        return sorted(repos, key=lambda r: (-r.size_bytes, r.repo.lower(), r.slug))
    if sort_by == "vectors":
        return sorted(repos, key=lambda r: (-(r.vectors or 0), r.repo.lower(), r.slug))
    if sort_by == "pending":
        return sorted(repos, key=lambda r: (-(r.pending or 0), r.repo.lower(), r.slug))
    if sort_by == "indexed":
        by_name = sorted(repos, key=lambda r: (r.repo.lower(), r.slug))
        return sorted(
            by_name,
            key=lambda r: (bool(r.last_indexed_at), r.last_indexed_at or ""),
            reverse=True,
        )
    raise ValueError(f"unsupported sort field: {sort_by}")


def collect_status_report(
    cfg: Config,
    *,
    version: str = __version__,
    sort_by: str = "name",
) -> StatusReport:
    files = list_index_files(cfg.data_dir) if cfg.data_dir.is_dir() else []
    repos: list[RepoRow] = []
    for f in files:
        m = read_index_meta(f.path)
        repo = Path(m["repo_path"]).name if m.get("repo_path") else f.path.stem
        repos.append(
            RepoRow(
                repo=repo,
                slug=f.path.stem,
                filename=f.path.name,
                files=_opt_int(m.get("files")),
                chunks=_opt_int(m.get("chunks")),
                symbols=_opt_int(m.get("symbols")),
                vectors=_opt_int(m.get("vectors")),
                pending=_opt_int(m.get("pending")),
                model=m.get("embed_model"),
                dim=_opt_int(m.get("embed_dim")),
                last_indexed_at=m.get("last_indexed_at"),
                size_bytes=_index_size(f.path),
                schema_version=f.schema_version,
            )
        )
    backends = [(*_split_backend_label(label), state) for label, state in server_states(cfg)]
    return StatusReport(
        version=version,
        data_dir=cfg.data_dir,
        embed_port=cfg.embed.server_port(cfg.data_dir),
        backends=backends,
        repos=sort_repos(repos, sort_by),
        update_notice=update_notice(cfg),
    )


def should_color(force: bool | None = None) -> bool:
    if force is not None:
        return force
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR") and osutil.enable_vt(sys.stdout)


def _paint(text: str, *codes: str, color: bool) -> str:
    if not color or not codes:
        return text
    return "".join(codes) + text + _RESET


def format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    val = float(size)
    for unit in ("K", "M", "G", "T"):
        val /= 1024.0
        if val < 1024.0 or unit == "T":
            return f"{val:.1f} {unit}"
    return f"{val:.1f} T"


def format_relative_time(iso_ts: str | None, *, now: datetime | None = None) -> str:
    if not iso_ts:
        return "-"
    try:
        dt = datetime.fromisoformat(iso_ts)
    except ValueError:
        return "-"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    ref = now or datetime.now(UTC)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    secs = int((ref - dt).total_seconds())
    if secs < -5:
        return dt.strftime("%Y-%m-%d")
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    if secs < 30 * 86400:
        return f"{secs // 86400}d ago"
    return dt.strftime("%Y-%m-%d")


def _display_path(path: Path) -> str:
    try:
        rel = path.relative_to(Path.home())
    except ValueError:
        return str(path)
    return "~" if rel == Path(".") else f"~/{rel}"


def _truncate(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len == 1:
        return "…"
    return text[: max_len - 1] + "…"


def _fmt_count(value: int | None) -> str:
    return f"{value:,}" if value is not None else "-"


def _box_line(plain_len: int, rendered: str, inner_w: int, *, color: bool) -> str:
    pad = max(0, inner_w - plain_len)
    left = _paint("│", _DIM, color=color)
    right = _paint("│", _DIM, color=color)
    return f"{left} {rendered}{' ' * pad} {right}"


def _render_header(
    report: StatusReport,
    *,
    color: bool,
    w: int,
    total_files: int,
    total_chunks: int,
    total_symbols: int,
    total_vectors: int,
    total_pending: int,
    total_bytes: int,
) -> list[str]:
    title_plain = f" CodeRAG {report.version} "
    top_fill = max(1, w - 3 - len(title_plain))
    top_border = (
        _paint("╭─", _DIM, color=color)
        + _paint(title_plain, _BOLD, _CYAN, color=color)
        + _paint("─" * top_fill + "╮", _DIM, color=color)
    )
    bot_border = _paint("╰" + "─" * (w - 2) + "╯", _DIM, color=color)
    inner_w = w - 4

    lines = [top_border]

    dir_val = _truncate(_display_path(report.data_dir), max(1, inner_w - 11))
    dir_plain = f"Data dir   {dir_val}"
    dir_rendered = _paint("Data dir   ", _DIM, color=color) + dir_val
    lines.append(_box_line(len(dir_plain), dir_rendered, inner_w, color=color))

    n_repos = len(report.repos)
    repo_word = "repo" if n_repos == 1 else "repos"
    ix_val = (
        f"{n_repos:,} {repo_word} · {total_files:,} files"
        f" · {total_chunks:,} chunks · {total_symbols:,} symbols"
    )
    ix_val = _truncate(ix_val, max(1, inner_w - 11))
    ix_plain = f"Indexes    {ix_val}"
    ix_rendered = _paint("Indexes    ", _DIM, color=color) + ix_val
    lines.append(_box_line(len(ix_plain), ix_rendered, inner_w, color=color))

    size_str = format_bytes(total_bytes)
    pend_str = f"{total_pending:,}"
    port_str = str(report.embed_port) if report.embed_port else "not chosen yet"
    st_plain = f"Storage    {size_str}   Pending  {pend_str}   Embed port  {port_str}"
    if len(st_plain) > inner_w:
        st_plain = _truncate(st_plain, inner_w)
        st_rendered = _paint("Storage    ", _DIM, color=color) + st_plain[11:]
    else:
        pend_color = _YELLOW if total_pending > 0 else _GREEN
        st_rendered = (
            _paint("Storage    ", _DIM, color=color)
            + size_str
            + _paint("   Pending  ", _DIM, color=color)
            + _paint(pend_str, pend_color, color=color)
            + _paint("   Embed port  ", _DIM, color=color)
            + port_str
        )
    lines.append(_box_line(len(st_plain), st_rendered, inner_w, color=color))

    if total_chunks > 0:
        pct = min(100.0, (total_vectors / total_chunks) * 100.0)
        suffix = f"  {pct:5.1f}% ({total_vectors:,} / {total_chunks:,})"
        bar_w = max(10, min(24, inner_w - 11 - len(suffix)))
        filled = round(bar_w * min(1.0, total_vectors / total_chunks))
        empty = bar_w - filled
        bar_plain = "█" * filled + "░" * empty
        bar_color = _GREEN if filled == bar_w else _CYAN
        bar_rendered = _paint("█" * filled, bar_color, color=color) + _paint(
            "░" * empty, _DIM, color=color
        )
        em_plain = f"Embed      {bar_plain}{suffix}"
        if len(em_plain) > inner_w:
            em_plain = _truncate(em_plain, inner_w)
            em_rendered = _paint("Embed      ", _DIM, color=color) + em_plain[11:]
        else:
            em_rendered = _paint("Embed      ", _DIM, color=color) + bar_rendered + suffix
        lines.append(_box_line(len(em_plain), em_rendered, inner_w, color=color))

    lines.append(bot_border)
    return lines


def _backend_glyph(state: str, *, color: bool) -> str:
    if state == "up (active)":
        return _paint("●", _GREEN, color=color)
    if state == "up":
        return _paint("○", _CYAN, color=color)
    if state.startswith("not started"):
        return _paint("◌", _YELLOW, _DIM, color=color)
    return _paint("✕", _RED, color=color)


def _render_backends(report: StatusReport, *, color: bool, w: int) -> list[str]:
    lines = [_paint("Embed Backends", _BOLD, color=color)]
    if not report.backends:
        lines.append("  " + _paint("(none configured)", _DIM, color=color))
        return lines
    name_w = max(len(name) for name, _, _ in report.backends)
    has_distinct_url = any(url and url != name for name, url, _ in report.backends)
    url_w = max((len(url) if url and url != name else 0) for name, url, _ in report.backends)
    for name, url, state in report.backends:
        glyph = _backend_glyph(state, color=color)
        if has_distinct_url:
            url_cell = url if (url and url != name) else ""
            prefix = f"  {glyph} {name:<{name_w}}  {url_cell:<{url_w}}  "
            prefix_len = 4 + name_w + 2 + url_w + 2
        else:
            prefix = f"  {glyph} {name:<{name_w}}  "
            prefix_len = 4 + name_w + 2
        avail = max(10, w - prefix_len)
        state_text = _truncate(state, avail)
        if state == "up (active)":
            state_rendered = _paint(state_text, _GREEN, color=color)
        elif state == "up":
            state_rendered = _paint(state_text, _CYAN, color=color)
        elif state.startswith("not started"):
            state_rendered = _paint(state_text, _DIM, color=color)
        else:
            state_rendered = _paint(state_text, _RED, color=color)
        lines.append(prefix + state_rendered)
    return lines


def _render_indexes(
    report: StatusReport,
    *,
    color: bool,
    w: int,
    now: datetime | None,
    total_files: int,
    total_chunks: int,
    total_symbols: int,
    total_vectors: int,
    total_pending: int,
    total_bytes: int,
) -> list[str]:
    n_repos = len(report.repos)
    lines = [_paint(f"Indexes ({n_repos})", _BOLD, color=color)]
    if not report.repos:
        lines.append("  " + _paint("no indexes", _DIM, color=color))
        return lines

    repo_word = "repo" if n_repos == 1 else "repos"
    total_label = f"Total ({n_repos} {repo_word})"

    formatted_rows = []
    for r in report.repos:
        formatted_rows.append(
            (
                r.repo,
                _fmt_count(r.files),
                _fmt_count(r.chunks),
                _fmt_count(r.symbols),
                _fmt_count(r.vectors),
                _fmt_count(r.pending),
                format_bytes(r.size_bytes),
                format_relative_time(r.last_indexed_at, now=now),
                r.pending,
            )
        )

    total_cells = (
        total_label,
        f"{total_files:,}",
        f"{total_chunks:,}",
        f"{total_symbols:,}",
        f"{total_vectors:,}",
        f"{total_pending:,}",
        format_bytes(total_bytes),
        "",
    )
    headers = ("Repo", "Files", "Chunks", "Symbols", "Vectors", "Pend", "Size", "Indexed")

    col_widths = [len(h) for h in headers]
    for row in formatted_rows:
        for i in range(8):
            col_widths[i] = max(col_widths[i], len(row[i]))
    for i in range(8):
        col_widths[i] = max(col_widths[i], len(total_cells[i]))

    gap = 2
    fixed_w = sum(col_widths[1:]) + gap * 7
    if w - fixed_w < 10:
        gap = 1
        fixed_w = sum(col_widths[1:]) + gap * 7
    repo_w = max(8, min(col_widths[0], w - fixed_w))
    sep = " " * gap
    table_w = repo_w + fixed_w

    header_parts = [f"{headers[0]:<{repo_w}}"]
    for i in range(1, 7):
        header_parts.append(f"{headers[i]:>{col_widths[i]}}")
    header_parts.append(f"{headers[7]:>{col_widths[7]}}")
    lines.append(_paint(sep.join(header_parts), _BOLD, color=color))
    lines.append(_paint("─" * table_w, _DIM, color=color))

    for (
        repo_name,
        files_s,
        chunks_s,
        syms_s,
        vecs_s,
        pend_s,
        size_s,
        idx_s,
        pend_raw,
    ) in formatted_rows:
        repo_cell = f"{_truncate(repo_name, repo_w):<{repo_w}}"
        pend_padded = f"{pend_s:>{col_widths[5]}}"
        if pend_raw is not None:
            pend_cell = _paint(pend_padded, _YELLOW if pend_raw > 0 else _GREEN, color=color)
        else:
            pend_cell = pend_padded
        row_parts = [
            repo_cell,
            f"{files_s:>{col_widths[1]}}",
            f"{chunks_s:>{col_widths[2]}}",
            f"{syms_s:>{col_widths[3]}}",
            f"{vecs_s:>{col_widths[4]}}",
            pend_cell,
            f"{size_s:>{col_widths[6]}}",
            _paint(f"{idx_s:>{col_widths[7]}}", _DIM, color=color),
        ]
        lines.append(sep.join(row_parts))

    lines.append(_paint("─" * table_w, _DIM, color=color))
    total_parts = [f"{_truncate(total_cells[0], repo_w):<{repo_w}}"]
    for i in range(1, 8):
        total_parts.append(f"{total_cells[i]:>{col_widths[i]}}")
    lines.append(_paint(sep.join(total_parts), _BOLD, color=color))
    return lines


def render_status_tui(
    report: StatusReport,
    *,
    color: bool = False,
    width: int = 100,
    now: datetime | None = None,
) -> str:
    w = max(72, min(120, width))
    total_files = sum(r.files or 0 for r in report.repos)
    total_chunks = sum(r.chunks or 0 for r in report.repos)
    total_symbols = sum(r.symbols or 0 for r in report.repos)
    total_vectors = sum(r.vectors or 0 for r in report.repos)
    total_pending = sum(r.pending or 0 for r in report.repos)
    total_bytes = sum(r.size_bytes for r in report.repos)

    sections = [
        _render_header(
            report,
            color=color,
            w=w,
            total_files=total_files,
            total_chunks=total_chunks,
            total_symbols=total_symbols,
            total_vectors=total_vectors,
            total_pending=total_pending,
            total_bytes=total_bytes,
        ),
        _render_backends(report, color=color, w=w),
        _render_indexes(
            report,
            color=color,
            w=w,
            now=now,
            total_files=total_files,
            total_chunks=total_chunks,
            total_symbols=total_symbols,
            total_vectors=total_vectors,
            total_pending=total_pending,
            total_bytes=total_bytes,
        ),
    ]
    out = "\n\n".join("\n".join(sec) for sec in sections)
    return (
        f"{_paint(report.update_notice, _YELLOW, color=color)}\n{out}"
        if report.update_notice
        else out
    )


def render_status_plain(report: StatusReport) -> str:
    lines = [report.update_notice] if report.update_notice else []
    lines.append(f"data dir: {report.data_dir}")
    if not report.repos:
        lines.append("no indexes")
    for r in report.repos:
        model = f"{r.model}/{r.dim}" if (r.model is not None and r.dim is not None) else "-"
        files_s = str(r.files) if r.files is not None else "-"
        chunks_s = str(r.chunks) if r.chunks is not None else "-"
        syms_s = str(r.symbols) if r.symbols is not None else "-"
        vecs_s = str(r.vectors) if r.vectors is not None else "-"
        pend_s = str(r.pending) if r.pending is not None else "-"
        indexed_s = r.last_indexed_at or "-"
        schema_s = str(r.schema_version) if r.schema_version is not None else "?"
        lines.append(
            f"{r.slug}\t{r.filename}\tfiles {files_s}"
            f"\tchunks {chunks_s}\tsymbols {syms_s}"
            f"\tvectors {vecs_s}\tpending {pend_s}"
            f"\tmodel {model}\tindexed {indexed_s}"
            f"\t{r.size_bytes} bytes\tschema v{schema_s}"
        )
    lines.append(f"embed server port: {report.embed_port or 'not chosen yet'}")
    for name, url, state in report.backends:
        label = f"{name} {url}" if (url and name != url) else (name or url)
        lines.append(f"embed server {label}: {state}")
    return "\n".join(lines)


def render_status_json(report: StatusReport) -> str:
    payload: dict = {
        "version": report.version,
        "data_dir": str(report.data_dir),
        "embed_port": report.embed_port,
        "totals": {
            "repos": len(report.repos),
            "files": sum(r.files or 0 for r in report.repos),
            "chunks": sum(r.chunks or 0 for r in report.repos),
            "symbols": sum(r.symbols or 0 for r in report.repos),
            "vectors": sum(r.vectors or 0 for r in report.repos),
            "pending": sum(r.pending or 0 for r in report.repos),
            "size_bytes": sum(r.size_bytes for r in report.repos),
        },
        "backends": [
            {"name": name, "url": url, "state": state} for name, url, state in report.backends
        ],
        "repos": [
            {
                "repo": r.repo,
                "slug": r.slug,
                "filename": r.filename,
                "files": r.files,
                "chunks": r.chunks,
                "symbols": r.symbols,
                "vectors": r.vectors,
                "pending": r.pending,
                "model": r.model,
                "dim": r.dim,
                "last_indexed_at": r.last_indexed_at,
                "size_bytes": r.size_bytes,
                "schema_version": r.schema_version,
            }
            for r in report.repos
        ],
    }
    if report.update_notice:
        payload["update_notice"] = report.update_notice
    return json.dumps(payload, indent=2)
