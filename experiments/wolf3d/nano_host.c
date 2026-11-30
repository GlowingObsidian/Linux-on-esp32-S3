// SPDX-License-Identifier: GPL-2.0-only
#include "WOLF3D.h"
#include "capture.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/fb.h>
#include <linux/input.h>
#include <linux/kd.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

enum { WIDTH = WOLF_CAPTURE_WIDTH, HEIGHT = WOLF_CAPTURE_HEIGHT, VIEW_HEIGHT = 180, TOP = 30, INPUT_COUNT = 16 };
#define BITS_PER_WORD (sizeof(unsigned long) * CHAR_BIT)

static int framebuffer = -1, terminal = -1, terminal_mode = KD_TEXT;
static int inputs[INPUT_COUNT], mouse_present;
static unsigned input_count;
static volatile sig_atomic_t interrupted;
static int failed, frame_valid;
static uint16_t output[HEIGHT][WIDTH];
static uint16_t columns[WIDTH];
static uint8_t previous[VIEW_HEIGHT][WOLF3D_SCREEN_WIDTH];
static uint8_t last_palette[WOLF3D_PALETTE_COLORS * 3];
static uint16_t colors[WOLF3D_PALETTE_COLORS];
static unsigned frames;
static uint32_t started;
static volatile sig_atomic_t capture_requested, fps_toggle_requested;
static unsigned capture_number = 1;
static unsigned fps_mark_frames, fps_value;
static uint32_t fps_mark_ms;
static int fps_visible;

static uint32_t ticks_ms(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0)
        return 0;
    return (uint32_t)now.tv_sec * 1000U + (uint32_t)now.tv_nsec / 1000000U;
}

static void sleep_ms(uint32_t ms)
{
    usleep(ms * 1000U);
}

static void request_quit(int signal_number)
{
    (void)signal_number;
    interrupted = 1;
}

static int send_rows(unsigned first, unsigned end)
{
    size_t count = (end - first) * sizeof(output[0]);
    return lseek(framebuffer, first * sizeof(output[0]), SEEK_SET) >= 0
        && write(framebuffer, output[first], count) == (ssize_t)count
        && fsync(framebuffer) == 0;
}

static void request_capture(int signal_number)
{
    (void)signal_number;
    capture_requested = 1;
}

static void request_fps_toggle(int signal_number)
{
    (void)signal_number;
    fps_toggle_requested = 1;
}

static void capture_frame(void)
{
    char name[40];
    uint32_t start = ticks_ms();

    for (; capture_number <= 9999; ++capture_number) {
        snprintf(name, sizeof(name), "/tmp/wolf3d-shot-%04u.png", capture_number);
        if (wolf_capture_png(output, name) == 0) {
            fprintf(stderr, "wolf3d: saved %s in %u ms\n", name, ticks_ms() - start);
            ++capture_number;
            return;
        }
        if (errno != EEXIST) {
            perror("wolf3d: screenshot");
            return;
        }
    }
    fputs("wolf3d: screenshot numbers exhausted\n", stderr);
}

static void draw_fps(void)
{
    enum { TOP_LINE = 4, SCALE = 2, GLYPH_HEIGHT = 5 };
    static const uint8_t glyphs[][GLYPH_HEIGHT] = {
        {7, 5, 5, 5, 7}, {2, 6, 2, 2, 7}, {7, 1, 7, 4, 7},
        {7, 1, 7, 1, 7}, {5, 5, 7, 1, 1}, {7, 4, 7, 1, 7},
        {7, 4, 7, 5, 7}, {7, 1, 1, 1, 1}, {7, 5, 7, 5, 7},
        {7, 5, 7, 1, 7}, {7, 4, 6, 4, 4}, {6, 5, 6, 4, 4},
        {7, 4, 7, 1, 7}, {0, 0, 0, 0, 0},
    };
    unsigned text[] = {10, 11, 12, 13, fps_value / 10, fps_value % 10};

    memset(output[TOP_LINE], 0, GLYPH_HEIGHT * SCALE * sizeof(output[0]));
    if (fps_visible) {
        for (unsigned ch = 0; ch < sizeof(text) / sizeof(text[0]); ++ch)
            for (unsigned y = 0; y < GLYPH_HEIGHT * SCALE; ++y)
                for (unsigned x = 0; x < 3 * SCALE; ++x)
                    if (glyphs[text[ch]][y / SCALE] & (4U >> (x / SCALE)))
                        output[TOP_LINE + y][4 + ch * 4 * SCALE + x] = 0xffffU;
    }
    if (!send_rows(TOP_LINE, TOP_LINE + GLYPH_HEIGHT * SCALE))
        perror("wolf3d: FPS overlay");
}

