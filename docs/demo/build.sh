#!/usr/bin/env bash
# Join the slides (scenes 1, 7, 8) and the recorded terminal scenes into one video,
# with a caption over the node failure. Needs ffmpeg and Google Chrome.
#   docs/demo/build.sh   -> docs/demo/demo-full-vm.mp4
# NOTE1 and NOTE2 are seconds into SCENES and match one recording: check them after
# re-recording. SCENE6_LABEL is shown over scene 6 if set.
set -euo pipefail
cd "$(dirname "$0")"
SCENES=${SCENES:-vm-scenes-2-5.mp4}
SCENE6=${SCENE6:-vm-scenes-6.mp4}
OUT=${OUT:-demo-full-vm.mp4}
NOTE1=${NOTE1:?seconds, e.g. 247,281.5: stopped node still shows Running, first watch}
NOTE2=${NOTE2:?the same after the 2-minutes-later card}
SCENE6_LABEL=${SCENE6_LABEL:-}
CHROME=${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}
# slide:seconds, long enough to read that slide's Say lines aloud
BEFORE=(problem:36)
AFTER=(exp1:30 exp2:17 exp3:20 exp4:26 live:18 wrap:24)

tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT

shot() {
  local out="$tmp/$1.png" pid
  "$CHROME" --headless --disable-gpu --hide-scrollbars --allow-file-access-from-files \
    --default-background-color=00000000 --user-data-dir="$tmp/chrome" \
    --window-size=1920,1080 --screenshot="$out" "file://$PWD/slides/slides.html#$1" >/dev/null 2>&1 &
  pid=$!   # headless Chrome may not exit by itself after the screenshot
  for _ in $(seq 60); do [ -s "$out" ] && break; sleep 0.5; done
  sleep 1; kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true
  [ -s "$out" ] || { echo "could not render slide $1" >&2; exit 1; }
}

args=(-i "$SCENES" -i "$SCENE6"); n=2; filter=""; pre=""; post=""
add() {  # add SLIDE:SECONDS; sets $label
  local name=${1%%:*} secs=${1##*:}
  shot "$name"
  args+=(-loop 1 -framerate 25 -t "$secs" -i "$tmp/$name.png")
  filter+="[$n:v]format=yuv420p,setsar=1[s$n];"; label="[s$n]"; n=$((n + 1))
}
for s in "${BEFORE[@]}"; do add "$s"; pre+=$label; done
for s in "${AFTER[@]}"; do add "$s"; post+=$label; done
segments=$n
shot note; args+=(-i "$tmp/note.png")
filter+="[0:v][$n:v]overlay=enable='between(t,${NOTE1/,/\\,})+between(t,${NOTE2/,/\\,})',fps=25,format=yuv420p,setsar=1[term];"
if [ -n "$SCENE6_LABEL" ]; then
  shot "$SCENE6_LABEL"; n=$((n + 1)); args+=(-i "$tmp/$SCENE6_LABEL.png")
  filter+="[1:v][$n:v]overlay,fps=25,format=yuv420p,setsar=1[live];"
else
  filter+="[1:v]fps=25,format=yuv420p,setsar=1[live];"
fi
filter+="${pre}[term][live]${post}concat=n=$segments:v=1:a=0[v]"
ffmpeg -v error -y "${args[@]}" -filter_complex "$filter" -map '[v]' \
  -c:v libx264 -crf 18 -preset medium -movflags +faststart "$OUT"
echo "wrote docs/demo/$OUT ($(ffprobe -v error -show_entries format=duration -of csv=p=0 "$OUT")s)"
