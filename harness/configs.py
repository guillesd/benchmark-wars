"""Benchmark matrix + global knobs for the DuckDB TPC-H benchmark-wars harness.

Everything that differs between the local smoke test (laptop) and the EC2 box is
driven by environment variables so the same code runs in both places.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# --- Paths / global knobs (override via env on the box) ---------------------

# Engine binary: stock DuckDB 1.5.4 CLI (on PATH by default).
ENGINE_BIN = os.environ.get("DUCKDB", "duckdb")
ENGINE_LABEL = "duckdb-1.5.4"

# Where data + temp live. /mnt/nvme on the box; a local dir for smoke tests.
DATA_DIR = Path(os.environ.get("BENCH_DATA_DIR", "/mnt/nvme"))
TEMP_DIR = Path(os.environ.get("BENCH_TEMP_DIR", str(DATA_DIR / "duckdb_tmp")))

# Source TPC-H parquet (produced by tpchgen-cli), one subdir per table.
PARQUET_DIR = Path(os.environ.get("BENCH_PARQUET_DIR", str(DATA_DIR / "tpch_parquet")))

# Native DuckDB database file (tables materialised from the parquet).
NATIVE_DB = Path(os.environ.get("BENCH_NATIVE_DB", str(DATA_DIR / "tpch.duckdb")))

# S3 / DuckLake.
S3_BUCKET = os.environ.get("BENCH_S3_BUCKET", "benchmark-wars-experiment")
S3_REGION = os.environ.get("BENCH_S3_REGION", "eu-central-1")
# Scale factor tag used in S3 prefixes + metadata file names (e.g. "sf100", "sf1").
SF_TAG = os.environ.get("BENCH_SF_TAG", "sf100")

# Engine knobs held constant across all configs.
THREADS = int(os.environ.get("BENCH_THREADS", "64"))
MEMORY_LIMIT = os.environ.get("BENCH_MEMORY_LIMIT", "120GB")  # headroom under 128 GB

# Run counts.
N_WARM = int(os.environ.get("BENCH_N_WARM", "3"))
N_COLD_NATIVE = 1
N_COLD_S3 = 2  # first cold warms the S3 prefix and is discarded

TPCH_DEFAULT_ROW_GROUP = 122880  # DuckLake/DuckDB default, for the "default" variant
TPCH_CUSTOM_ROW_GROUP = 5_111_943

# Populated at runtime (run_benchmark) with temporary instance-profile creds so
# we can use a plain httpfs S3 secret and avoid the heavyweight `aws` extension.
S3_CREDS: dict[str, str] = {}


def s3_secret_sql() -> str:
    if S3_CREDS:
        return (
            "CREATE OR REPLACE SECRET s3 (TYPE s3, "
            f"KEY_ID '{S3_CREDS['key_id']}', SECRET '{S3_CREDS['secret']}', "
            f"SESSION_TOKEN '{S3_CREDS['token']}', REGION '{S3_REGION}');"
        )
    # fallback (needs the aws extension): credential chain
    return f"CREATE OR REPLACE SECRET s3 (TYPE s3, PROVIDER credential_chain, REGION '{S3_REGION}');"


@dataclass(frozen=True)
class RunConfig:
    id: str                       # unique config id, used in result rows
    backend: str                  # "native" | "ducklake_s3"
    row_group: int | None = None  # DuckLake rowgroup size; None = native/default
    n_cold: int = N_COLD_NATIVE
    n_warm: int = N_WARM
    discard_first_cold: bool = False

    @property
    def is_s3(self) -> bool:
        return self.backend == "ducklake_s3"

    @property
    def rg_tag(self) -> str:
        return "default" if self.row_group is None else str(self.row_group)

    @property
    def lake_data_path(self) -> str:
        return f"s3://{S3_BUCKET}/{SF_TAG}-{self.rg_tag}/"

    @property
    def lake_meta_path(self) -> Path:
        return DATA_DIR / f"lake_meta_{SF_TAG}_{self.rg_tag}.duckdb"


def _matrix() -> list[RunConfig]:
    cfgs: list[RunConfig] = [
        RunConfig(id="native", backend="native",
                  n_cold=N_COLD_NATIVE, discard_first_cold=False),
    ]
    # DuckLake/S3: 2 row-group sizes
    for rg in (None, TPCH_CUSTOM_ROW_GROUP):  # None => DuckLake default (122880)
        cfgs.append(RunConfig(
            id=f"ducklake_rg{'default' if rg is None else rg}",
            backend="ducklake_s3", row_group=rg,
            n_cold=N_COLD_S3, discard_first_cold=True,
        ))
    return cfgs


CONFIGS: list[RunConfig] = _matrix()


# --- init SQL builders ------------------------------------------------------

def _common_sets() -> list[str]:
    sets = [
        f"SET threads={THREADS};",
        f"SET memory_limit='{MEMORY_LIMIT}';",
        f"SET temp_directory='{TEMP_DIR}';",
    ]
    return sets


def init_sql(cfg: RunConfig) -> str:
    """Untimed -init SQL for a config. The measured query runs afterwards."""
    lines: list[str] = list(_common_sets())

    if cfg.is_s3:
        lines += [
            "LOAD httpfs;",
            "LOAD ducklake;",
            s3_secret_sql(),
            "SET httpfs_connection_caching=true;",
            f"ATTACH 'ducklake:{cfg.lake_meta_path}' AS lake (DATA_PATH '{cfg.lake_data_path}');",
            "USE lake;",
        ]
    return "\n".join(lines) + "\n"


def db_arg(cfg: RunConfig) -> str:
    """The positional database argument for the CLI."""
    return str(NATIVE_DB) if cfg.backend == "native" else ":memory:"
