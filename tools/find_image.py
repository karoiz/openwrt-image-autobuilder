#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Karol Dudek <karoiz@sli.pl>
"""Find the image to install among the files created by the OpenWrt ImageBuilder.

The list of files comes from profiles.json, written by the ImageBuilder.

Usage:
  find_image.py <dir-with-profiles.json> <profile>

Prints the file name and its extension, e.g. "openwrt-...-sysupgrade.img.gz img.gz".
"""

import json
import os
import sys

# what to choose if there are several images, the best first
TYPES = ["sysupgrade", "sdcard", "combined-efi", "combined", "trx"]
FILESYSTEMS = ["squashfs", "ext4"]


class ImageError(Exception):
    """Any problem reported to the user as an error message."""


def load_profile(directory, profile):
    path = os.path.join(directory, "profiles.json")
    with open(path, encoding="utf-8") as f:
        profiles = json.load(f)["profiles"]
    if profile not in profiles:
        raise ImageError(f"no profile {profile} in {path}")
    return profiles[profile]


def rank(image):
    """Return the position of the image on the list of preferences."""
    return (TYPES.index(image["type"]), FILESYSTEMS.index(image["filesystem"]))


def find_image(directory, profile):
    """Return (file name, extension)."""
    data = load_profile(directory, profile)
    existing = [image for image in data["images"]
                if os.path.isfile(os.path.join(directory, image["name"]))]

    # images without a file system, e.g. bootloaders, are not for installing
    usable = [image for image in existing
              if image.get("type") in TYPES
              and image.get("filesystem") in FILESYSTEMS]

    if not usable:
        names = "".join(f"\n  {image['name']}" for image in existing)
        if names:
            raise ImageError(
                f"no installable image found for {profile}. Either it is too "
                "big for the device (look for \"too big\" above), or choose one of "
                f"the created files with IMAGE_SUFFIX:{names}")
        raise ImageError(f"no image created for {profile}, it may be too big for "
                         "the device (look for \"too big\" above)")

    best = min(rank(image) for image in usable)
    chosen = [image["name"] for image in usable if rank(image) == best]
    if len(chosen) > 1:
        names = "".join(f"\n  {name}" for name in chosen)
        raise ImageError(f"several images for {profile}, choose one with "
                         f"IMAGE_SUFFIX:{names}")

    # the prefix has dots as well (OpenWrt release), so skip it first
    name = chosen[0]
    end = name[len(data["image_prefix"]):]
    return name, end.split(".", 1)[1]


def main():
    if len(sys.argv) != 3:
        print(__doc__)
        return 1
    try:
        print(*find_image(sys.argv[1], sys.argv[2]))
        return 0
    except (ImageError, OSError, ValueError) as e:
        error = e
    except (KeyError, IndexError) as e:
        error = f"unexpected content of profiles.json: {e!r}"
    print(f"find_image: error: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
