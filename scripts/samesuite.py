#!/usr/bin/env python3
"""Run the SameSuite APU test ROMs on the TGB Dual regression host.

Unlike the game baselines (regression.py), which detect any change, these ROMs
know the right answer: each compares its results with values measured on real
hardware, then leaves its verdict in the CPU registers.

  scripts/samesuite.py [--update] [--all] [-v] [TEST...]

TEST selects every test whose name contains the given text, for example
"channel_1" or "div_". `make test-samesuite` builds the host and runs them all.

The first run downloads SameSuite (at the commit pinned in
tests/samesuite/expected.tsv) and a pinned RGBDS assembler from GitHub into
build/samesuite, then builds the ROMs there. Nothing is installed system-wide,
and later runs work offline. Needs git, curl and make, on macOS or Linux.

expected.tsv holds the known status of each test: pass, fail, hang, or skip
(not run unless --all: the test targets another hardware revision; we target
CPU-CGB-E). The run fails if a test does worse than its known status. When
tests improve, record it with --update.
"""

import argparse
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import regression

ROOT = regression.ROOT
DEFAULT_EXPECTED = ROOT / "tests" / "samesuite" / "expected.tsv"
WORK_DIR = ROOT / "build" / "samesuite"

SUITE_URL = "https://github.com/LIJI32/SameSuite.git"
RGBDS_VERSION = "1.0.5"
RGBDS_URL = "https://github.com/gbdev/rgbds/releases/download"
RGBDS_MACOS = (
    "rgbds-macos.zip",  # universal binary
    "4fe65fcf3383de06e048e6af2b7524fff1966315307a49c6a37d2c2df1ad969c")
RGBDS_ARCHIVES = {
    ("Darwin", "arm64"): RGBDS_MACOS,
    ("Darwin", "x86_64"): RGBDS_MACOS,
    ("Linux", "x86_64"): (
        "rgbds-linux-x86_64.tar.xz",
        "442bcfc3c18e0ca8c1746640a4808cee3f4c5b234c2965d5f8d648aba1b9dba8"),
}

# Final BC, DE, HL. Any other value means the test never finished.
VERDICTS = {
    ("0305", "080d", "1522"): "pass",
    ("4242", "4242", "4242"): "fail",
}
RANK = {"hang": 0, "fail": 1, "pass": 2}
STATUSES = (*RANK, "skip")

ROW = 8
WRAM_BASE = 0xC000
WRAM_LEN = 0x2000  # banks 0 and 1, enough for every result table
# Offset of WRAM in the savestate of a CGB ROM without cartridge RAM; see
# build_layout() in host/host_regress.c: s.regs, s.rom, s.sram, cpu.banks,
# cpu.regs.
STATE_WRAM = 38 + 48 + 0x2000 + 8 + 14


class SuiteError(Exception):
    pass


def read_expected(path):
    """Return (pinned commit, {name: [status, note]})."""
    commit, tests = None, {}
    for lineno, line in enumerate(path.read_text().splitlines(), 1):
        if m := re.match(r"# commit: (\S+)$", line):
            commit = m.group(1)
        if not line.strip() or line.startswith("#"):
            continue
        name, status, note = (line.split("\t") + ["", ""])[:3]
        if status not in STATUSES:
            raise SuiteError(f"{path}:{lineno}: bad status '{status}'")
        tests[name] = [status, note]
    if not commit:
        raise SuiteError(f"{path}: missing '# commit:' line")
    return commit, tests


def write_expected(path, tests):
    header = [l for l in path.read_text().splitlines() if l.startswith("#")]
    rows = ["\t".join([name, *fields]).rstrip()
            for name, fields in sorted(tests.items())]
    path.write_text("\n".join(header + rows) + "\n")


def run_tool(what, *cmd, **kwargs):
    """Run a command quietly; on failure, raise with the end of its output."""
    try:
        proc = subprocess.run([str(c) for c in cmd], text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              **kwargs)
    except FileNotFoundError:
        raise SuiteError(f"{what}: '{cmd[0]}' is not installed") from None
    if proc.returncode:
        raise SuiteError(f"{what} failed:\n"
                         + "\n".join(proc.stdout.splitlines()[-20:]))


