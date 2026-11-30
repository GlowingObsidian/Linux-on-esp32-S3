// SPDX-License-Identifier: GPL-2.0-only
#include "capture.h"

#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <unistd.h>

enum { WIDTH = WOLF_CAPTURE_WIDTH, HEIGHT = WOLF_CAPTURE_HEIGHT, PALETTE_LIMIT = 256, PALETTE_SLOTS = 512 };

static int write_u32(FILE *out, uint32_t value)
{
    uint8_t bytes[] = { value >> 24, value >> 16, value >> 8, value };
    return fwrite(bytes, 1, sizeof(bytes), out) == sizeof(bytes);
}

static int png_part(FILE *out, uint32_t *crc, const void *data, unsigned length)
{
    const uint8_t *bytes = data;

    if (length && fwrite(bytes, 1, length, out) != length)
        return 0;
    for (unsigned i = 0; i < length; ++i) {
        *crc ^= bytes[i];
        for (unsigned bit = 0; bit < 8; ++bit)
            *crc = (*crc >> 1) ^ (0xedb88320U & (0U - (*crc & 1U)));
    }
    return 1;
}

static int png_chunk(FILE *out, const char type[4], const void *data, unsigned length)
{
    uint32_t crc = ~0U;
    return write_u32(out, length) && png_part(out, &crc, type, 4)
        && png_part(out, &crc, data, length) && write_u32(out, ~crc);
}

struct png_palette {
    uint16_t lookup[PALETTE_SLOTS];
    uint8_t rgb[PALETTE_LIMIT][3];
    uint8_t index[PALETTE_SLOTS];
    uint8_t used[PALETTE_SLOTS];
    unsigned count;
};

static void rgb565(uint16_t pixel, uint8_t rgb[3])
{
    unsigned red = pixel >> 11;
    unsigned green = (pixel >> 5) & 63U;
    unsigned blue = pixel & 31U;
    rgb[0] = (red << 3) | (red >> 2);
    rgb[1] = (green << 2) | (green >> 4);
    rgb[2] = (blue << 3) | (blue >> 2);
}

static unsigned palette_slot(const struct png_palette *palette, uint16_t color)
{
    unsigned slot = ((color * 40503U) >> 7) & (PALETTE_SLOTS - 1U);
    while (palette->used[slot] && palette->lookup[slot] != color)
        slot = (slot + 1U) & (PALETTE_SLOTS - 1U);
    return slot;
}

static int make_palette(struct png_palette *palette, const uint16_t (*pixels)[WIDTH])
{
    for (unsigned y = 0; y < HEIGHT; ++y) {
        for (unsigned x = 0; x < WIDTH; ++x) {
            uint16_t color = pixels[y][x];
            unsigned slot = palette_slot(palette, color);
            if (palette->used[slot])
                continue;
            if (palette->count == PALETTE_LIMIT)
                return 0;
            palette->used[slot] = 1;
            palette->lookup[slot] = color;
            palette->index[slot] = palette->count;
            rgb565(color, palette->rgb[palette->count++]);
        }
    }
    return 1;
}

static int png_image(FILE *out, const uint16_t (*pixels)[WIDTH])
{
    static const uint8_t signature[] = { 137, 80, 78, 71, 13, 10, 26, 10 };
    static const uint8_t zlib_header[] = { 0x78, 0x01 };
    struct png_palette palette = {0};
    int indexed = make_palette(&palette, pixels);
    uint8_t info[] = {
        0, 0, WIDTH >> 8, WIDTH & 255,
        0, 0, HEIGHT >> 8, HEIGHT & 255,
        8, indexed ? 3 : 2, 0, 0, 0
    };
    unsigned row_size = 1U + WIDTH * (indexed ? 1U : 3U);
    unsigned inverse = 0xffffU - row_size;
    uint8_t block[5 + 1 + WIDTH * 3] = {
        0, row_size & 255, row_size >> 8, inverse & 255, inverse >> 8, 0
    };
    unsigned block_size = row_size + 5U;
    uint32_t crc = ~0U, adler_a = 1U, adler_b = 0U;

    if (fwrite(signature, 1, sizeof(signature), out) != sizeof(signature)
        || !png_chunk(out, "IHDR", info, sizeof(info))
        || (indexed && !png_chunk(out, "PLTE", palette.rgb, palette.count * 3U))
        || !write_u32(out, 2 + HEIGHT * block_size + 4)
        || !png_part(out, &crc, "IDAT", 4)
        || !png_part(out, &crc, zlib_header, sizeof(zlib_header)))
        return 0;

    for (unsigned y = 0; y < HEIGHT; ++y) {
        /* Each PNG scanline is one uncompressed DEFLATE block. */
        block[0] = y + 1 == HEIGHT;
        if (indexed) {
            for (unsigned x = 0; x < WIDTH; ++x)
                block[6 + x] = palette.index[palette_slot(&palette, pixels[y][x])];
        } else {
            for (unsigned x = 0; x < WIDTH; ++x)
                rgb565(pixels[y][x], &block[6 + 3 * x]);
        }
        for (unsigned i = 5; i < block_size; ++i) {
            adler_a += block[i];
            adler_b += adler_a;
        }
        adler_a %= 65521U;
        adler_b %= 65521U;
        if (!png_part(out, &crc, block, block_size))
            return 0;
    }
    const uint8_t adler[] = { adler_b >> 8, adler_b, adler_a >> 8, adler_a };
    return png_part(out, &crc, adler, sizeof(adler)) && write_u32(out, ~crc)
        && png_chunk(out, "IEND", NULL, 0);
}

int wolf_capture_png(const uint16_t (*pixels)[WIDTH], const char *path)
{
    int fd, error = 0;
    FILE *out;

    fd = open(path, O_WRONLY | O_CREAT | O_EXCL, 0644);
    if (fd < 0)
        return -1;
    out = fdopen(fd, "wb");
    if (!out) {
        error = errno;
        close(fd);
    } else {
        if (!png_image(out, pixels))
            error = errno ? errno : EIO;
        if (fclose(out) != 0 && !error)
            error = errno;
    }
    if (error) {
        unlink(path);
        errno = error;
        return -1;
    }
    return 0;
}
