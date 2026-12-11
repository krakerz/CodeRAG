# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx"]
# ///
"""Embedder throughput benchmark for any OpenAI-compatible /v1/embeddings backend.

Build the shared sample once (identical input for every backend):
  uv run bench/embed_bench.py --build-sample ~/Projects/RepoA ~/Projects/RepoB

Run a backend (key from an env var, or from a dotenv file; never printed):
  uv run bench/embed_bench.py --label lmstudio-nomic15 \
      --base-url http://127.0.0.1:1234/v1 --model text-embedding-nomic-embed-text-v1.5 \
      --env-file ~/.config/secrets/llm.env --key-env LLM_API_KEY
"""

import argparse
import contextlib
import datetime as dt
import glob
import json
import math
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import httpx

SKIP_DIRS = {
    ".git", "node_modules", "target", "build", "dist", ".venv", "venv",
    "__pycache__", ".next", ".cache", "vendor", "out", "coverage",
}  # fmt: skip
SKIP_SUFFIXES = {".lock", ".min.js", ".map", ".key", ".pem", ".svg", ".json"}
CODE_EXT = {
    ".rs", ".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".c", ".h", ".cpp",
    ".hpp", ".java", ".kt", ".cs", ".sh", ".lua", ".toml", ".md", ".html", ".css",
}  # fmt: skip
MAX_FILE_BYTES = 1_000_000
MIN_CHUNK_CHARS = 300
MAX_AVG_LINE = 200

# (anchor, near-duplicate of anchor, unrelated), real-looking code in two languages.
SANITY_TRIPLES = [
    (
        "fn parse_port(s: &str) -> Result<u16, String> {\n"
        '    let n: u32 = s.trim().parse().map_err(|e| format!("bad port: {e}"))?;\n'
        '    if n == 0 || n > 65535 { return Err("port out of range".into()); }\n'
        "    Ok(n as u16)\n}\n",
        "// convert text such as ' 8080 ' into a validated TCP port\n"
        "fn read_port(text: &str) -> Result<u16, String> {\n"
        '    let value: u32 = text.trim().parse().map_err(|err| format!("invalid port: {err}"))?;\n'
        '    if value < 1 || value > 65535 { return Err("out of range".to_string()); }\n'
        "    Ok(value as u16)\n}\n",
        "CREATE TABLE orders (\n  id INTEGER PRIMARY KEY,\n  customer_id INTEGER NOT NULL,\n"
        "  created_at TEXT NOT NULL,\n  total_cents INTEGER NOT NULL\n);\n"
        "CREATE INDEX idx_orders_customer ON orders(customer_id);\n",
    ),
    (
        "def retry(fn, attempts=3, delay=0.5):\n    for i in range(attempts):\n"
        "        try:\n            return fn()\n        except OSError:\n"
        "            if i == attempts - 1:\n                raise\n"
        "            time.sleep(delay * 2**i)\n",
        "def with_retries(func, tries=3, base_delay=0.5):\n    for n in range(tries):\n"
        "        try:\n            return func()\n        except OSError:\n"
        "            if n == tries - 1:\n                raise\n"
        "            time.sleep(base_delay * 2**n)\n",
        "export function Button({ label, onClick }: Props) {\n"
        '  return <button className="btn btn-primary" onClick={onClick}>{label}</button>;\n}\n',
    ),
]


def load_key(key_env: str, env_file: str | None) -> str | None:
    if env_file:
        for raw in Path(env_file).expanduser().read_text().splitlines():
            line = raw.strip().removeprefix("export ")
            name, sep, value = line.partition("=")
            if sep and name.strip() == key_env:
                return value.strip().strip("'\"")
        raise SystemExit(f"{key_env} not found in {env_file}")
    return os.environ.get(key_env)


def chunk_lines(text: str, target: int) -> list[str]:
    """Greedy line windows of about `target` chars; lines longer than `target` are split."""
    chunks, cur, size = [], [], 0
    lines = text.splitlines(keepends=True)
    lines = [ln[i : i + target] for ln in lines for i in range(0, max(len(ln), 1), target)]
    for line in lines:
        cur.append(line)
        size += len(line)
        if size >= target:
            chunks.append("".join(cur))
            cur, size = [], 0
    if cur:
        chunks.append("".join(cur))
    return [c for c in chunks if len(c.strip()) >= MIN_CHUNK_CHARS]


def repo_chunks(repo: Path, target: int) -> list[dict]:
    out = []
    for root, dirs, files in os.walk(repo):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            p = Path(root) / name
            if p.suffix not in CODE_EXT or name.startswith(".env"):
                continue
            if any(name.endswith(s) for s in SKIP_SUFFIXES):
                continue
            try:
                if p.stat().st_size > MAX_FILE_BYTES:
                    continue
                raw = p.read_bytes()
            except OSError:
                continue
            if b"\0" in raw[:8192]:
                continue
            if len(raw) / (raw.count(b"\n") + 1) > MAX_AVG_LINE:  # minified / generated
                continue
            rel = str(p.relative_to(repo))
            for i, c in enumerate(chunk_lines(raw.decode("utf-8", "replace"), target)):
                out.append({"repo": repo.name, "path": rel, "n": i, "text": c})
    return out


