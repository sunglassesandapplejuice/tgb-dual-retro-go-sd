#!/usr/bin/env bash
# ab_filter.sh -- A/B the Game Boy display filters on identical emulated frames.
#
#   make host
#   scripts/ab_filter.sh capture [-f FRAME[,FRAME...]] [-s fit|full|off|custom] -o DIR ROM [ROM...]
#   scripts/ab_filter.sh compare [-t RMSE] [-d DIR] DIR_A DIR_B
#
# The host build can dump the LCD framebuffer after N emulated frames, so the
# same ROM at the same frame always yields the same picture: capture the same
# set from two builds (e.g. master and a branch) and compare matches them
# filter to filter by filename.
#   off   = nearest
#   soft  = gb_scale 1D lane + DMA2D vertical blend (src/porting/gb_scale.c)
#   sharp = FIT: sharp-bilinear gb_scale; FULL: 3:5 lane scaler (screen_blit_v3to5)
#
# Captures are named <rom>-<filter>-<frame>.ppm in DIR, with a capture.txt
# recording the host revision, scaling mode, frames and ROMs. compare prints
# RMSE / mean-abs per matching capture plus an aggregate, writes amplified
# diffs when -d is given, and with -t exits non-zero when the worst RMSE
# exceeds the threshold.

set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)

usage()
{
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
}

