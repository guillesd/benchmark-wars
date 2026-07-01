#!/usr/bin/env bash
# Install the stock DuckDB 1.5.4 CLI for linux aarch64 (Graviton).
set -euo pipefail
VERSION="${1:-v1.5.4}"
DEST="${2:-$HOME/duckdb-1.5.4}"
mkdir -p "$DEST"
cd "$DEST"
URL="https://github.com/duckdb/duckdb/releases/download/${VERSION}/duckdb_cli-linux-arm64.zip"
echo "Downloading $URL"
curl -fL "$URL" -o duckdb_cli.zip
unzip -o duckdb_cli.zip
chmod +x duckdb
./duckdb --version
echo "DuckDB binary: $DEST/duckdb"