def build_sample(repos: list[str], n: int, target: int, seed: int, dest: Path) -> list[dict]:
    per_repo = [repo_chunks(Path(r).expanduser(), target) for r in repos]
    rng = random.Random(seed)
    quota = n // len(per_repo)
    picked = []
    for chunks in per_repo:
        picked += rng.sample(chunks, min(quota, len(chunks)))
    rest = [c for chunks in per_repo for c in chunks if c not in picked]
    picked += rng.sample(rest, min(n - len(picked), len(rest)))
    rng.shuffle(picked)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("".join(json.dumps(c) + "\n" for c in picked))
    counts = {r.name: sum(c["repo"] == r.name for c in picked) for r in map(Path, repos)}
    print(f"sample: {len(picked)} chunks -> {dest} ({counts})")
    return picked


class Client:
    def __init__(self, base_url: str, model: str, key: str | None, timeout: float, prefix: str):
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.http = httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout)
        self.model, self.prefix = model, prefix

    def embed(self, texts: list[str]) -> list[list[float]]:
        body = {"model": self.model, "input": [self.prefix + t for t in texts]}
        r = self.http.post("/embeddings", json=body)
        r.raise_for_status()
        data = sorted(r.json()["data"], key=lambda d: d["index"])
        if len(data) != len(texts):
            raise ValueError(f"got {len(data)} vectors for {len(texts)} inputs")
        return [d["embedding"] for d in data]


class Monitor(threading.Thread):
    """Samples amdgpu busy% and CPU busy% of the local machine every `period` s."""

    def __init__(self, period: float = 0.5):
        super().__init__(daemon=True)
        self.period, self.stop_flag = period, threading.Event()
        self.gpu_files = sorted(glob.glob("/sys/class/drm/card*/device/gpu_busy_percent"))
        self.gpu: dict[str, list[float]] = {f.split("/")[4]: [] for f in self.gpu_files}
        self.cpu: list[float] = []

    @staticmethod
    def _cpu_times() -> tuple[int, int]:
        fields = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
        return sum(fields), fields[3] + fields[4]  # total, idle+iowait

    def run(self) -> None:
        prev = self._cpu_times()
        while not self.stop_flag.wait(self.period):
            cur = self._cpu_times()
            dt_total = cur[0] - prev[0]
            if dt_total > 0:
                self.cpu.append(100 * (1 - (cur[1] - prev[1]) / dt_total))
            prev = cur
            for f in self.gpu_files:
                with contextlib.suppress(OSError, ValueError):
                    self.gpu[f.split("/")[4]].append(float(Path(f).read_text()))

    def summary(self) -> dict:
        def stat(xs: list[float]) -> dict:
            return {"avg": round(sum(xs) / len(xs), 1), "max": round(max(xs), 1)} if xs else {}

        return {"cpu": stat(self.cpu), "gpu": {k: stat(v) for k, v in self.gpu.items()}}


def run_config(client: Client, texts: list[str], batch: int, conc: int, max_s: float) -> dict:
    batches = [texts[i : i + batch] for i in range(0, len(texts), batch)]
    deadline = time.monotonic() + max_s
    lock = threading.Lock()
    state = {"done": 0, "errors": 0, "first_error": None, "next": 0}

    def worker() -> None:
        while True:
            with lock:
                if state["next"] >= len(batches) or time.monotonic() > deadline:
                    return
                b = batches[state["next"]]
                state["next"] += 1
            try:
                client.embed(b)
                with lock:
                    state["done"] += len(b)
            except Exception as e:  # noqa: BLE001 - record and keep going
                with lock:
                    state["errors"] += 1
                    state["first_error"] = state["first_error"] or f"{type(e).__name__}: {e}"[:300]
                    if state["errors"] >= 3 and state["done"] == 0:
                        return  # config cannot work (e.g. batch rejected), stop early

    mon = Monitor()
    mon.start()
    t0 = time.monotonic()
    with ThreadPoolExecutor(conc) as ex:
        for f in [ex.submit(worker) for _ in range(conc)]:
            f.result()
    wall = time.monotonic() - t0
    mon.stop_flag.set()
    mon.join()
    return {
        "batch": batch, "concurrency": conc, "texts_done": state["done"],
        "texts_available": len(texts), "wall_s": round(wall, 2),
        "texts_per_s": round(state["done"] / wall, 1) if state["done"] else 0.0,
        "errors": state["errors"], "first_error": state["first_error"],
        "load": mon.summary(),
    }  # fmt: skip


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def sanity(client: Client) -> dict:
    out = {"pairs": [], "ok": True, "dim": None}
    try:
        for i, (anchor, dup, other) in enumerate(SANITY_TRIPLES):
            va, vd, vo = client.embed([anchor, dup, other])
            out["dim"] = len(va)
            s_dup, s_other = cosine(va, vd), cosine(va, vo)
            ok = s_dup > s_other
            out["ok"] &= ok
            out["pairs"].append(
                {"triple": i, "sim_near_duplicate": round(s_dup, 4),
                 "sim_unrelated": round(s_other, 4), "ordered": ok}
            )  # fmt: skip
    except Exception as e:  # noqa: BLE001
        out["ok"], out["error"] = False, f"{type(e).__name__}: {e}"[:300]
    return out