def get_rgbds():
    """Download RGBDS once; return the directory holding its binaries."""
    out = WORK_DIR / f"rgbds-{RGBDS_VERSION}"
    if out.exists():
        return out
    host = (platform.system(), platform.machine())
    if host not in RGBDS_ARCHIVES:
        # No official binary, e.g. Linux on ARM: use the system's, if any.
        if rgbasm := shutil.which("rgbasm"):
            return Path(rgbasm).parent
        raise SuiteError(f"no RGBDS binary for {' '.join(host)}: install "
                         "RGBDS so that rgbasm is in PATH")
    name, sha256 = RGBDS_ARCHIVES[host]
    print(f"samesuite: downloading RGBDS {RGBDS_VERSION}", flush=True)
    with tempfile.TemporaryDirectory(dir=WORK_DIR) as tmp:
        archive, files = Path(tmp) / name, Path(tmp) / "files"
        run_tool("RGBDS download", "curl", "-fsSL", "--retry", "3",
                 "-o", archive, f"{RGBDS_URL}/v{RGBDS_VERSION}/{name}")
        if hashlib.sha256(archive.read_bytes()).hexdigest() != sha256:
            raise SuiteError(f"{name}: checksum mismatch")
        if name.endswith(".zip"):
            with zipfile.ZipFile(archive) as z:
                z.extractall(files)
        else:
            with tarfile.open(archive) as tar:
                tar.extractall(files, filter="data")
        bin_dir = next(files.rglob("rgbasm")).parent
        for tool in ("rgbasm", "rgblink", "rgbfix"):
            (bin_dir / tool).chmod(0o755)  # zipfile drops permissions
        bin_dir.rename(out)
    return out


def restore_ldh(src):
    """Encode loads between A and [$FFxx] as ldh, like the original ROMs.

    The expected results were measured on ROMs assembled by older RGBDS
    versions, which turned `ld [$FFxx], a` (4 cycles) into `ldh` (3 cycles) by
    default. Current versions do not, which would shift the measurements."""
    io = r"\[(?:r[A-Z]\w*|\$[fF]{2}[0-9a-fA-F]{2})\]"  # all r* names are $FFxx
    load = re.compile(rf"\bld(\s+(?:{io}\s*,\s*a|a\s*,\s*{io})(?!\w))")
    for path in [*src.rglob("*.asm"), *src.rglob("*.inc")]:
        text = path.read_text()
        if (fixed := load.sub(r"ldh\1", text)) != text:
            path.write_text(fixed)


def build_roms(commit):
    """Fetch and assemble the pinned commit once; return its directory."""
    out = WORK_DIR / f"roms-{commit}-ldh"
    if out.exists():
        return out
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    rgbds = get_rgbds()
    print(f"samesuite: downloading and building ROMs ({commit[:7]})",
          flush=True)
    with tempfile.TemporaryDirectory(dir=WORK_DIR) as tmp:
        src = Path(tmp) / "src"
        # git checks the content against the pinned commit hash.
        run_tool("SameSuite download", "git", "init", "-q",
                 "--template=", src)
        run_tool("SameSuite download", "git", "-C", src, "fetch", "-q",
                 "--depth", "1", SUITE_URL, commit)
        run_tool("SameSuite download", "git", "-C", src, "checkout", "-q",
                 "FETCH_HEAD")
        restore_ldh(src)
        env = {**os.environ, "PATH": f"{rgbds}{os.pathsep}{os.environ['PATH']}"}
        run_tool("ROM build", "make", "-C", src, "-j8", env=env)
        src.rename(out)  # only a complete build is kept
    return out


def load_tables(rom, state):
    """Return (expected, actual) result bytes of a finished test."""
    asm = rom.with_suffix(".asm").read_text()
    symbols = {}
    for line in rom.with_suffix(".sym").read_text().splitlines():
        if m := re.match(r"[0-9a-f]+:([0-9a-f]{4}) (\S+)$", line):
            symbols[m.group(2)] = int(m.group(1), 16)
    if m := re.search(r"RESULTS_START\s+EQU\s+\$([0-9a-fA-F]+)", asm):
        symbols["RESULTS_START"] = int(m.group(1), 16)
    rows = re.search(r"RESULTS_N_ROWS\s+EQU\s+(\d+)", asm)
    if not rows or not {"RESULTS_START", "CorrectResults"} <= set(symbols):
        raise SuiteError(f"{rom.stem}: cannot locate its result tables")
    size = int(rows.group(1)) * ROW
    start = symbols["RESULTS_START"] - WRAM_BASE
    correct = symbols["CorrectResults"]
    wram = state.read_bytes()[STATE_WRAM:STATE_WRAM + WRAM_LEN]
    return (rom.read_bytes()[correct:correct + size],
            wram[start:start + size])


def format_diff(want, got):
    """Result rows that differ; wrong bytes are shown as got!expected."""
    lines = []
    for at in range(0, len(want), ROW):
        w, g = want[at:at + ROW], got[at:at + ROW]
        if w != g:
            cells = (f"{b:02x}   " if a == b else f"{b:02x}!{a:02x}"
                     for a, b in zip(w, g))
            lines.append(f"    +{at:02x}: " + " ".join(cells).rstrip())
    return lines


