// SPDX-License-Identifier: GPL-2.0-only
#ifndef NANO_WOLF_CAPTURE_H
#define NANO_WOLF_CAPTURE_H

#include <stdint.h>

enum { WOLF_CAPTURE_WIDTH = 240, WOLF_CAPTURE_HEIGHT = 240 };

int wolf_capture_png(const uint16_t (*pixels)[WOLF_CAPTURE_WIDTH], const char *path);

#endif
