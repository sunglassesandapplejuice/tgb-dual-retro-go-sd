# APU accuracy: handoff

State on 2027-01-01. Next: catch-up APU emulation, then a growing subset of
SameSuite's APU tests. Branch `experiments`, here and in `external/tgbdual-go`.

Items marked *(by reading)* come from reading the code and have not been tested.

## Done so far

| Commit | What |
|---|---|
| `0190f3b` | SameSuite APU runner: `scripts/samesuite.py`, `tests/samesuite/expected.tsv` |
| `079656e` | Device APU profiler: `make APU_PROFILE=1`, `src/porting/apu_profile.cpp` |
| `93e6c68` (submodule) | APU write queue 256 -> 768; no write is lost when it fills |
| `048557f` | Submodule bump for the above |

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

`external/tgbdual-go/gb_core/tgbdual_apu.cpp` keeps two copies of the state:

- **`stat`**, seen by the CPU. Updated by `apu::write()`.
- **`stat_cpy`**, used for sound. `render()` runs once per frame and replays the
  write queue against it while producing 735 samples.

Known gaps:

1. `FF76`/`FF77` (PCM12/PCM34) always read 0 (`tgbdual_cpu.cpp:539`). Nearly every
   SameSuite APU test reads one of them.
2. NR52 reads gate channels 1 and 2 on `wav_vol`, and bits 4-6 read 0 instead of 1.
   Channel-on bits also depend on the current volume; hardware does not do that.
3. Length, envelope and sweep for `stat` advance only when the game writes an APU
   register, so NR52 is stale if a game just polls it.
4. Those clocks run from elapsed time, not from DIV. Writing DIV does not affect them.
5. Waveform positions exist only inside `render()`, so nothing can answer a PCM12 read.
6. `update()` has one `static counter` shared by the CPU-side and sound-side calls,
   which probably disturbs envelope and sweep timing *(by reading)*.
7. Duty/wave/LFSR positions are statics and are not in save states *(by reading)*.
8. Registers read back the raw written byte, without the unused-bit masks
   *(by reading)*.

## Recommended design

Add a CPU-visible channel model that is brought up to date **only when needed**:
before an APU write, an NR52/PCM12/PCM34 (or active wave RAM) read, a DIV write, a
speed switch, and a save state. Nothing runs per instruction.

Keep `render()` and its queue unchanged at first. Sound then stays identical, the
PCM baselines protect it, and each step can be judged by SameSuite alone. Moving
sound onto the new model is a separate, later decision with its own cost check.

Catch-up should jump, not loop: compute how many periods elapsed with a division
for pulse and wave. Between two APU events, the only things to step are frame
sequencer ticks (512 Hz) and the noise LFSR. Step the LFSR only when its output is
read, and cap or skip ahead for long gaps.

### Timing trap to settle first

The CPU runs whole instructions: memory is accessed first, then `total_clock` and
`div_clock` advance by the whole instruction. An APU access therefore sees the time
at the *start* of its instruction. Real accesses happen in a specific machine cycle,
e.g. start+8 clocks for `ldh a,[n]` and start+4 for `ld a,[hl]`. SameSuite resolves
differences that small.

`tgbdual_lcd.cpp:247` already works around this with a fixed +8. For the APU, prefer
an offset taken from the opcode, computed only on APU access.

In double speed, `total_clock` counts CPU clocks, so the APU sees half of them. The
frame sequencer ticks on the falling edge of DIV bit 4 (`div_clock` bit 12), or bit 5
(bit 13) in double speed.

## Steps

Commit each one separately, with `expected.tsv` updated. The expected gains are
predictions.

1. **NR52 reads.** Return real channel status (on/off by trigger, length, DAC and
   sweep overflow), with bits 4-6 set.
2. **DIV-driven frame sequencer with catch-up.** Length, envelope and sweep from
   `div_clock`; handle DIV writes and the double-speed bit. First targets need no
   PCM register: `div_write_trigger`, `div_write_trigger_10`,
   `channel_1_sweep_restart_2`.
3. **PCM12 for pulse channels: volume only, then duty phase.** Targets in order:
   `channel_2_volume`, `channel_*_volume_div`, `div_*_volume*`, `channel_1_sweep`,
   then `channel_{1,2}_duty`, `_align`, `_align_cpu`, `_delay`, `_duty_delay`.
4. **PCM34 for wave.** `channel_3_first_sample`, `_delay`, `_freq_change_delay`,
   `_restart_*`, `_shift_*`, `_wave_ram_*`.
5. **PCM34 for noise.** `channel_4_lfsr*` first, then `_delay`, `_align`,
   `_freq_change`, `_equivalent_frequencies`.
6. **Review.** Profile on the device, then decide whether sound should use the new
   model.

Leave for last, or skip: `*_nrx2_glitch`, `*_nrx2_speed_change`,
`*_freq_change_timing-cgbDE`, `channel_3_and_glitch`. They cover obscure behaviour.
Tests for other hardware revisions stay `skip`; we target CPU-CGB-E.

## SameSuite baseline

2 pass, 61 fail, 7 skipped; 1726 of 4616 result bytes correct. Use the byte count to
see progress before a test fully passes.

- `channel_3_stop_delay` is a weak pass: it expects only zeros, which is what the
  PCM34 stub returns. It may fail once PCM34 works; that is not a real regression.
- `channel_3_wave_ram_dac_on_rw` is the only meaningful pass.
- Near misses: `channel_3_restart_stop_delay` 7/8, `channel_3_wave_ram_locked_write`
  128/144, `channel_3_restart_during_delay` 26/32, `channel_{1,2}_align_cpu` 39/48.
  Many of those bytes may match only because the expected value is zero.

## Rules for each change

- No game-specific fixes; favour emulation accuracy.
- `make test` and `make test-samesuite` must both pass. Baselines cover state as well
  as PCM, so fixing NR52 or adding saved fields can change them. Find the first
  differing frame and explain it before running `regression.py run --update`.
- New saved fields need a save-state version bump; old states must still load. See
  the `version` handling in `gb::serialize()`.
- Baselines use no input. To check sound in later scenes, compare the PCM of the old
  and new builds with scripted button presses, as was done for the queue fix.
- Profile on the device after steps 2, 3 and 5.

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
