#!/bin/sh
# Build the GOJAM test bench against a checkout of virtualagc/agc_simulation.
# Usage: AGC_SIM=/path/to/agc_simulation sh build.sh
# Expects the rope at $AGC_SIM/roms/rom.v (write it with mkrope.py) and the
# MRAM write-log patch applied to a copy at ./inst/MR0A16A.v.
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
: "${AGC_SIM:?set AGC_SIM to the agc_simulation checkout}"
if [ ! -f "$HERE/inst/MR0A16A.v" ]; then
  mkdir -p "$HERE/inst"
  cp "$AGC_SIM/components/MR0A16A.v" "$HERE/inst/MR0A16A.v"
  (cd "$HERE/inst" && patch MR0A16A.v < "$HERE/MR0A16A-memw-log.patch")
fi
SRC=$(cd "$AGC_SIM" && make -n test_agc 2>/dev/null | grep iverilog | sed 's/iverilog -o test_agc //')
FILES=$(echo "$SRC" | tr ' ' '\n' | grep -v '^$' | grep -v test_agc.v | grep -v components/MR0A16A.v | sed "s|^|$AGC_SIM/|")
iverilog -g2005 -I "$HERE" -o "$HERE/sim" $FILES "$HERE/inst/MR0A16A.v" "$HERE/tb.v" 2>&1 | grep -vi warning || true