static void service_capture_controls(void)
{
    if (fps_toggle_requested) {
        fps_toggle_requested = 0;
        fps_visible = !fps_visible;
        fps_mark_ms = ticks_ms();
        fps_mark_frames = frames;
        fps_value = 0;
        draw_fps();
    }
    if (fps_visible) {
        uint32_t now = ticks_ms(), elapsed = now - fps_mark_ms;
        if (elapsed >= 1000U) {
            unsigned value = (1000U * (frames - fps_mark_frames) + elapsed / 2U) / elapsed;
            fps_mark_ms = now;
            fps_mark_frames = frames;
            if (value > 99U)
                value = 99U;
            if (value != fps_value) {
                fps_value = value;
                draw_fps();
            }
        }
    }
    if (capture_requested) {
        capture_requested = 0;
        capture_frame();
    }
}

static void report(const char *message)
{
    fprintf(stderr, "wolf3d: %s\n", message);
}

static int has_bit(const unsigned long *bits, unsigned bit)
{
    return (bits[bit / BITS_PER_WORD] >> (bit % BITS_PER_WORD)) & 1U;
}

static void open_input(void)
{
    for (unsigned i = 0; i < INPUT_COUNT; ++i) {
        char path[32];
        unsigned long keys[KEY_MAX / BITS_PER_WORD + 1] = {0};
        unsigned long rel[REL_MAX / BITS_PER_WORD + 1] = {0};

        snprintf(path, sizeof(path), "/dev/input/event%u", i);
        int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0)
            continue;
        (void)ioctl(fd, EVIOCGBIT(EV_KEY, sizeof(keys)), keys);
        (void)ioctl(fd, EVIOCGBIT(EV_REL, sizeof(rel)), rel);
        int mouse = has_bit(rel, REL_X) && has_bit(rel, REL_Y);
        if (mouse || has_bit(keys, KEY_ENTER)) {
            (void)ioctl(fd, EVIOCGRAB, 1);
            inputs[input_count++] = fd;
            mouse_present |= mouse;
        } else {
            close(fd);
        }
    }
    fprintf(stderr, "wolf3d: %u input devices, mouse %s\n",
            input_count, mouse_present ? "detected" : "absent");
}

static void shutdown_host(void)
{
    while (input_count)
        close(inputs[--input_count]);
    if (terminal >= 0) {
        (void)ioctl(terminal, KDSETMODE, terminal_mode);
        close(terminal);
        terminal = -1;
    }
    if (framebuffer >= 0) {
        close(framebuffer);
        framebuffer = -1;
    }
    if (frames)
        fprintf(stderr, "wolf3d: presented %u updates in %u ms\n", frames,
                ticks_ms() - started);
}

static int init_host(void)
{
    struct fb_fix_screeninfo fixed;
    struct fb_var_screeninfo mode;

    framebuffer = open("/dev/fb0", O_RDWR | O_CLOEXEC);
    if (framebuffer < 0 || ioctl(framebuffer, FBIOGET_FSCREENINFO, &fixed) < 0
        || ioctl(framebuffer, FBIOGET_VSCREENINFO, &mode) < 0
        || mode.xres != WIDTH || mode.yres != HEIGHT || mode.xoffset || mode.yoffset
        || mode.bits_per_pixel != 16 || fixed.line_length != sizeof(output[0])
        || mode.red.offset != 11 || mode.red.length != 5 || mode.green.offset != 5
        || mode.green.length != 6 || mode.blue.offset || mode.blue.length != 5) {
        report("expected a 240x240 RGB565 framebuffer");
        shutdown_host();
        return 0;
    }

    terminal = open("/dev/tty0", O_RDWR | O_CLOEXEC);
    if (terminal < 0 || ioctl(terminal, KDGETMODE, &terminal_mode) < 0
        || ioctl(terminal, KDSETMODE, KD_GRAPHICS) < 0 || !send_rows(0, HEIGHT)) {
        report("could not initialize the framebuffer console");
        shutdown_host();
        return 0;
    }

    for (unsigned x = 0; x < WIDTH; ++x)
        columns[x] = x * WOLF3D_SCREEN_WIDTH / WIDTH;
    open_input();
    started = ticks_ms();
    return 1;
}

static void present(const uint8_t *pixels, const uint8_t *palette)
{
    unsigned first = VIEW_HEIGHT, end = 0;
    int palette_changed = !frame_valid || memcmp(last_palette, palette, sizeof(last_palette));
    if (interrupted)
        return;
    if (palette_changed) {
        memcpy(last_palette, palette, sizeof(last_palette));
        for (unsigned i = 0; i < WOLF3D_PALETTE_COLORS; ++i) {
            const uint8_t *rgb = palette + i * 3;
            colors[i] = ((uint16_t)(rgb[0] & 0xf8) << 8)
                      | ((uint16_t)(rgb[1] & 0xfc) << 3) | (rgb[2] >> 3);
        }
    }

    for (unsigned y = 0; y < VIEW_HEIGHT; ++y) {
        const uint8_t *row = pixels + (y * WOLF3D_SCREEN_HEIGHT / VIEW_HEIGHT)
                                   * WOLF3D_SCREEN_WIDTH;
        if (!palette_changed && !memcmp(previous[y], row, sizeof(previous[y])))
            continue;
        memcpy(previous[y], row, sizeof(previous[y]));
        for (unsigned x = 0; x < WIDTH; ++x)
            output[TOP + y][x] = colors[row[columns[x]]];
        if (first == VIEW_HEIGHT)
            first = y;
        end = y + 1;
    }
    if (end && !send_rows(TOP + first, TOP + end)) {
        perror("wolf3d: framebuffer update");
        failed = 1;
        interrupted = 1;
        return;
    }
    frame_valid = 1;
    frames += end != 0;
}

