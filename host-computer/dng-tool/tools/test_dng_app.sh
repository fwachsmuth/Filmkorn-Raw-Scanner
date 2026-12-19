#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
mkdir -p build/dng-tool
clang++ -std=c++17 -O2 -Wall -Wextra -Wpedantic -DFK_TEST -Isrc/dng src/dng/*.cpp tests/dng_driver.cpp -o build/dng-tool/test
python3 -B tests/check_dng_app.py "$@"
