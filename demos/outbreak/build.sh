#!/bin/sh
# Compiles rust/outbreak for the browser and packs it into core.js, next to the page.
#
# Needs Rust with the target wasm32-unknown-unknown (`rustup target add
# wasm32-unknown-unknown`). If wasm-opt is installed, it makes the result smaller.
set -e
cd "$(dirname "$0")/../../rust"
cargo build --release --target wasm32-unknown-unknown -p outbreak
wasm="${CARGO_TARGET_DIR:-target}/wasm32-unknown-unknown/release/outbreak.wasm"
if command -v wasm-opt >/dev/null; then
  wasm-opt -O3 --strip-debug --strip-producers "$wasm" -o "$wasm.small"
  wasm="$wasm.small"
fi
{
  echo "// rust/outbreak, compiled to WebAssembly. Made by build.sh, don't edit."
  printf 'const CORE = "'
  base64 <"$wasm" | tr -d '\n'
  echo '"; // pragma: allowlist secret (it isn'"'"'t one)'
} >../demos/outbreak/core.js
