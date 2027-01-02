# APU accuracy: handoff

State on 2027-01-02. Catch-up APU emulation is in place for everything the CPU can
read, and all 63 SameSuite APU tests we target pass. Sound still comes from the old
`render()`. Cost on the device is within the limits; writes have been made cheaper
since. Next: profile again, then decide whether sound should use the new model. Branch `experiments`, here and in `external/tgbdual-go`.

## Done so far

| Commit | What |
|---|---|
| `0190f3b` | SameSuite APU runner: `scripts/samesuite.py`, `tests/samesuite/expected.tsv` |
| `079656e` | Device APU profiler: `make APU_PROFILE=1`, `src/porting/apu_profile.cpp` |
| `93e6c68` (submodule) | APU write queue 256 -> 768; no write is lost when it fills |
| `048557f` | Submodule bump for the above |
| `d02f79c` | SameSuite ROMs rebuilt as they were measured, see "SameSuite" |
| `578ce66`..`fed410d` | CPU-visible model: NR52, DIV sequencer, PCM12, PCM34 wave, PCM34 noise |
| `b1bc7a4` | DIV reads use the exact cycle of the access |

The queue bug: Pokémon Yellow's speech makes up to 391 APU writes per frame and
the device dropped those past 256. 768 covers the 735 writes per frame `render()`
can place (one per output sample). Beyond that, `flush_que()` applies the queued
writes at once: their timing is lost, their effect is not.

## Commands

```bash
make test            # 76 game baselines (600 frames each, no input; includes PCM)
make test-samesuite  # fails only if a test gets worse than expected.tsv
python3 scripts/samesuite.py -v div_write       # some tests, wrong bytes as got!expected
python3 scripts/samesuite.py --update           # record improvements
make docker DOCKER=/opt/podman/bin/podman APU_PROFILE=1   # device build with profiler
```

- On this Mac `docker` is a shell alias for podman, which `make` cannot see; hence
  `DOCKER=`. If the VM is stopped: `/opt/podman/bin/podman machine start`.
- The profiler appends to `/apuprof.txt` on the SD card every 300 frames, pausing
  emulation while it writes. No debug probe needed.

## Performance baseline (device, 340 MHz overclock)

Cycles per frame. A frame is 5.67M cycles at 340 MHz, 4.67M at the stock 280 MHz.
The last two columns convert to 280 MHz and are approximate.

| Game | APU avg | APU worst | Writes/frame avg / max | APU at 280 MHz, avg / worst | Whole emulator at 280 MHz, avg / worst |
|---|---|---|---|---|---|
| Donkey Kong Land | 267k | 646k | 2.4 / 52 | 5.7% / 13.8% | 64% / 93% |
| Wario Land II | 279k | 496k | 3.1 / 56 | 6.0% / 10.6% | 48% / 88% |
| Pokémon Yellow | 250k | 447k | 6.1 / 391 | 5.4% / 9.6% | 51% / 97% |

- Over 99% of APU time is `render()`. A write costs about 250-390 cycles.
- Reads are rare: at most 21 per frame in these games.
- At an assumed 300 extra cycles per access, catch-up costs under 0.1% in normal
  play and about 2.5% in Pokémon Yellow's speech frames.
- Proposed limit: +3% of a 280 MHz frame typical, +6% worst case. Worst frames are
  already near 100%, so avoid adding per-sample or per-instruction work.
- Suspected cause of the 480-646k spikes, not isolated: `noi_produce()` steps the
  LFSR one bit at a time, up to about 24 times per sample.
- ITCM: about 39 KB of 64 KB used. `tgbdual_apu.o` is linked there, so new code in
  that file lands in ITCM; a new source file needs a line in `ld/tgbdual_core.ld`.

## How the APU works today

There are two independent models:

- **`apu_model`** (`gb_core/tgbdual_apu_model.cpp`): what the CPU sees. NR52, PCM12,
  PCM34, wave RAM and DIV reads come from it.
- **`apu_snd`** (`gb_core/tgbdual_apu.cpp`): sound. `render()` runs once per frame and
  replays the write queue against `stat_cpy` while producing 735 samples. `stat` is
  its CPU-side twin; only old save states and the sound timing below still need it.

`apu_model` catches up only on an APU write, a read of one of the registers above, a
DIV write, a speed switch, a save state, and once per frame. Nothing runs per
instruction. Catch-up jumps with divisions and only stops at DIV events (512 Hz) and
sweep deadlines. LFSR steps are counted, then applied up to 14 at a time when PCM34
is read or NR43 is written.

`apu::access_clock()` gives the machine cycle of an access. It looks at the bytes
before PC to recognise the instruction, so it costs nothing elsewhere. A data byte
could in theory be mistaken for an opcode; the error would be one or two cycles.

TIMA still uses `cpu::div_clock`, which has the time of the start of the instruction.

Known gaps:

1. Registers other than NR52 read back the raw written byte, without the unused-bit
   masks, and are not cleared by powering the APU off.
