# Linux 7.2.4 for the Arduino Nano ESP32

Native dual-core Xtensa LX7 Linux for the **Arduino Nano ESP32 (ABX00083)**
with the **u-blox NORA-W106-10B** module. The board has 16 MiB of flash and
8 MiB of octal PSRAM. The kernel runs at 240 MHz and executes in place from
flash.

This fork builds on [Paulneja’s Linux-on-ESP32-S3](https://github.com/paulneja/Linux-on-esp32-S3).
The firmware settings, pin assignments, and flash layout target the Nano.

## Quick start

Download the factory image and SHA-256 checksums from the
[Nano 0.11.0-rc3 release](https://github.com/GlowingObsidian/Linux-on-esp32-S3/releases/tag/0.11.0-rc3).
The Nano QIO 120 factory image enables the ST7789 on SPI2. For an existing
installation with the matching external-DTB firmware and flash layout, use
the release’s paired kernel and DTB upgrade to preserve `/etc` and `/home`.
For earlier layouts, back up persistent state and use the factory image.

| Image | Hardware | Flash and PSRAM |
| --- | --- | --- |
| ESP32-S3 DIO 80 (previous release) | ESP32-S3 N16R8 with 16 MiB SPI NOR and 8 MiB octal PSRAM | 80 MHz DIO flash and 80 MHz octal PSRAM |
| Nano ESP32 QIO 120 ST7789 (0.11.0-rc3) | Arduino Nano ESP32 (ABX00083) | 120 MHz QIO flash and 120 MHz octal PSRAM, experimental |

The DIO image uses UART0 on GPIO43/44 and omits the Nano-specific RGB LED
and I²C pin assignments. Automatic NOR write support covers JEDEC
`c84018` and `ef4018`. Other chips fall back to read-only factory defaults.
ESP-IDF uses an 80 MHz DOUT ROM header for the QIO profile and selects
120 MHz QIO after ROM startup. The 120 MHz octal PSRAM timing is temperature
sensitive. [Espressif MSPI timing guide](https://docs.espressif.com/projects/esp-idf/en/v5.1/esp32s3/api-guides/flash_psram_config.html)

Use a clean install for the factory layout. Use matching artifacts from
the same build. To build the image locally, clone the source with Git and
use Docker.

```sh
git clone --branch arduino-nano-esp32-image https://github.com/GlowingObsidian/Linux-on-esp32-S3.git
cd Linux-on-esp32-S3
bash build/reproduce-macos.sh   # macOS
# bash build/reproduce.sh      # Linux
```

See the [build and flashing guide](build/README.md) and the
[ST7789 profile build](build/README.md#nano-st7789-with-spi2-dma).
A full-chip flash replaces persistent state. In ROM download mode, write
the RC3 factory image at flash offset `0x0`.

```sh
esptool --chip esp32s3 --port PORT write-flash \
  0x0 arduino-nano-esp32-qio-120mhz-factory.bin
```

Use UART0 on D0/D1 at **115200 8N1** for the
Linux console. The onboard USB port can enter ROM download mode and
becomes a USB host after Linux boots.

The writable-state image mounts `/etc` and `/home` automatically after
checking flash and cache coordination at boot. It falls back to read-only
factory defaults if those checks or the state mounts fail.

Log in as `root` with the factory password `arduino`. Run `wifi` to join a
network and `remote-login ssh` to enable SSH. The fresh image ships an empty
`/home/root`.

```sh
coremark          # two cores
coremark-single
iperf3 --version
fastfetch
```

## Board measurements

The ST7789 release candidate passed a cold boot and restart with the USB hub,
keyboard, mouse, and Wi-Fi active. It completed 200 full-screen redraws while
five 32 KiB writes to JFFS2 were verified. Display DMA reported zero errors
and zero fallbacks.

| Panel test, 240×240 RGB565 | 13.33 MHz release setting | 26.67 MHz experimental DTB |
| --- | --- | --- |
| Full-screen redraw | 9.8–9.9 FPS | 15.1–15.6 FPS |
| Redraw with concurrent flash writes | 6.9–7.0 FPS | 8.8–9.3 FPS |

The experimental DTB exceeds the panel’s published serial write timing.
Use it only with the RC3 kernel and matching external-DTB firmware. Panel
behavior can vary by module and wiring. In ROM download mode, write
`arduino-nano-st7789-26.67mhz-trial.dtb` at `0x9000`. To return to
13.33 MHz, write `board.dtb` from the paired RC3 upgrade at that offset.

### Earlier factory profiles

The QIO 120 MHz image completed a cold boot on the Arduino Nano ESP32.
The NOR guard enabled writes automatically, and both `/etc` and `/home`
mounted read-write. A software reboot reached the UART login prompt in
**about 5 seconds** from the ROM banner with Wi-Fi and SSH off and no USB
peripherals attached. This was one capture with roughly 1 s logging
resolution. Linux reached init in **1.18 s** in the cold-boot log, compared
with **1.38 s** in the earlier 80 MHz log. Write persistence and warm-load
stability still need testing. The generic DIO 80 MHz image still awaits a
hardware boot check.

Measured on the earlier 80 MHz Nano ESP32 image with Wi-Fi and SSH off
and no USB peripherals attached.

| Measurement | Result |
| --- | --- |
| Boot to UART login | About **5 s** from the ROM banner after a software reboot |
| RAM before CoreMark | **4,176 KiB available** of **7,772 KiB** |
| CoreMark, two cores | **990.28 iterations/s** |
| CoreMark, one core | **546.61 iterations/s** |

Both CoreMark runs passed CRC validation. Boot timing is a single UART
capture with about 1 s logging granularity. Measurements use the
board-tested writable-state profile.

## Porting progress

### System

| Feature | Status | Notes |
| --- | --- | --- |
| Linux boot and flash XIP | Working | Linux 7.2.4 on Xtensa NOMMU. |
| Dual-core SMP | Working | Cross-core atomics, CPU migration, and stress tests passed. |
| Forkbank | Working | Fork and exec, process isolation, and CPU placement tested. |
| Onboard flash storage | Working | Read-only cramfs and a board-tested writable JFFS2 profile. |
| Bash, BusyBox, and MicroPython | Working | Included in the factory userspace. |

### Networking

| Feature | Status | Notes |
| --- | --- | --- |
| Wi-Fi station | Working | Saved network autojoin and manual connection. |
| SSH | Working | Dropbear, enabled with `remote-login ssh`. |
| Wi-Fi throughput and long-run stability | In progress | Receive queue and transmit buffer work. |
| Bluetooth | Disabled | Omitted from the build. |

### Peripherals

| Feature | Status | Notes |
| --- | --- | --- |
| GPIO | Working | Nano pin names through `espctl gpio`. |
| UART0 | Working | Boot log and login console on D0/D1. |
| On-chip temperature sensor | Working | Reports ESP32-S3 die temperature through `hwmon` as `temp1_input` in millidegrees Celsius. |
| Onboard RGB LED | Working | Red, green, and blue channels under `/sys/class/leds/`. |
| USB host | Working | USB-C in Linux host mode. Keyboard and mouse tested through a hub with Wi-Fi and the TFT active. FAT storage was tested on the earlier profile. Provide VBUS power in host mode. |
| I²C | Available | `/dev/i2c-0`, A4 SDA and A5 SCL. The bus is registered on RC3. |
| SPI2 | Working | D13 SCK, D11 MOSI, D12 MISO and D10 CS. The ST7789 profile dedicates SPI2 to the panel. |
| ST7789 240×240 | Enabled in RC3 | 180° rotation, 40×21 console on `tty1`, 16-bit RGB565 framebuffer on `/dev/fb0`. |
| SPI2 GDMA | Working | PSRAM supplies every panel command and pixel. The two link descriptors occupy 32 bytes of internal SRAM. |
| ST7735R 128×160 | Tested on an earlier profile | Use the separate panel configuration for this module. |
| Hardware RSA | Working | Kernel Crypto API driver with 512-bit and 2048-bit boot self-tests. |

### Enabling SPI2 and the displays

The RC3 factory image includes the 240×240 ST7789 configuration. To build it
from a prepared kernel tree, use the `--st7789` build option.
[Build and test instructions](build/README.md#nano-st7789-with-spi2-dma)

| ST7789 signal | Arduino Nano ESP32 pin |
| --- | --- |
| SCK / SCL | D13 (GPIO48) |
| MOSI / SDA | D11 (GPIO38) |
| CS, if exposed | D10 (GPIO21) |
| D/C | D3 (GPIO6) |
| RESET | D4 (GPIO7) |
| Power and ground | 3V3 and GND |

The panel uses SPI mode 3. The tested driver only writes to the panel, so
leave SPI MISO (D12) open. Use `/sys/class/spi_master/spi0/dma_psram_status`
to check `strict=1`, successful transfers, and errors.

The optional [Wolfenstein 3D port](experiments/wolf3d/README.md) launches with
`./wolf3d`. F11 shows completed updates per second. F12 writes PNG screenshots
to `/tmp`. It requires compatible game data.

## Documentation

- [Arduino Nano ESP32 hardware manual](https://docs.arduino.cc/resources/datasheets/ABX00083-datasheet.pdf)
- [Build and flashing guide](build/README.md)
- [SMP and forkbank](docs/forkbank-smp.md)
- [Wi-Fi driver and board measurements](docs/wifi-smp-bringup.md)
- [Flash and filesystem layout](docs/flash-filesystem-memory.md)
- [Changelog](CHANGELOG.md) and [license](LICENSE)