static uint16_t scan_code(unsigned code)
{
    switch (code) {
    case KEY_UP: return WOLF3D_KEY_UP;
    case KEY_DOWN: return WOLF3D_KEY_DOWN;
    case KEY_LEFT: return WOLF3D_KEY_LEFT;
    case KEY_RIGHT: return WOLF3D_KEY_RIGHT;
    case KEY_HOME: return WOLF3D_KEY_HOME;
    case KEY_END: return WOLF3D_KEY_END;
    case KEY_DELETE: return WOLF3D_KEY_DELETE;
    case KEY_RIGHTCTRL: return WOLF3D_KEY_CONTROL;
    case KEY_RIGHTALT: return WOLF3D_KEY_ALT;
    case KEY_KPENTER: return WOLF3D_KEY_ENTER;
    case KEY_PAUSE: return WOLF3D_KEY_PAUSE;
    default: return code >= KEY_ESC && code <= KEY_KPDOT ? code : 0;
    }
}

static int poll_event(wolf3d_event_t *event)
{
    *event = (wolf3d_event_t){0};
    if (interrupted) {
        event->type = WOLF3D_EVENT_QUIT;
        return 1;
    }
    service_capture_controls();
    for (unsigned i = 0; i < input_count; ++i) {
        struct input_event input;
        while (read(inputs[i], &input, sizeof(input)) == sizeof(input)) {
            if (input.type == EV_REL && (input.code == REL_X || input.code == REL_Y)) {
                event->type = WOLF3D_EVENT_MOUSE_MOTION;
                event->x = input.code == REL_X ? input.value : 0;
                event->y = input.code == REL_Y ? input.value : 0;
                return 1;
            }
            if (input.type == EV_KEY && (input.code == KEY_F11 || input.code == KEY_F12)) {
                if (input.value == 1) {
                    if (input.code == KEY_F11)
                        fps_toggle_requested = 1;
                    else
                        capture_requested = 1;
                    service_capture_controls();
                }
                continue;
            }
            if (input.type == EV_KEY && input.value != 2) {
                event->pressed = input.value != 0;
                if (input.code >= BTN_LEFT && input.code <= BTN_MIDDLE) {
                    event->type = WOLF3D_EVENT_MOUSE_BUTTON;
                    event->button = input.code - BTN_LEFT + 1;
                    return 1;
                }
                event->key = scan_code(input.code);
                if (event->key) {
                    event->type = WOLF3D_EVENT_KEY;
                    return 1;
                }
            }
        }
    }
    return 0;
}

static int interactive(void) { return 1; }
static uint32_t input_devices(void) { return mouse_present ? WOLF3D_INPUT_DEVICE_MOUSE : 0; }
static void title(const char *name) { (void)name; }
static void text_mode(const uint8_t *cells, uint16_t width, uint16_t height)
{
    (void)cells;
    (void)width;
    (void)height;
}
static int pcm_init(uint32_t rate, uint16_t channels) { return rate != 0 && channels != 0; }
static void pcm_shutdown(void) {}
static size_t pcm_writable(void) { return 0; }
static int pcm_submit(const int16_t *samples, size_t count) { (void)samples; (void)count; return 0; }

int main(int argc, char **argv)
{
    static const wolf3d_platform_api_t host = {
        .api_version = WOLF3D_PLATFORM_API_VERSION,
        .struct_size = sizeof(host),
        .init = init_host,
        .shutdown = shutdown_host,
        .present = present,
        .get_ticks_ms = ticks_ms,
        .sleep_ms = sleep_ms,
        .poll_event = poll_event,
        .is_interactive = interactive,
        .set_window_title = title,
        .print_message = report,
        .report_error = report,
        .present_text = text_mode,
        .pcm_init = pcm_init,
        .pcm_shutdown = pcm_shutdown,
        .pcm_writable_frames = pcm_writable,
        .pcm_submit = pcm_submit,
        .input_devices = input_devices,
    };

    if (argc == 2 && !strcmp(argv[1], "--help")) {
        fputs(wolf3d_GetCommandLineHelp(), stdout);
        fputs("  F11 toggle FPS; F12 save PNG in /tmp\n", stdout);
        return 0;
    }
    signal(SIGINT, request_quit);
    signal(SIGTERM, request_quit);
    signal(SIGUSR1, request_capture);
    signal(SIGUSR2, request_fps_toggle);
    wolf3d_result_t result = wolf3d_SetPlatform(&host);
    if (result == WOLF3D_RESULT_OK)
        result = wolf3d_Create(argc, argv);
    if (result == WOLF3D_RESULT_OK)
        result = wolf3d_Run();
    wolf3d_Shutdown();
    return failed || (result != WOLF3D_RESULT_OK && result != WOLF3D_RESULT_QUIT);
}
