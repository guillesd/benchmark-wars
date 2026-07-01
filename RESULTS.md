# Benchmark Wars — DuckDB 1.5.4, TPC-H SF100

All numbers below are **DuckDB 1.5.4** (stock release CLI, linux arm64). One engine,
one results file: `results/tpch_sf100_1.5.4.csv`.

## Setup
- **Hardware:** 1× AWS `c7gd.16xlarge` — 64 Graviton3 vCPU, 123 GiB RAM, NVMe (eu-central-1).
- **Workload:** standard 22-query TPC-H suite, scale factor 100 (~100 GB).
- **Methodology:** DuckDB CLI `.timer`, Python-orchestrated, one process per query. Cold = fresh
  process; warm = hot process. **Aggregate = sum of per-query warm medians** (+ geomean), warm runs
  only.

## Headline (warm, 22 queries)

| Storage | Σ warm medians | geomean |
|---|--:|--:|
| **native, local NVMe** | **8.23s** | 0.267s |
| DuckLake, S3 — Parquet V2 (default rg) | 11.47s | 0.381s |
| DuckLake, S3 — Parquet V1 (default rg) | 14.80s | 0.508s |

**DuckDB 1.5.4 on local NVMe completes the full suite in 8.23s on a 64-core box.** Moving to
separated storage (DuckLake over S3) costs ~1.4× on Parquet V2, ~1.8× on Parquet V1.

## Native vs separated storage (DuckLake/S3)

- **native-local is DuckDB's strongest config** — data on local NVMe, 8.23s warm.
- The **DuckLake/S3** configs read remote Parquet (separated storage). Warm Σ medians land at 11.47s
  (Parquet V2) / 14.80s (Parquet V1) — the remote hop is the dominant cost, not compute.

## Parquet V2 follow-up (DuckLake/S3, warm)

Re-wrote the DuckLake data with `parquet_version=2` (same default Snappy compression) and re-ran the
full 22-query suite (2 cold + 3 warm).

| DuckLake/S3 (warm Σ medians) | Total | geomean | lineitem files | data size |
|---|--:|--:|--:|--:|
| Parquet V1 (default) | 14.80s | 0.508 | 31 | 35.7 GB |
| **Parquet V2** | **11.47s** | 0.381 | 26 | 27.4 GB |

- **~22% faster warm**, purely from better encodings (V1 `PLAIN`/`PLAIN_DICTIONARY` →
  V2 `DELTA_BINARY_PACKED`/`RLE_DICTIONARY`), confirmed via `parquet_file_metadata` (format_version 1→2)
  and `parquet_metadata` encodings. Files are ~23% smaller at the same Snappy compression.
- Broad 30–44% per-query warm gains on scan/filter-heavy queries (q17 −44%, q15 −38%, q08 −35%,
  q20/q14 −34%; both V1 and V2 per-query rows are in the results CSV).
- Compression codecs (zstd/gzip/etc.) still untested — a further lever, mainly for cold/transfer.


## Reproduce
See `scripts/aws/provision.sh`, `scripts/install_duckdb.sh`, `scripts/gen_data.sh`, `harness/`.
All numbers in `results/tpch_sf100_1.5.4.csv` (config × parquet_version × query, cold min + warm
min/median/max).
