/* APU cost profiler for the device, built only with `make APU_PROFILE=1`.
 *
 * The linker redirects (--wrap, see Makefile) the calls that enter the APU to
 * the __wrap_* functions below, so the emulator sources carry no hooks and a
 * normal build is unaffected. Times come from the Cortex-M7 cycle counter.
 *
 * Every REPORT_FRAMES frames, a report is appended to LOG_PATH on the SD card
 * (and to the firmware log). Emulation is paused at a frame boundary while it is
 * written: audio is silenced, frame pacing restarts, and the first
 * SETTLE_FRAMES frames afterwards are not measured because the SD code leaves
 * the caches cold. One line per metric:
 *   emu     everything in gb::run(), including the APU
 *   apu     render + write + read
 *   render  sample synthesis, once per frame
 *   write   writes to FF10-FF3F, and their count
 *   read    reads from FF10-FF3F, and their count
 * avg/max are cycles per frame; percentages are of a 1/60 s frame. Interrupts
 * taken while measuring are included. "emu" also includes the profiler itself.
 */
extern "C" {
#include <stdio.h>
#include "common.h"
#include "gw_audio.h"
#include "rom_manager.h"
#include "gw_firmware_abi.h"
#include "gw_core_bridge.h"
}

#include "gb_core/gb.h"

extern "C" {
uint32_t get_SystemCoreClock(void);
bool __real_core_common_emu_frame_loop(void);
void __real__ZN2gb3runEv(gb *self);
byte __real__ZN3apu4readEt(apu *self, word adr);
void __real__ZN3apu5writeEthi(apu *self, word adr, byte dat, int clock);
}

namespace {

constexpr uint32_t REPORT_FRAMES = 300;
constexpr uint32_t SETTLE_FRAMES = 3;
constexpr char LOG_PATH[] = "/apuprof.txt";

char report_text[768];
size_t report_len;

template <typename... Args>
void append(const char *format, Args... args)
{
    const size_t room = sizeof(report_text) - report_len;
    const int n = snprintf(report_text + report_len, room, format, args...);
    if (n > 0)
        report_len += (size_t)n < room ? (size_t)n : room - 1;
}

struct metric {
    const char *name;
    uint32_t frame, max;
    uint64_t sum;

    void end_frame()
    {
        sum += frame;
        if (frame > max)
            max = frame;
        frame = 0;
    }

    void clear()
    {
        frame = max = 0;
        sum = 0;
    }

    void report(uint32_t budget)
    {
        const uint32_t avg = (uint32_t)(sum / REPORT_FRAMES);
        const uint32_t a = (uint32_t)(avg * 1000ull / budget);
        const uint32_t m = (uint32_t)(max * 1000ull / budget);
        append("apuprof %-6s avg %7lu (%lu.%lu%%) max %7lu (%lu.%lu%%)\n", name,
               (unsigned long)avg, (unsigned long)(a / 10), (unsigned long)(a % 10),
               (unsigned long)max, (unsigned long)(m / 10), (unsigned long)(m % 10));
    }
};

metric emu = {"emu"}, total = {"apu"}, rendering = {"render"};
metric writing = {"write"}, reading = {"read"};
metric writes = {"write#"}, reads = {"read#"};
metric *const timings[] = {&emu, &total, &rendering, &writing, &reading};
metric *const counts[] = {&writes, &reads};
uint32_t overhead; /* cycles measured around an empty region */
uint32_t frames;
uint32_t settling;
bool frame_done;
bool report_due;

inline uint32_t cycles()
{
    return *(volatile uint32_t *)0xE0001004u; /* DWT_CYCCNT */
}

inline uint32_t elapsed(uint32_t start)
{
    const uint32_t d = cycles() - start; /* safe across counter wrap */
    return d > overhead ? d - overhead : 0;
}

void start_counter()
{
    common_emu_enable_dwt_cycles();
    uint32_t best = UINT32_MAX;
    for (int i = 0; i < 16; i++) {
        const uint32_t start = cycles();
        const uint32_t d = cycles() - start;
        if (d < best)
            best = d;
    }
    overhead = best;
}

/* render() is a virtual call, which --wrap cannot redirect. */
struct timed_renderer : sound_renderer {
    sound_renderer *target;

    void render(short *buf, int samples) override
    {
        const uint32_t start = cycles();
        target->render(buf, samples);
        rendering.frame += elapsed(start);
        frame_done = true;
    }
};
timed_renderer renderer_proxy;

void clear_metrics()
{
    for (metric *m : timings)
        m->clear();
    for (metric *m : counts)
        m->clear();
}

void end_frame()
{
    if (report_due)
        return;
    if (settling) {
        settling--;
        clear_metrics();
        return;
    }
    total.frame = rendering.frame + writing.frame + reading.frame;
    for (metric *m : timings)
        m->end_frame();
    for (metric *m : counts)
        m->end_frame();
    if (++frames == REPORT_FRAMES)
        report_due = true;
}

void write_report()
{
    static bool titled;
    const uint32_t clock = get_SystemCoreClock();

    report_len = 0;
    if (!titled)
        append("\napuprof rom %s\n", ACTIVE_FILE->path);
    append("apuprof %lu frames at %lu MHz\n", (unsigned long)REPORT_FRAMES,
           (unsigned long)(clock / 1000000));
    for (metric *m : timings)
        m->report(clock / 60);
    for (metric *m : counts)
        append("apuprof %-6s avg %lu max %lu\n", m->name,
               (unsigned long)(m->sum / REPORT_FRAMES), (unsigned long)m->max);
    titled = true;

    audio_clear_buffers(); /* DMA keeps looping over them during the write */
    wdog_refresh();
    printf("%s", report_text);
    FILE *file = fopen(LOG_PATH, "a");
    bool ok = file != NULL;
    if (file) {
        ok = fwrite(report_text, 1, report_len, file) == report_len;
        ok = fclose(file) == 0 && ok;
    }
    if (!ok)
        printf("apuprof cannot write %s\n", LOG_PATH);
    wdog_refresh();

    clear_metrics();
    frames = 0;
    settling = SETTLE_FRAMES;
    report_due = false;
    common_emu_frame_loop_reset();
}

} // namespace

/* Called by the main loop between frames. */
extern "C" bool __wrap_core_common_emu_frame_loop(void)
{
    if (report_due)
        write_report();
    return __real_core_common_emu_frame_loop();
}

/* Called once per scanline by the main loop. */
extern "C" void __wrap__ZN2gb3runEv(gb *self)
{
    static bool started;
    if (!started) {
        started = true;
        start_counter();
    }
    renderer_proxy.target = self->get_apu()->get_renderer();
    self->get_renderer()->set_sound_renderer(&renderer_proxy);

    const uint32_t start = cycles();
    __real__ZN2gb3runEv(self);
    emu.frame += elapsed(start);

    if (frame_done) {
        frame_done = false;
        end_frame();
    }
}

extern "C" byte __wrap__ZN3apu4readEt(apu *self, word adr)
{
    const uint32_t start = cycles();
    const byte value = __real__ZN3apu4readEt(self, adr);
    reading.frame += elapsed(start);
    reads.frame++;
    return value;
}

extern "C" void __wrap__ZN3apu5writeEthi(apu *self, word adr, byte dat, int clock)
{
    const uint32_t start = cycles();
    __real__ZN3apu5writeEthi(self, adr, dat, clock);
    writing.frame += elapsed(start);
    writes.frame++;
}
