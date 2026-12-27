#!/bin/sh
# Fetch third-party inputs into third_party/ (gitignored).
#   virtualagc:      AGC sources (+ yaYUL as an encoding reference, yaAGC core for agclift.sim)
#   agc_simulation:  reference rope images (roms/*.v) and the gate-level netlist (agclift.replica)
set -e
ROOT=$(cd "$(dirname "$0")/.." && pwd)
TP="$ROOT/third_party"
mkdir -p "$TP"
VAGC_REV=${VAGC_REV:-master}
SIM_REV=${SIM_REV:-master}
if [ ! -d "$TP/virtualagc/.git" ]; then
  git clone --filter=blob:none --no-checkout https://github.com/virtualagc/virtualagc "$TP/virtualagc"
fi
cd "$TP/virtualagc"
git sparse-checkout init --cone
git sparse-checkout set Luminary099 Luminary116 Luminary131 Luminary210 Comanche055 yaYUL yaAGC
git checkout -q "$VAGC_REV"
if [ ! -d "$TP/agc_simulation/.git" ]; then
  git clone --filter=blob:none --no-checkout https://github.com/virtualagc/agc_simulation "$TP/agc_simulation"
fi
cd "$TP/agc_simulation"
git sparse-checkout init --cone
git sparse-checkout set roms components modules
git checkout -q "$SIM_REV"
echo "virtualagc     $(git -C "$TP/virtualagc" rev-parse HEAD)"
echo "agc_simulation $(git -C "$TP/agc_simulation" rev-parse HEAD)"
