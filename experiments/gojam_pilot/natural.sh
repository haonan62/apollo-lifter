#!/bin/sh
# Natural-alarm runs: DXCH loop under INHINT with 0..5 padding instructions.
# Usage: AGC_SIM=/path/to/agc_simulation sh natural.sh
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
: "${AGC_SIM:?set AGC_SIM to the agc_simulation checkout}"
OUT="$HERE/results/natural.txt"
: > "$OUT"
for pad in 0 1 2 3 4 5; do
  python3 -I "$HERE/mkrope.py" "$AGC_SIM/roms/rom.v" $pad > /dev/null
  sh "$HERE/build.sh"
  r=$(cd "$HERE" && vvp -n sim +natural=1 2>&1 | grep -E "^GOJAM_AT|^SNAP|TIMEOUT|ERROR|^GOJAM=1" | tail -4 | tr '\n' ' ')
  echo "pad=$pad: $r" >> "$OUT"
done
echo DONE >> "$OUT"
