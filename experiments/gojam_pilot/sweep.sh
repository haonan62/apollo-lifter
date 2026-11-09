#!/bin/sh
# Injection sweep: STRT2 pulse at memory cycles 2..6 x time pulses T01..T12.
# Usage: AGC_SIM=/path/to/agc_simulation sh sweep.sh   (writes results/sweep.tsv)
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
: "${AGC_SIM:?set AGC_SIM to the agc_simulation checkout}"
python3 -I "$HERE/mkrope.py" "$AGC_SIM/roms/rom.v" > /dev/null
sh "$HERE/build.sh"
OUT="$HERE/results/sweep.tsv"
: > "$OUT"
for m in 2 3 4 5 6; do
  for t in 1 2 3 4 5 6 7 8 9 10 11 12; do
    s=$(cd "$HERE" && vvp -n sim +mct=$m +tp=$t +width=100 2>&1 | grep '^SNAP' | sed 's/^SNAP //' || true)
    printf '%s\t%s\t%s\n' "$m" "$t" "$s" >> "$OUT"
  done
done
