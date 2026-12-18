# openwrt-image-autobuilder

Scripts that build ready-to-flash [OpenWrt](https://openwrt.org) images for many
routers, each with its own packages and configuration baked in.

- **No compiling.** The official OpenWrt ImageBuilder is downloaded automatically.
- **One directory per router**, with its settings and files.
- **Any target.** The right image is found automatically among the created files.
- **Optional I2C bus** on GPIO pins, without rebuilding the kernel, see
  [docs/i2c.md](docs/i2c.md).

## Requirements

Linux on x86_64, with the tools needed by the ImageBuilder. On Debian or Ubuntu:

```sh
sudo apt install make perl python3 rsync unzip wget gawk file zstd
```

## Quick start

1. Create the settings for all routers, and adjust them if needed:

   ```sh
   cp common-example.conf common.conf
   ```

2. Create a directory for the router:

   ```sh
   mkdir routers/home.livingroom
   ```

   Or copy the example, which has the files from the next steps:

   ```sh
   cp -r routers/example-router routers/home.livingroom
   ```

3. Create or adjust `routers/home.livingroom/config`:

   ```sh
   TARGET=ath79
   SUBTARGET=generic
   PROFILE=glinet_gl-ar150
   PACKAGES="luci"

   # optional: I2C bus, SDA on GPIO1 and SCL on GPIO17
   #I2C_GPIO="1,17"
   ```

   To turn it on, remove the `#` before `I2C_GPIO`.

   On a router that already runs OpenWrt, `ubus call system board` shows these
   values: `"target": "ath79/generic"` is the target and subtarget, and
   `"board_name": "glinet,gl-ar150"` is usually the profile, with `_` instead of `,`.

4. Optionally, put files for the router in `routers/home.livingroom/files`.
   They are copied to the root of its file system, for example:

   - `files/etc/uci-defaults/99-custom`: a script that configures the router on the
     first boot,
   - `files/etc/openvpn/openvpn.conf`: a configuration file of a program.

   An example of `99-custom`:

   ```sh
   uci set system.@system[0].hostname='livingroom'
   uci set system.@system[0].zonename='Europe/Warsaw'
   uci set system.@system[0].timezone='CET-1CEST,M3.5.0,M10.5.0/3'

   # address of the router
   uci set network.lan.ipaddr='192.168.20.1/24'

   # Wi-Fi
   uci set wireless.radio0.channel='11'
   uci set wireless.radio0.country='PL'
   uci set wireless.radio0.htmode='HT20'
   uci set wireless.radio0.disabled='0'

   uci set wireless.default_radio0.ssid='myssid'
   uci set wireless.default_radio0.key='StrongPassword'
   uci set wireless.default_radio0.encryption='psk2'
   uci set wireless.default_radio0.disabled='0'

   # allow SSH from the Internet, only from this address
   uci set firewall.ssh_wan='rule'
   uci set firewall.ssh_wan.name='Allow-SSH-WAN'
   uci set firewall.ssh_wan.src='wan'
   uci set firewall.ssh_wan.src_ip='203.0.113.10'
   uci set firewall.ssh_wan.proto='tcp'
   uci set firewall.ssh_wan.dest_port='22'
   uci set firewall.ssh_wan.target='ACCEPT'

   uci commit
   ```

   Unlike a complete file from `/etc/config`, the script changes only the settings
   that you need and leaves the defaults of OpenWrt for the rest.

5. Build the image:

   ```sh
   ./create_image home.livingroom
   ```

The image is saved as `image/home.livingroom-25.12.6.bin`. The extension depends
on the device.

## Router settings

Settings in `routers/<router>/config`. The file is a shell script, so there are
no spaces around `=`.

| Setting | Required | Meaning |
|---|---|---|
| `TARGET` | yes | OpenWrt target, e.g. `ath79` |
| `SUBTARGET` | yes | OpenWrt subtarget, e.g. `generic` |
| `PROFILE` | yes | device profile, e.g. `glinet_gl-ar150` |
| `PACKAGES` | | packages to add, or to remove with `-`, e.g. `"luci -ppp"` |
| `RELEASE` | | OpenWrt release for this router, 24.10 or newer |
| `IMAGE_SUFFIX` | | end of the image file name, to choose another image than the automatic one, e.g. `ext4-combined.img.gz` |
| `I2C_...` | | additional I2C bus, see [docs/i2c.md](docs/i2c.md) |

Settings for all routers are in `common.conf`:

| Setting | Meaning |
|---|---|
| `RELEASE` | default OpenWrt release |
| `PACKAGES_BASE` | packages installed on every router |

Keep your own settings there, e.g. a longer list of packages:

```sh
PACKAGES_BASE="nano bind-host iperf3 mtr nmap screen tcpdump"
```

The settings of a router take precedence over `common.conf`.

A router can skip a package from `PACKAGES_BASE`, e.g. `PACKAGES="-iperf3"`. This
helps when the image is too big for a small flash.

## Own packages

Packages that are not in the OpenWrt repositories, e.g. your own programs, go to
`packages/`, common for all routers:

```
packages/
  all/                  packages without compiled code (shell, Lua, ucode scripts)
  mips_24kc/            e.g. ath79
  mipsel_24kc/          e.g. ramips mt7620, mt76x8
  aarch64_cortex-a53/   e.g. mediatek/filogic
```

A package with compiled code works only on one architecture, so it goes to the
directory of that architecture. A router uses `all/` and the directory of its
own architecture. The architecture of a router is shown by
`cat /etc/apk/arch` on the router, or by `CONFIG_TARGET_ARCH_PACKAGES` in the
`.config` of the ImageBuilder.

The packages are only offered to the ImageBuilder. A package is installed when it
is in `PACKAGES` or `PACKAGES_BASE`, e.g.:

```sh
PACKAGES="luci light-tracking"
```

Things to keep in mind:

- **Same name as an official package:** the package with the higher version is
  installed, so your package can replace the official one, or the other way round.
- **Same package twice,** e.g. two versions in one directory, or the same name in
  `all/` and in an architecture directory: the higher version is installed. Keep
  only one version.
- **Dependencies:** a compiled package depends on libraries of the release it was
  built for, and a kernel module (`kmod-...`) on the exact kernel version. If
  they do not match, the ImageBuilder stops with an error.

`packages/` is in `.gitignore`.

## Building for several routers

Give the routers of one group a common beginning of the name, e.g.
`home.livingroom` and `home.attic`. Then, in the directory of the project:

```sh
./create_group routers/home.*                              # the whole group
./create_group routers/home.livingroom routers/home.attic  # selected routers
```

The `routers/` part may be left out, e.g. `./create_group home.*`. Then the
script finds the routers itself, also when it is run from another directory.

It checks all the names first and stops at the first error.
`./create_group routers/*` builds all routers, including the example, which has
a sample Wi-Fi password.

## Flashing

Copy the image to the router, and then on the router:

```sh
sysupgrade -n /tmp/home.livingroom-25.12.6.bin
```

`-n` drops the old settings of the router. Without it, the settings kept from the
router replace the files from `files`, and the scripts from `files/etc/uci-defaults`
run on top of them.

This works on a router that already runs OpenWrt. For the first installation, see
the page of the device in the [OpenWrt Table of Hardware](https://openwrt.org/toh/start).

> **Warning:** a wrong image can make the router unusable. Test a new release on
> one router first, preferably one that you know how to recover.

## Passwords and keys

The files in `files/` often contain Wi-Fi passwords, VPN keys or password hashes.
**Do not push them to a public repository.** The created images contain them as
well.

## Good to know

- **Disk space:** downloaded ImageBuilders stay in `work/`. Delete the directory
  any time, they will be downloaded again.
- **Old images:** building again replaces the image of the same router and
  release.
- **One build at a time:** all routers use the same ImageBuilder directory in
  `work/`, so two builds running at once would break each other.

## Troubleshooting

| Message | What to do |
|---|---|
| `common.conf not found` | copy `common-example.conf` to `common.conf` |
| `routers/<router>/config not found` | check the name of the router, its directory has to be in `routers/` |
| `... is not set in ...` | add the missing setting |
| `wget: ... 404 Not Found` | check `TARGET`, `SUBTARGET` and `RELEASE` |
| `cannot unpack ...` | install `zstd`, check the free disk space, or delete the broken file from `work/` |
| `no image created ..., it may be too big` | remove some packages, e.g. `PACKAGES="-iperf3"` |
| `no installable image found` or `several images` | set `IMAGE_SUFFIX` to the end of one of the listed files |

## Project files

| File | Purpose |
|---|---|
| `create_image` | builds the image for one router |
| `create_group` | builds images for several routers |
| `tools/find_image.py` | chooses the image among the files made by the ImageBuilder |
| `tools/ib-i2c` | adds the I2C bus to the ImageBuilder |
| `tools/dtb_i2c.py` | modifies the device tree in the kernel |
| `common.conf` | settings for all routers |
| `common-example.conf` | example of `common.conf` |
| `routers/<router>/` | settings and files of a router |
| `routers/example-router/` | example of the settings and files of a router |
| `packages/` | own packages, see [Own packages](#own-packages) |
| `work/` | downloaded ImageBuilders |
| `image/` | created images |

## License

[GPL-3.0-or-later](LICENSE)

Copyright (C) 2026 Karol Dudek
