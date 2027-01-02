# Design: sound from the new APU model

Written 2027-01-02. Status: proposal, nothing implemented. Background and commands are
in [apu-handoff.md](apu-handoff.md).

## Summary

Generate the sound inside `apu_model`, as each channel catches up, and delete the old
`render()`, its write queue and its copy of the channel state.

- **More accurate:** sound gets the same envelopes, sweep, lengths and triggers that
  pass SameSuite, with every write at its exact cycle.
- **Cleaner:** about 30 dB less aliasing on test tones.
- **Cheaper:** in a prototype on the Mac, 2.6 µs per frame against 18.4 µs, and faster
  in all 76 games. Not measured on the device.

## Problems with today's sound

`render()` runs once per frame and replays queued writes against its own channel state.
All of these were found by reading the code, except aliasing, which was measured.

| Problem | Effect |
|---|---|
| Envelope, sweep and length have their own simplified logic and a counter shared with the CPU side | Wrong volume and pitch timing |
| At most one write is applied per output sample | Bursts of writes are smeared |
| Each channel is sampled at a point in time | High notes alias: false tones |
| `NR50` volume 0 is silent; hardware volume is 1 to 8 | Missing quiet sound |
| DACs are not emulated | Missing clicks and level shifts, which some games use to play samples |
| Waveform positions are statics, not saved | Small differences after loading a state |
| Several divisions per channel per sample | About 270k cycles per frame on the device |

## How it works

A channel's output only changes now and then: about 100 times per
frame in the median recorded game, 2048 at most. So instead of computing 735 samples per
channel, we record each change and sum them once.

1. `catch_up(ch)` already advances a channel over a span in which its registers are
   constant. Before that, it now walks the same span and reports each change of level.
2. Each change is added to a mix buffer at its exact position, as a short smoothed step
   (band-limited synthesis, as in "blip buffer" libraries).
3. At the end of the frame, a running sum turns the buffer into samples, followed by a
   high-pass filter.

```cpp
void emit(int ch, uint32_t tick, int level)   /* in catch_up(), at each change */
{
    if (level == cur[ch]) return;
    int d = (level - cur[ch]) * gain[ch];
    cur[ch] = level;
    uint32_t pos = frac + (tick - frame_start) * RATE;  /* RATE = 735 * 2^20 / 35112 */
    const int16_t *k = kernel[(pos >> 15) & 31];        /* 32 sub-sample positions */
    for (int i = 0; i < 8; i++) mix[(pos >> 20) + i] += d * k[i];
}
```

**Levels.** A DAC that is on maps digital 0..15 to a signed level; one that is off gives
0. So a silent channel whose DAC is on still has a level, as on hardware.

**Mixing.** `gain[ch]` combines NR50 and NR51, left plus right, since the device plays
mono. Keep the sum of four full-scale channels below 2^31.

**High-pass filter.** It removes the constant level left by the DACs. Use a cutoff near
28 Hz. The value usually quoted for the Game Boy Color is much higher and would thin out
the bass; *from memory, check Pan Docs before choosing.*

### What must catch up that does not today

The sound needs each change of level at the right time, so these get stricter:

- `NR32`: sync, then catch up channel 3.
- `NR50`, `NR51`: sync, catch up all channels, then apply the new gains.
- Envelope steps: catch up the noise channel too, not only the pulses.

This undoes `write_needs_sync()`. Pokémon Yellow's speech is those `NR32` writes, so its
write cost goes back up, perhaps to the 288k cycles of the first version. `render()`
becoming cheaper should more than pay for it. **This is the main thing to check on the
device.**

### Keeping the worst case bounded

| Case | Rule |
|---|---|
| Pulse above about 20 kHz (period value 6 or less) | Output its average level |
| Wave above about 20 kHz (3 or less) | Output its average level |
| Wave steps shorter than half a sample (below 24) | 2-sample step instead of 8 |
| Noise | 2-sample step; at 4 or more steps per sample, average 8 LFSR steps at a time |
| Noise at volume 0 | Skip ahead with `step_lfsr()`; without this, 5 games were slower than today |

"Period value" is 2048 minus the 11-bit frequency register.

## Frame timing

`render()` is called when LY returns to 0, and squeezes whatever time has passed into 735
samples. When a game turns the LCD off and on, that interval can reach two frames: 0.3%
of recorded frames, in 71 of 76 games. The pitch jumps for that frame.

