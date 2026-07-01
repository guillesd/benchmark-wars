#!/usr/bin/env bash
# One-time: generate TPC-H parquet with tpchgen-cli, then load the native
# DuckDB file and both DuckLake/S3 row-group variants from that same parquet.
#
# Env (defaults match harness/configs.py):
#   SF                 scale factor (default 100)
#   BENCH_DATA_DIR     /mnt/nvme
#   BENCH_PARQUET_DIR  $BENCH_DATA_DIR/tpch_parquet
#   BENCH_NATIVE_DB    $BENCH_DATA_DIR/tpch.duckdb
#   BENCH_S3_BUCKET    benchmark-wars-experiment
#   BENCH_S3_REGION    eu-central-1
#   BENCH_SF_TAG       sf100
#   DUCKDB             duckdb binary to use for loading (default: `duckdb`)
#   CUSTOM_RG          custom row-group size (default 5111943)
set -euo pipefail

SF="${SF:-100}"
DATA_DIR="${BENCH_DATA_DIR:-/mnt/nvme}"
PARQUET_DIR="${BENCH_PARQUET_DIR:-$DATA_DIR/tpch_parquet}"
NATIVE_DB="${BENCH_NATIVE_DB:-$DATA_DIR/tpch.duckdb}"
S3_BUCKET="${BENCH_S3_BUCKET:-benchmark-wars-experiment}"
S3_REGION="${BENCH_S3_REGION:-eu-central-1}"
SF_TAG="${BENCH_SF_TAG:-sf100}"
DUCKDB="${DUCKDB:-duckdb}"
CUSTOM_RG="${CUSTOM_RG:-5111943}"

TABLES=(nation region supplier customer part partsupp orders lineitem)

echo "== 1. generate parquet (sf=$SF) -> $PARQUET_DIR =="
if [ ! -d "$PARQUET_DIR" ] || [ -z "$(ls -A "$PARQUET_DIR" 2>/dev/null)" ]; then
  mkdir -p "$PARQUET_DIR"
  tpchgen-cli parquet -s "$SF" --output-dir "$PARQUET_DIR"
else
  echo "  $PARQUET_DIR already populated, skipping generation"
fi
ls -la "$PARQUET_DIR" | head

# Detect layout: flat ($DIR/lineitem*.parquet) vs nested ($DIR/lineitem/*.parquet).
glob_for() {  # $1 = table name -> echoes a duckdb read_parquet glob
  local t="$1"
  # Exact single-file first (tpchgen default: <dir>/<table>.parquet). Matching
  # a bare "<t>*" would wrongly catch partsupp.parquet for t=part.
  if [ -f "$PARQUET_DIR/$t.parquet" ]; then
    echo "$PARQUET_DIR/$t.parquet"
  elif compgen -G "$PARQUET_DIR/$t/"'*.parquet' > /dev/null; then
    echo "$PARQUET_DIR/$t/*.parquet"        # nested dir (e.g. --parts)
  else
    echo "$PARQUET_DIR/$t."'*.parquet'      # parts: <table>.<n>.parquet
  fi
}

build_load_sql() {  # emits CREATE TABLE ... AS SELECT for all 8 tables
  for t in "${TABLES[@]}"; do
    echo "CREATE OR REPLACE TABLE $t AS SELECT * FROM read_parquet('$(glob_for "$t")');"
  done
}

echo "== 2. load native DuckDB file -> $NATIVE_DB =="
{ build_load_sql; } | "$DUCKDB" "$NATIVE_DB"
"$DUCKDB" "$NATIVE_DB" -noheader -list -c \
  "SELECT 'lineitem' t, count(*) n FROM lineitem UNION ALL SELECT 'orders', count(*) FROM orders;"

load_ducklake() {  # $1 = variant tag (default|<rows>), $2 = row_group (empty for default)
  local tag="$1" rg="$2"
  local meta="$DATA_DIR/lake_meta_${SF_TAG}_${tag}.duckdb"
  local data_path="s3://$S3_BUCKET/${SF_TAG}-${tag}/"
  echo "== 3. load DuckLake variant '$tag' -> $data_path =="
  rm -f "$meta"
  {
    echo "LOAD httpfs; LOAD ducklake;"
    echo "CREATE OR REPLACE SECRET s3 (TYPE s3, PROVIDER credential_chain, REGION '$S3_REGION');"
    echo "ATTACH 'ducklake:$meta' AS lake (DATA_PATH '$data_path');"
    echo "USE lake;"
    [ -n "$rg" ] && echo "CALL lake.set_option('parquet_row_group_size', $rg);"
    build_load_sql
  } | "$DUCKDB" :memory:
  echo "  verify row-group layout for lineitem:"
  "$DUCKDB" :memory: -noheader -list -c \
    "LOAD httpfs; CREATE SECRET s3 (TYPE s3, PROVIDER credential_chain, REGION '$S3_REGION'); \
     SELECT DISTINCT row_group_num_rows FROM parquet_metadata('${data_path}main/ducklake-*lineitem*.parquet') LIMIT 5;" \
     2>/dev/null || echo "  (inspect manually with parquet_metadata once paths are known)"
}

load_ducklake "default" ""
load_ducklake "$CUSTOM_RG" "$CUSTOM_RG"

echo "== done =="