def summary_table(res: dict) -> str:
    rows = [
        f"### {res['label']} ({res['model']}, dim {res['sanity'].get('dim')}, "
        f"sanity {'ok' if res['sanity']['ok'] else 'FAILED'})",
        "",
        "| batch | conc | texts done/avail | wall s | texts/s | errors "
        "| CPU avg/max % | GPU avg/max % |",
        "|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for r in res["configs"]:
        cpu = r["load"]["cpu"]
        gpus = ", ".join(f"{k}: {v['avg']}/{v['max']}" for k, v in r["load"]["gpu"].items() if v)
        rows.append(
            f"| {r['batch']} | {r['concurrency']} | {r['texts_done']}/{r['texts_available']} "
            f"| {r['wall_s']} | {r['texts_per_s']} | {r['errors']} "
            f"| {cpu.get('avg', '-')}/{cpu.get('max', '-')} | {gpus or '-'} |"
        )
    errs = {r["first_error"] for r in res["configs"] if r["first_error"]}
    rows += ["", *(f"error: {e}" for e in sorted(errs))]
    best = max(res["configs"], key=lambda r: r["texts_per_s"])
    rows.append(
        f"best: {best['texts_per_s']} texts/s at batch {best['batch']}, conc {best['concurrency']}"
    )
    return "\n".join(rows)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("repos", nargs="*", help="repo dirs to sample (with --build-sample)")
    ap.add_argument("--build-sample", action="store_true", help="(re)build the sample and exit")
    ap.add_argument("--sample-file", default="bench/results/sample.jsonl")
    ap.add_argument("--sample-size", type=int, default=2000)
    ap.add_argument("--chunk-chars", type=int, default=1500)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--base-url", default="http://127.0.0.1:1234/v1")
    ap.add_argument("--model")
    ap.add_argument("--label", help="backend label for the output file name")
    ap.add_argument(
        "--key-env",
        default="CODERAG_EMBED_API_KEY",
        help="env var (or dotenv name) holding the key",
    )
    ap.add_argument(
        "--env-file", help="dotenv file to read --key-env from, e.g. ~/.config/secrets/llm.env"
    )
    ap.add_argument(
        "--prefix", default="", help='text prepended to every input, e.g. "search_document: "'
    )
    ap.add_argument("--batches", default="1,16,64,256")
    ap.add_argument("--concurrency", default="1,4")
    ap.add_argument("--max-seconds", type=float, default=45, help="time cap per config")
    ap.add_argument("--timeout", type=float, default=120, help="per-request timeout")
    ap.add_argument("--out-dir", default="bench/results")
    a = ap.parse_args()

    sample_path = Path(a.sample_file)
    if a.build_sample:
        if not a.repos:
            ap.error("--build-sample needs repo dirs")
        build_sample(a.repos, a.sample_size, a.chunk_chars, a.seed, sample_path)
        return
    if not a.model or not a.label:
        ap.error("--model and --label are required")
    if not sample_path.exists():
        raise SystemExit(f"{sample_path} missing: run with --build-sample first")
    texts = [json.loads(line)["text"] for line in sample_path.read_text().splitlines()]

    client = Client(a.base_url, a.model, load_key(a.key_env, a.env_file), a.timeout, a.prefix)
    host = urlparse(a.base_url).hostname
    local = host in {"127.0.0.1", "localhost", "::1"}

    res = {
        "label": a.label, "model": a.model, "base_url": a.base_url, "local": local,
        "date": dt.datetime.now().isoformat(timespec="seconds"), "prefix": a.prefix,
        "sample_size": len(texts), "avg_chars": round(sum(map(len, texts)) / len(texts)),
        "max_seconds_per_config": a.max_seconds, "sanity": sanity(client), "configs": [],
    }  # fmt: skip
    if "error" in res["sanity"]:
        print(f"backend unusable: {res['sanity']['error']}")
    else:
        with contextlib.suppress(httpx.HTTPError, ValueError):
            client.embed(texts[:16])  # warm-up (model load, kernel compile)
        for batch in map(int, a.batches.split(",")):
            for conc in map(int, a.concurrency.split(",")):
                r = run_config(client, texts, batch, conc, a.max_seconds)
                res["configs"].append(r)
                print(
                    f"batch={batch} conc={conc}: {r['texts_per_s']} texts/s, errors={r['errors']}",
                    flush=True,
                )
    out = Path(a.out_dir) / f"{dt.date.today()}-{a.label}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=2))
    if res["configs"]:
        print("\n" + summary_table(res))
    if not local:
        print("\n(CPU/GPU load above is of this machine, not the remote backend)")
    print(f"raw: {out}")


if __name__ == "__main__":
    main()
