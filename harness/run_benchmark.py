#!/usr/bin/env python3
"""TPC-H benchmark orchestrator.

Drives the DuckDB CLI via subprocess, one query at a time, and trusts the CLI's
own `.timer` output for wall-clock timing. Cold runs use fresh processes; warm
runs reuse one hot process. Writes raw per-execution timings + aggregates.

Usage:
    python3 harness/run_benchmark.py                 # full matrix
    python3 harness/run_benchmark.py --configs native ducklake_rg5111943
    python3 harness/run_benchmark.py --queries 1 6 13 --dry-run
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import configs as C  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
QUERY_DIR = ROOT / "sql" / "queries"
RESULTS_DIR = ROOT / "results"

TIMER_RE = re.compile(
    r"Run Time \(s\):\s*real\s+([\d.]+)\s+user\s+([\d.]+)\s+sys\s+([\d.]+)"
)


def fetch_imds_creds() -> dict:
    """Fetch temporary instance-profile credentials via IMDSv2 (we run on EC2)."""
    base = "http://169.254.169.254/latest"
    tok = urllib.request.urlopen(urllib.request.Request(
        f"{base}/api/token", method="PUT",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "21600"}), timeout=5).read().decode()
    h = {"X-aws-ec2-metadata-token": tok}
    role = urllib.request.urlopen(urllib.request.Request(
        f"{base}/meta-data/iam/security-credentials/", headers=h), timeout=5).read().decode().strip()
    j = json.loads(urllib.request.urlopen(urllib.request.Request(
        f"{base}/meta-data/iam/security-credentials/{role}", headers=h), timeout=5).read().decode())
    return {"key_id": j["AccessKeyId"], "secret": j["SecretAccessKey"], "token": j["Token"]}


def load_query(n: int) -> str:
    text = (QUERY_DIR / f"q{n:02d}.sql").read_text().strip()
    if not text.endswith(";"):
        text += ";"
    return text


def parse_timer_reals(stdout: str) -> list[float]:
    return [float(m.group(1)) for m in TIMER_RE.finditer(stdout)]


TRANSIENT_RE = re.compile(
    r"resolve hostname|Could not establish connection|timed out|timeout|"
    r"SlowDown|503|500 .*Internal|Connection reset|temporarily",
    re.IGNORECASE,
)


def run_cli(binary: str, db: str, init_sql: str, stdin_sql: str,
            timeout: int, retries: int = 3) -> tuple[str, str, int]:
    """Run one CLI invocation. init_sql goes to an -init file (untimed);
    stdin_sql is fed on stdin (where .timer is toggled). Retries on transient
    network/S3 errors (e.g. DNS hostname-resolution storms under load)."""
    with tempfile.NamedTemporaryFile("w", suffix=".sql", delete=False) as f:
        f.write(init_sql)
        init_path = f.name
    try:
        last = ("", "", 1)
        for attempt in range(retries + 1):
            proc = subprocess.run(
                [binary, db, "-init", init_path, "-bail", "-batch"],
                input=stdin_sql, capture_output=True, text=True, timeout=timeout,
            )
            last = (proc.stdout, proc.stderr, proc.returncode)
            if proc.returncode == 0 or not TRANSIENT_RE.search(proc.stderr or ""):
                return last
            time.sleep(2 * (attempt + 1))  # backoff before retrying a transient error
        return last
    finally:
        Path(init_path).unlink(missing_ok=True)


def measure(cfg: C.RunConfig, qnum: int, query: str, timeout: int,
            verbose: bool) -> dict:
    """Return dict with cold[] and warm[] real-second lists for one (cfg, query)."""
    binary = C.ENGINE_BIN
    db = C.db_arg(cfg)
    init = C.init_sql(cfg)

    # --- cold: one fresh process per cold run, query executed once each ---
    cold: list[float] = []
    for i in range(cfg.n_cold):
        stdin = ".timer on\n" + query + "\n"
        out, err, rc = run_cli(binary, db, init, stdin, timeout)
        reals = parse_timer_reals(out)
        if rc != 0 or not reals:
            raise RuntimeError(
                f"[{cfg.id} q{qnum}] cold run {i} failed rc={rc}\n"
                f"STDERR:\n{err}\nSTDOUT tail:\n{out[-1000:]}"
            )
        cold.append(reals[-1])
        if verbose:
            print(f"    cold[{i}] = {reals[-1]:.4f}s", flush=True)

    # discard first cold (S3 prefix warmup)
    cold_recorded = cold[1:] if cfg.discard_first_cold else cold

    # --- warm: one process, query run (1 warmup + n_warm) times ---
    n_exec = cfg.n_warm + 1
    stdin = ".timer on\n" + (query + "\n") * n_exec
    out, err, rc = run_cli(binary, db, init, stdin, timeout)
    reals = parse_timer_reals(out)
    if rc != 0 or len(reals) < n_exec:
        raise RuntimeError(
            f"[{cfg.id} q{qnum}] warm run failed rc={rc} got {len(reals)}/{n_exec} timings\n"
            f"STDERR:\n{err}\nSTDOUT tail:\n{out[-1000:]}"
        )
    warm = reals[-cfg.n_warm:]  # drop the leading warmup execution
    if verbose:
        print(f"    warm = {[round(w, 4) for w in warm]}", flush=True)

    return {
        "cold_all": cold,
        "cold_recorded": cold_recorded,
        "warm": warm,
        "warm_median": statistics.median(warm),
    }


def geomean(xs: list[float]) -> float:
    return math.exp(sum(math.log(x) for x in xs) / len(xs)) if xs else float("nan")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--configs", nargs="*", help="config ids to run (default: all)")
    ap.add_argument("--queries", nargs="*", type=int, help="query numbers (default 1..22)")
    ap.add_argument("--timeout", type=int, default=1800, help="per-invocation timeout (s)")
    ap.add_argument("--tag", default=None, help="run tag for output dir (default: timestamp)")
    ap.add_argument("--dry-run", action="store_true", help="print init SQL + plan, don't run")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    cfgs = C.CONFIGS
    if args.configs:
        wanted = set(args.configs)
        cfgs = [c for c in cfgs if c.id in wanted]
        missing = wanted - {c.id for c in cfgs}
        if missing:
            print(f"unknown config ids: {sorted(missing)}", file=sys.stderr)
            return 2
    queries = args.queries or list(range(1, 23))

    # If any S3 config is in play, grab temp creds for a plain httpfs secret.
    if any(c.is_s3 for c in cfgs) and not args.dry_run:
        try:
            C.S3_CREDS.update(fetch_imds_creds())
            print("fetched temporary instance-profile S3 credentials")
        except Exception as e:  # noqa: BLE001
            print(f"WARNING: could not fetch IMDS creds ({e}); "
                  f"falling back to credential_chain (needs aws extension)", file=sys.stderr)

    tag = args.tag or time.strftime("%Y%m%d-%H%M%S")
    out_dir = RESULTS_DIR / tag
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"== benchmark run '{tag}' ==")
    print(f"configs: {[c.id for c in cfgs]}")
    print(f"queries: {queries}")
    print(f"engine : {C.ENGINE_LABEL} ({C.ENGINE_BIN})")
    print(f"output : {out_dir}\n")

    if args.dry_run:
        for c in cfgs:
            print(f"--- {c.id} (backend={c.backend}, rg={c.rg_tag}, "
                  f"cold={c.n_cold} discard1={c.discard_first_cold}, warm={c.n_warm}) ---")
            print(f"  db_arg: {C.db_arg(c)}")
            print("  init SQL:")
            print("    " + C.init_sql(c).replace("\n", "\n    "))
        return 0

    raw_rows: list[dict] = []
    agg_rows: list[dict] = []

    for c in cfgs:
        print(f"### config {c.id}", flush=True)
        for q in queries:
            query = load_query(q)
            t0 = time.time()
            try:
                r = measure(c, q, query, args.timeout, args.verbose)
            except Exception as e:  # noqa: BLE001
                print(f"  q{q:02d} ERROR: {e}", flush=True)
                raw_rows.append({"config": c.id, "engine": C.ENGINE_LABEL,
                                 "backend": c.backend, "row_group": c.rg_tag,
                                 "query": q, "phase": "error", "run_idx": -1,
                                 "real_s": "", "error": str(e)[:500]})
                continue
            # raw rows
            for idx, v in enumerate(r["cold_all"]):
                recorded = (not c.discard_first_cold) or idx > 0
                raw_rows.append({"config": c.id, "engine": C.ENGINE_LABEL,
                                 "backend": c.backend, "row_group": c.rg_tag,
                                 "query": q, "phase": "cold", "run_idx": idx,
                                 "real_s": v, "recorded": recorded, "error": ""})
            for idx, v in enumerate(r["warm"]):
                raw_rows.append({"config": c.id, "engine": C.ENGINE_LABEL,
                                 "backend": c.backend, "row_group": c.rg_tag,
                                 "query": q, "phase": "warm", "run_idx": idx,
                                 "real_s": v, "recorded": True, "error": ""})
            agg_rows.append({"config": c.id, "engine": C.ENGINE_LABEL,
                             "backend": c.backend, "row_group": c.rg_tag,
                             "query": q,
                             "cold_recorded_min": min(r["cold_recorded"]) if r["cold_recorded"] else "",
                             "warm_median": r["warm_median"],
                             "warm_min": min(r["warm"]), "warm_max": max(r["warm"])})
            print(f"  q{q:02d}: warm_median={r['warm_median']:.4f}s "
                  f"cold={[round(x,3) for x in r['cold_recorded']]} "
                  f"({time.time()-t0:.1f}s)", flush=True)

    # --- write raw + per-query agg ---
    _write_csv(out_dir / "raw_timings.csv", raw_rows)
    _write_csv(out_dir / "per_query.csv", agg_rows)

    # --- headline per config: sum of medians + geomean of medians ---
    headline: list[dict] = []
    by_cfg: dict[str, list[float]] = {}
    for a in agg_rows:
        by_cfg.setdefault(a["config"], []).append(a["warm_median"])
    for cid, meds in by_cfg.items():
        headline.append({"config": cid, "n_queries": len(meds),
                         "sum_of_medians_s": round(sum(meds), 4),
                         "geomean_of_medians_s": round(geomean(meds), 4)})
    headline.sort(key=lambda h: h["sum_of_medians_s"])
    _write_csv(out_dir / "headline.csv", headline)

    # metadata snapshot
    meta = {"tag": tag, "queries": queries,
            "configs": [c.id for c in cfgs],
            "threads": C.THREADS, "memory_limit": C.MEMORY_LIMIT,
            "sf_tag": C.SF_TAG, "s3_bucket": C.S3_BUCKET, "s3_region": C.S3_REGION,
            "engine": C.ENGINE_BIN, "engine_label": C.ENGINE_LABEL}
    (out_dir / "metadata.json").write_text(json.dumps(meta, indent=2))

    print("\n== headline (sum of per-query warm medians, ascending) ==")
    for h in headline:
        print(f"  {h['config']:32s} Σmedians={h['sum_of_medians_s']:9.3f}s  "
              f"geomean={h['geomean_of_medians_s']:7.4f}s  (n={h['n_queries']})")
    print(f"\nresults in {out_dir}")
    return 0


def _write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        path.write_text("")
        return
    cols: list[str] = []
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


if __name__ == "__main__":
    raise SystemExit(main())