[ $# -ge 1 ] || { usage >&2; exit 1; }
cmd=$1
shift

case $cmd in
capture)
    frames=(300)
    scaling=full
    outdir=

    while getopts "f:s:o:h" opt; do
        case $opt in
            f) IFS=',' read -r -a frames <<< "$OPTARG" ;;
            s) scaling=$OPTARG ;;
            o) outdir=$OPTARG ;;
            h) usage; exit 0 ;;
            *) usage >&2; exit 1 ;;
        esac
    done
    shift $((OPTIND - 1))
    roms=("$@")

    if [ -z "$outdir" ]; then
        echo "ab_filter: capture needs -o DIR" >&2
        exit 1
    fi
    if [ ${#roms[@]} -eq 0 ]; then
        usage >&2
        exit 1
    fi
    for rom in "${roms[@]}"; do
        if [ ! -f "$rom" ]; then
            echo "ab_filter: no such ROM: $rom" >&2
            exit 1
        fi
    done
    for frame in "${frames[@]}"; do
        case $frame in
            *[!0-9]*|'') echo "ab_filter: bad frame '$frame'" >&2; exit 1 ;;
        esac
    done
    if [ "$scaling" != full ] && [ "$scaling" != fit ]; then
        echo "ab_filter: note: SHARP is ignored with -s $scaling" >&2
    fi

    host=$root/tgbdual_host
    if [ ! -x "$host" ]; then
        make -C "$root" host
    fi
    mkdir -p "$outdir"
    outdir=$(cd "$outdir" && pwd) # absolute: captures run from a per-run cwd

    # Each capture runs in its own directory so parallel runs never share
    # host_saves/ state; captures themselves go to outdir.
    total=$(( ${#roms[@]} * ${#frames[@]} * 3 ))
    done_count=0
    echo "ab_filter: ${#roms[@]} ROM(s), ${#frames[@]} frame(s), scaling $scaling, out $outdir" >&2
    for rom in "${roms[@]}"; do
        stem=$(basename "$rom")
        stem=${stem%.*}
        stem=${stem// /_}
        for frame in "${frames[@]}"; do
            for filt in off soft sharp; do
                done_count=$((done_count + 1))
                (
                    t0=$SECONDS
                    rundir=$outdir/run/$stem-$frame-$filt
                    mkdir -p "$rundir" && cd "$rundir"
                    SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy \
                    HOST_SCALING=$scaling HOST_FILTER=$filt \
                    HOST_DUMP_PATH=$outdir/$stem-$filt-$frame.ppm HOST_DUMP_FRAME=$frame \
                    "$host" "$rom" >/dev/null 2>&1
                    echo "ab_filter: [$done_count/$total] $stem f$frame $filt done in $((SECONDS - t0))s" >&2
                ) &
            done
            wait
        done
    done

    {
        echo "host_rev: $(git -C "$root" describe --always --dirty 2>/dev/null || echo unknown)"
        echo "scaling: $scaling"
        echo "frames: ${frames[*]}"
        echo "roms: ${roms[*]}"
    } > "$outdir/capture.txt"
    ;;

compare)
    thresh=
    diffdir=

    while getopts "t:d:h" opt; do
        case $opt in
            t) thresh=$OPTARG ;;
            d) diffdir=$OPTARG ;;
            h) usage; exit 0 ;;
            *) usage >&2; exit 1 ;;
        esac
    done
    shift $((OPTIND - 1))

    if [ $# -ne 2 ]; then
        usage >&2
        exit 1
    fi
    dir_a=$1
    dir_b=$2
    for d in "$dir_a" "$dir_b"; do
        if [ ! -d "$d" ]; then
            echo "ab_filter: not a directory: $d" >&2
            exit 1
        fi
    done
    if [ -n "$diffdir" ]; then
        mkdir -p "$diffdir"
    fi

    python3 - "$dir_a" "$dir_b" "${thresh:-}" "$diffdir" <<'PY'
import os
import sys

dir_a, dir_b, thresh, diffdir = sys.argv[1:5]

def read_ppm(path):
    with open(path, 'rb') as f:
        magic, w, h, maxval, px = f.read().split(maxsplit=4)
    assert magic == b'P6' and maxval == b'255', path
    return int(w), int(h), px

def write_ppm(path, w, h, px):
    with open(path, 'wb') as f:
        f.write(b'P6\n%d %d\n255\n' % (w, h))
        f.write(px)

def meta(d):
    path = os.path.join(d, 'capture.txt')
    if not os.path.exists(path):
        return {}
    out = {}
    for line in open(path):
        k, _, v = line.strip().partition(': ')
        out[k] = v
    return out

ma, mb = meta(dir_a), meta(dir_b)
print(f"A={dir_a} ({ma.get('host_rev', 'unknown rev')})")
print(f"B={dir_b} ({mb.get('host_rev', 'unknown rev')})")
if ma.get('scaling') and mb.get('scaling') and ma['scaling'] != mb['scaling']:
    print(f"warning: scaling differs (A {ma['scaling']}, B {mb['scaling']})")

names = sorted(n for n in os.listdir(dir_a) if n.endswith('.ppm'))
missing = [n for n in names if not os.path.exists(os.path.join(dir_b, n))]
extra = [n for n in os.listdir(dir_b) if n.endswith('.ppm') and not os.path.exists(os.path.join(dir_a, n))]
for n in missing:
    print(f"missing in B: {n}")
for n in extra:
    print(f"missing in A: {n}")

scores = []
for n in names:
    if n in missing:
        continue
    wa, ha, a = read_ppm(os.path.join(dir_a, n))
    wb, hb, b = read_ppm(os.path.join(dir_b, n))
    if (wa, ha) != (wb, hb):
        print(f"size mismatch: {n}")
        continue
    se = sa = 0
    for x, y in zip(a, b):
        d = x - y
        se += d * d
        sa += abs(d)
    r = (se / len(a)) ** 0.5
    m = sa / len(a)
    scores.append((r, n))
    print(f"  {n[:-4]:32s} RMSE {r:6.2f}   mean abs {m:6.2f}")
    if diffdir:
        diff = bytes(min(255, abs(x - y) * 6) for x, y in zip(a, b))
        write_ppm(os.path.join(diffdir, 'diff-' + n), wa, ha, diff)

if not scores:
    sys.exit("ab_filter: no captures matched")

scores.sort(reverse=True)
mean = sum(r for r, _ in scores) / len(scores)
print(f"summary: {len(scores)} pairs, RMSE mean {mean:.2f}, max {scores[0][0]:.2f} ({scores[0][1][:-4]})")
if thresh:
    limit = float(thresh)
    if scores[0][0] > limit:
        print(f"FAIL: max RMSE {scores[0][0]:.2f} > {limit}")
        sys.exit(1)
    print(f"OK: max RMSE {scores[0][0]:.2f} <= {limit}")
PY
    ;;

*)
    usage >&2
    exit 1
    ;;
esac