def run_test(args, rom):
    """Return (status, matching bytes, total bytes, notes, diff lines)."""
    name = rom.stem
    raw_dir = WORK_DIR / "raw" / name
    shutil.rmtree(raw_dir, ignore_errors=True)
    manifest = regression.run_capture(
        args.host, name, "gbc", args.frames, rom,
        WORK_DIR / "current" / f"{name}.txt", regression.DEFAULT_CONFIG,
        raw_dir=raw_dir, raw_frames=str(args.frames - 1), timeout=args.timeout)
    _, frames = regression.parse_manifest(manifest)
    last = frames[max(frames)]
    regs = tuple(last[f"cpu.{r}"] for r in ("bc", "de", "hl"))
    status = VERDICTS.get(regs, "hang")

    want, got = load_tables(rom, next(raw_dir.glob("*.state")))
    if status == "hang":
        return status, 0, len(want), f"stuck at pc={last['cpu.pc']}", []
    if (status == "pass") != (want == got):
        raise SuiteError(f"{name}: verdict '{status}' contradicts the results "
                         "in WRAM (did the savestate layout change?)")
    note = ""
    if status == "pass" and not any(want):
        note = "weak: expects only zeros"
    matching = sum(a == b for a, b in zip(want, got))
    return status, matching, len(want), note, format_diff(want, got)


def run(args):
    commit, known = read_expected(args.expected)
    if not args.host.exists():
        raise SuiteError(f"host binary not found: {args.host} "
                         "(run 'make host HOST_REGRESS=1')")
    roms = {p.stem: p for p in
            build_roms(commit).glob("apu/**/*.gb")}
    if gone := sorted(set(known) - set(roms)):
        raise SuiteError("no ROM for: " + ", ".join(gone))

    names = sorted(n for n in roms
                   if not args.tests or any(t in n for t in args.tests))
    if not names:
        raise SuiteError("no test matches: " + " ".join(args.tests))
    skipped = [n for n in names
               if known.get(n, [""])[0] == "skip" and not args.all]
    names = [n for n in names if n not in skipped]

    counts = dict.fromkeys(RANK, 0)
    worse, better, matched, total = [], [], 0, 0
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = pool.map(lambda n: run_test(args, roms[n]), names)
        for name, (status, ok, size, note, diff) in zip(names, results):
            counts[status] += 1
            matched += ok
            total += size
            before = known.get(name, [None])[0]
            tag = ""
            if before is None:
                tag = "NEW"
                better.append(name)
            elif before != "skip" and RANK[status] != RANK[before]:
                regressed = RANK[status] < RANK[before]
                (worse if regressed else better).append(name)
                tag = f"{'REGRESSED' if regressed else 'IMPROVED'} from {before}"
            extra = "  ".join(x for x in (tag, note) if x)
            print(f"{status.upper():4}  {ok:3}/{size:<3} {name}"
                  + (f"  [{extra}]" if extra else ""))
            if args.verbose or name in worse:
                print(*diff, sep="\n", end="\n" if diff else "")
            if args.update and before != "skip":
                known.setdefault(name, ["", ""])[0] = status

    print(f"summary: {counts['pass']} passed, {counts['fail']} failed, "
          f"{counts['hang']} hung, {len(skipped)} skipped; "
          f"{matched}/{total} result bytes correct")
    if args.update:
        write_expected(args.expected, known)
        print(f"updated {args.expected}")
        return 0
    if better:
        print("improved or new (record with --update): " + ", ".join(better))
    if worse:
        print("REGRESSED: " + ", ".join(worse))
    return 1 if worse else 0


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tests", nargs="*", metavar="TEST")
    parser.add_argument("--update", action="store_true",
                        help="record current results as the known statuses")
    parser.add_argument("--all", action="store_true",
                        help="also run tests marked skip")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="show wrong bytes, as got!expected")
    parser.add_argument("--host", type=regression.expand_path,
                        default=os.environ.get("TGB_HOST",
                                               str(regression.DEFAULT_HOST)))
    parser.add_argument("--expected", type=Path, default=DEFAULT_EXPECTED)
    parser.add_argument("--frames", type=int, default=600,
                        help="frames before a test counts as hung")
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--jobs", "-j", type=int, default=os.cpu_count() or 1)
    try:
        return run(parser.parse_args())
    except (SuiteError, RuntimeError, OSError, ValueError) as e:
        print(f"samesuite: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