2. Sound only: `update()` has one `static counter` shared by the CPU-side and
   sound-side calls, which probably disturbs envelope and sweep timing *(by reading)*.
   Removing the CPU-side calls therefore changes the sound.
3. Sound only: duty/wave/LFSR positions are statics and are not in save states
   *(by reading)*.
4. A few DMG details are not covered by any test we run: wave RAM access while
   channel 3 plays, and length counters while the APU is off. Corruption of wave RAM
   by a retrigger is not emulated.
5. A speed switch does not reset DIV.

## Cost of the model

Measured on the device on 2027-01-02 (340 MHz), against the 2027-01-01 logs. Cycles;
percentages are of a 280 MHz frame, 4.67M cycles.

| | Before | After | Change |
|---|---|---|---|
| Write, Pokémon Yellow speech frame (391 writes) | 160 | 737 | +577 per write |
| Same frame, worst APU | 447k | 688k | +242k, 5.2% (limit 6%) |
| Same 300 frames, whole emulator, average | 2188k | 2253k | +65k, 1.4% |
| All writes, average per frame, Donkey Kong Land | 1.0k | 8.4k | +7k, 0.2% (limit 3%) |
| All writes, average per frame, Wario Land II | 0.9k | 4.0k | +3k, 0.1% |
| Worst whole-emulator frame, Pokémon Yellow | 4517k | 4528k | not in a speech frame |

Within both limits, but speech frames are close to theirs. ITCM use is 43.9 KB of 64.

These numbers predate the cheaper writes, which have not been profiled yet:

- `NR32`, `NR50` and `NR51` are only stored, so writing them no longer syncs the model.
  Yellow's speech routine ends in an `NR32` write.
- `sync()` only counts ticks and handles DIV events. Each channel runs its share in
  `catch_up()`, when its state is needed. Anything new that reads or changes a
  channel's timing, or stops it, must call `catch_up()` first.

On the Mac: a write 15.6 to 12 ns, a DIV read 9.4 to 3.1 ns, an idle frame 288 to
165 ns (the benchmark leaves out `access_clock()` and the sound side).

The profiler's "apu" line includes NR52 reads and writes, but not DIV and PCM reads or
DIV writes; those only show up in "emu".

## Next steps

1. **Profile again**, above all Yellow's speech. If other writes still matter,
   look at `access_clock()`, which reads up to three opcode bytes per access.
2. **Decide whether sound should use the new model.** It already has every channel's
   output; `render()` would need it at each sample, which is a different cost.

## SameSuite

63 pass, 7 skipped; 4616 of 4616 result bytes correct. Tests for other hardware
revisions stay `skip`; we target CPU-CGB-E.

- The expected results were measured on ROMs assembled by an old RGBDS, which turned
  `ld [$FFxx], a` into the one-cycle-shorter `ldh`. `samesuite.py` applies the same
  change to the sources. Without it, tests that write DIV this way are shifted by one cycle.
- `channel_3_stop_delay` is a weak pass: it expects only zeros.

## Rules for each change

- No game-specific fixes; favour emulation accuracy.
- `make test` and `make test-samesuite` must both pass. Baselines cover state as well
  as PCM, so fixing NR52 or adding saved fields can change them. Find the first
  differing frame and explain it before running `regression.py run --update`.
- New saved fields need a save-state version bump; old states must still load. See
  the `version` handling in `gb::serialize()`.
- Baselines use no input. To check sound in later scenes, compare the PCM of the old
  and new builds with scripted button presses, as was done for the queue fix.
- `apu_model_state` is saved as is. Changing it requires a new save-state version and
  the matching size in `host/host_regress.c`. It is not hashed in the game baselines.
- Catching up in one jump must equal catching up tick by tick. This was checked with a
  throwaway fuzzer comparing two `apu_model` instances.

## gwemu notes

Fork at `../gwemu`, firmware at `../game-and-watch-retro-go-sd`. Put the core in
`/cores/` of an SD image, with one ROM per image so that two presses of A start it.

- **Default mode:** use it to check that a build works. Its cycle counts follow host
  speed, so ignore them.
- **Instruction counts:** `-icount shift=0,sleep=off
  -global gnw-h7b0-soc.timing-mode=on`. Repeatable, and best for comparing versions.
  For Donkey Kong Land's first 300 frames it was within 7% of the device's APU cycles,
  but 24% low for the whole emulator.
- **Cycle model:** `x-modeled-timing=on` instead of `timing-mode=on`. Much slower,
  experimental and about 0.85 cycles per instruction, which is optimistic.
- In both timing modes the audio interrupt never arrives and the core hangs on its
  first frame. Remove `common_emu_sound_sync(false)` from the main loop in a
  throwaway copy only.
- Run headless with `-display none`, a `GNW_TIMELINE` file for input and `GNW_OUT`
  for screenshots.

The image and run scripts are in a temporary folder and may disappear:
`/private/tmp/claude-501/s/593009140281/scratchpad/run/` (`mkimg.py`, `drivew.py`).