Move the audio out of `gw_renderer::refresh()` into the main loop, after its 154 calls to
`g_gb->run()`. Every call takes 456 clocks, whatever the LCD does, so each loop produces
one frame of sound for one DMA half. Instructions that overrun the frame shift this by
under a sample; the remainder stays in the mix buffer. Keep a few samples in reserve, and
reset the reserve if it drifts by more than 8.

Pitch stays 0.5% high, as today: 59.73 Hz frames are played at 60 Hz.

## Memory

| | Bytes |
|---|---|
| Removed: echo filter buffer (echo is never turned on) | 35,280 |
| Removed: write queue, three copies of the old state | about 7,000 |
| Halved: output buffer, now mono | 1,470 |
| Added: mix buffer, 32-bit | about 3,200 |
| Added: step table, 32 x 8 | 512 |

The new code goes in `tgbdual_apu_model.cpp`, already in ITCM (43.9 KB of 64 used).

## Save states

`apu_model_state` does not change. Nothing of the mix buffer is saved: on load, clear it
and set `cur[ch]` to the loaded level without emitting a step, so loading does not click.

Once the old state is gone, version 3 drops it (`stat`, `stat_cpy`, `bef_clock`, echo and
low-pass flags) and keeps the raw register bytes. Versions 0 to 2 must still load: read
the old block, use it for `import_regs()` in versions 0 and 1, and ignore it in version 2.

## Prototype results

Throwaway code on the Mac. It replayed the APU activity of the 76 test games (1,800
frames each, no input). Its channel state matched today's model in every frame.

| Time per frame | Today | New |
|---|---|---|
| Average | 18.4 µs | 2.6 µs |
| Slowest game frame | 137 µs | 17 µs |
| Smallest gain in any game | | 1.5x |
| Synthetic worst case, all channels near their fastest | not measured | 37 µs |

The new column includes catching up (0.2 µs); neither includes `access_clock()`. If the
device scaled like the Mac, 2.6 µs would be about 40k cycles against 270k today. Treat
that as a hope: the last estimate made this way was three times too low.

Unwanted energy below 16 kHz relative to the tone, for a 50% pulse (lower is better):

| Tone | Today | 2 samples | **8 samples** | 16 samples |
|---|---|---|---|---|
| 262 Hz | -25 dB | -39 dB | **-54 dB** | -55 dB |
| 1049 Hz | -19 dB | -32 dB | **-48 dB** | -49 dB |
| 3449 Hz | -13 dB | -27 dB | **-43 dB** | -43 dB |

Hence 8 samples: 16 costs more for no real gain.

## Alternatives not chosen

- **Ask the model for its output at each sample.** Simplest, but 735 catch-ups of four
  channels per frame, and it still aliases.
- **Keep `render()` and fix its bugs.** Leaves two models to keep in step.

## Steps

One commit each, with `make test` and `make test-samesuite` passing.

1. **Audio in the main loop**, still with the old `render()`. Only `pcm` and the old sound
   state may change in the game baselines.
2. **New sound behind a build option** (`APU_SOUND=new`), old one still the default. Add a
   host command that writes a WAV from either, and a fuzz test that catching up in one
   jump or in many gives the same samples.
3. **Your decision.** Listen to both on the same scenes, and profile the new build on the
   device. Suggested games: Pokémon Yellow (speech), Donkey Kong Land, Wario Land II, and
   one with fast noise, such as Mega Man 2.
4. **Make it the default**, delete the old sound code, add save-state version 3, and
   update the baselines.

Go ahead at step 3 if:

- APU time, typical and worst, is not above today's in the three profiled games
  (average 250-280k cycles; worst 514k in Yellow, 517k in Wario Land II, 665k in Donkey
  Kong Land).
- Nothing sounds worse without an explanation in terms of hardware behaviour.

## Risks

- **Every `pcm` baseline changes at step 4**, so the baselines cannot show that the sound
  is right. That rests on the model tests, the fuzz test and listening.
- **It will sound different.** Accurate clicks and softer highs may read as regressions.
- **Loudness.** Match the overall level to today's before comparing by ear.
- **Accuracy beyond the digital output is untested.** SameSuite covers PCM12 and PCM34,
  not the DACs, mixing or filter.

## Not included

Register read-back masks, clearing registers on power off, wave RAM corruption on DMG
retrigger, and stereo output.
