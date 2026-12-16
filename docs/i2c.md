# I2C bus on a router

Most routers have no I2C bus, but two free GPIO pins are enough to make one, for
example for a temperature sensor or a real-time clock.

OpenWrt needs the bus described in the device tree, which normally means compiling
the firmware. These scripts add it to the official kernel instead. The code of the
kernel stays the same, so official kernel modules still work.

> **Tested on:** GL.iNet GL-AR150 and 8devices Lima (both ath79), the latter with
> `I2C_JTAG_DISABLE`. Other targets were tested only with simulated images, so
> flash the first image on a router that you know how to recover.

## Quick start

1. Find two free GPIOs, see [Choosing the pins](#choosing-the-pins).

2. Add to `routers/<router>/config`:

   ```sh
   I2C_GPIO="1,17"                  # SDA, SCL
   PACKAGES="$PACKAGES i2c-tools"   # for testing
   ```

   These pins are for the GL.iNet GL-AR150, other routers have different ones. The
   driver (`kmod-i2c-gpio`) is added automatically.

3. Build and flash the image as usual.

4. Check it on the router:

   ```sh
   ls /dev/i2c-*
   i2cdetect -y 0           # 0 is the number from /dev/i2c-0
   ```

Both lines need pull-up resistors to 3.3 V, typically 4.7 kΩ. Many sensor modules
already have them.

## Settings

Settings in `routers/<router>/config`. Set either `I2C_GPIO` or `I2C_ENABLE`.

| Setting | Meaning |
|---|---|
| `I2C_GPIO="SDA,SCL"` | make a bus on these GPIOs |
| `I2C_ENABLE="i2c@b00"` | or turn on an I2C controller that the device already has, but disabled |
| `I2C_DELAY=5` | half of the clock period in µs, only for `I2C_GPIO`; 5 is about 100 kHz, more is slower |
| `I2C_GPIO_CONTROLLER=...` | GPIO controller to use, only for `I2C_GPIO` on devices with several |
| `I2C_JTAG_DISABLE=1` | ath79: turn JTAG off, see [JTAG pins](#jtag-pins) |

With `I2C_ENABLE`, add the driver of the controller to `PACKAGES` yourself. The
controller may also need pin settings, which are not added.

## Choosing the pins

See which GPIOs the device already uses, in an image built without I2C:

```sh
python3 tools/dtb_i2c.py list image/home.livingroom-25.12.6.bin
```

A GPIO that is not listed is not used by OpenWrt, but this does not mean that it is
available on the board. Check the page of the device on openwrt.org.

- **GPIO numbers** are counted from 0 on their controller. Numbers in
  `/sys/class/gpio` can be shifted, e.g. 514 is GPIO2 if the numbering starts
  at 512.
- **Used GPIOs are refused**, e.g. of LEDs or buttons, even disabled ones.

### JTAG pins

On ath79, some GPIOs work as JTAG until it is turned off:

| SoC | JTAG pins |
|---|---|
| AR724x, AR933x | GPIO6 to GPIO8 |
| AR934x | GPIO0 to GPIO3 |
| QCA953x, QCA4531 | GPIO1 and GPIO2 confirmed (8devices Lima) |

More in the [OpenWrt documentation](https://openwrt.org/docs/guide-user/hardware/turnoff.jtag.to.gpio).

If the bus uses one of them, add `I2C_JTAG_DISABLE=1`. There is no warning if you
forget: the image is built, but the bus does not work. The setting is safe to use
if the device turns JTAG off anyway, it changes nothing then.

### Other shared pins

Pins can have other functions too, such as a serial port. Only JTAG on ath79 is
handled. On **ramips** (e.g. mt7620, mt76x8) the pins have to be already set as
GPIO in the device tree, otherwise the image is built but the bus may not work.

## Supported devices

| Target | Kernel types |
|---|---|
| ath79 | uImage, TP-Link v1 header, OKLI, lzma-loader, ELF loader (MikroTik); NOR and NAND |
| ramips (mt7620, mt76x8) | uImage, OKLI, lzma-loader, TP-Link v2, SEAMA |
| mediatek/filogic | FIT image, `sysupgrade.itb` |

Other targets may work if they use the same kernel types. If something is not
supported, no image is created:

- an unknown kernel type or checksum is refused,
- the finished image is checked for the I2C bus, on the pins from `I2C_GPIO`.

The check finds out only if the bus is in the image, not if it will work on the
router.

## Troubleshooting

### While building

| Message | What to do |
|---|---|
| `GPIO already used in the device tree` | choose another GPIO |
| `node /i2c ... already exists` | the device already has an I2C bus in its device tree (e.g. GL-AR300M); remove `I2C_GPIO`, add `kmod-i2c-gpio` to `PACKAGES` and use that bus |
| `several GPIO controllers` | set `I2C_GPIO_CONTROLLER` to one of the listed |
| `no pinmux_jtag_disable_pins` | JTAG cannot be turned off on this device, remove `I2C_JTAG_DISABLE` or use other pins |
| `unknown kernel layout` and other errors about the kernel | the device is not supported |
| `the new kernel is too big` | the new kernel must not be bigger than the original one on this device, and it is; not supported |
| `warning: the kernel has grown` | on a device with NAND, check that the kernel still fits in its partition |
| `has no I2C bus` | the change did not get into the image, the device is not supported |
| `cannot check if ... has the I2C bus` | the image format is not supported |

### On the router

| Problem | What to check |
|---|---|
| no `/dev/i2c-*` | `dmesg \| grep -i i2c` and `ls /sys/bus/i2c/devices/` |
| `lsmod` shows no I2C modules | normal if the drivers are built into the kernel, as on ath79 |
| `i2cdetect` finds nothing | wiring, pull-ups, SDA and SCL swapped, JTAG or other function of the pins |
| errors while reading | slower bus, e.g. `I2C_DELAY=20` |

## How it works

1. `create_image` unpacks a fresh ImageBuilder.
2. `tools/ib-i2c patch` finds the kernel and the device tree of the device.
3. `tools/dtb_i2c.py` takes the device tree out of the kernel, adds an `i2c-gpio`
   node, and puts everything back with sizes and checksums updated.
4. The ImageBuilder makes the image with the modified kernel.
5. `tools/ib-i2c verify` checks that the finished image has the bus.

To see the whole device tree of an image:

```sh
python3 tools/dtb_i2c.py dump image/home.livingroom-25.12.6.bin
```
