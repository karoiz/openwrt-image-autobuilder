#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Karol Dudek <karoiz@sli.pl>
"""Add an I2C bus to the device tree of a prebuilt OpenWrt kernel.

Two modes:
  --sda N --scl M   add an "i2c-gpio" (bit-banged) bus on two GPIOs
  --enable NODE     set status = "okay" on an I2C controller that the device
                    tree already describes but leaves disabled

Supported kernels, of OpenWrt targets ath79, ramips and mediatek/filogic:
  - LZMA-compressed kernel with the device tree blob (DTB) appended at its end,
    in a uImage (LZMA, gzip or none, any magic number), with a TP-Link v1
    header, or with no header (e.g. TP-Link v2, SEAMA)
  - the same inside a loader (lzma-loader, OKLI, ELF loader of MikroTik)
  - FIT image, or a standalone .dtb joined with the kernel later
Other layouts are detected and refused.

The kernel code itself is not touched, so the result is still the official
kernel and official kmod packages keep working.

Only the Python 3 standard library is used.

Commands:
  list         IMAGE    show GPIO and I2C controllers and used GPIOs
  patch-kernel IN OUT   patch a kernel (<profile>-kernel.bin)
  patch-dtb    IN OUT   patch a standalone .dtb file
  verify       IMAGE    check an image; exit code 0 = has the bus, 2 = does not,
                        1 = cannot be checked
  dump         IMAGE    print the whole device tree

IMAGE may be a kernel, a sysupgrade.bin starting with one, a sysupgrade.bin
which is a tar archive (NAND), a FIT image (.itb) or a .dtb.
"""

import argparse
import gzip
import hashlib
import io
import lzma
import os
import re
import struct
import subprocess
import sys
import tarfile
import tempfile
import zlib


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------

class FdtError(Exception):
    """Any problem reported to the user as an error message."""


def info(message):
    print(f"dtb_i2c: {message}")


def warn(message):
    print(f"dtb_i2c: warning: {message}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Flattened device tree (FDT) parser / writer
# ---------------------------------------------------------------------------

FDT_MAGIC = 0xD00DFEED
FDT_MAGIC_BYTES = struct.pack(">I", FDT_MAGIC)
FDT_HEADER_SIZE = 40

# Tokens of the structure block
FDT_BEGIN_NODE = 1
FDT_END_NODE = 2
FDT_PROP = 3
FDT_NOP = 4
FDT_END = 9


class Node:
    """One device tree node: its properties and child nodes."""

    def __init__(self, name):
        self.name = name
        self.props = []      # list of [name, value as bytes]
        self.children = []   # list of Node

    def prop(self, name):
        """Return the value of a property, None if there is no such property."""
        for prop_name, value in self.props:
            if prop_name == name:
                return value
        return None

    def child(self, name):
        """Return a direct child node, None if there is no such node."""
        for node in self.children:
            if node.name == name:
                return node
        return None

    def walk(self, parent_path=""):
        """Yield (full path, node) for this node and everything below it."""
        if self.name == "":
            path = "/"
        elif parent_path == "/":
            path = "/" + self.name
        else:
            path = parent_path + "/" + self.name
        yield path, self
        for node in self.children:
            yield from node.walk(path)


class Fdt:
    """A whole device tree, with the parts of the header that must be kept."""

    def __init__(self, root, rsvmap, boot_cpuid):
        self.root = root
        self.rsvmap = rsvmap          # reserved memory: list of (address, size)
        self.boot_cpuid = boot_cpuid


def u32_cells(*numbers):
    """Numbers -> property value (big-endian 32-bit cells)."""
    return b"".join(struct.pack(">I", number) for number in numbers)


def cells(value):
    """Property value -> list of numbers, the reverse of u32_cells."""
    count = len(value) // 4
    return list(struct.unpack(f">{count}I", value[:count * 4]))


def _align4(number):
    """Round up to a multiple of 4."""
    return (number + 3) & ~3


def _pad4(data):
    """Pad with zeros to a multiple of 4 bytes."""
    return data + b"\0" * (_align4(len(data)) - len(data))


def fdt_parse(blob):
    """Convert a binary device tree (DTB) to an Fdt object."""
    try:
        return _fdt_parse(blob)
    except (struct.error, ValueError, IndexError) as e:
        raise FdtError(f"damaged device tree: {e}")


def _fdt_parse(blob):
    # Header
    if len(blob) < FDT_HEADER_SIZE:
        raise FdtError("blob too short")
    (magic, totalsize, off_struct, off_strings, off_rsvmap, version,
     _last_comp_version, boot_cpuid, size_strings, size_struct
     ) = struct.unpack(">10I", blob[:FDT_HEADER_SIZE])
    if magic != FDT_MAGIC:
        raise FdtError("bad FDT magic")
    if totalsize > len(blob):
        raise FdtError("FDT totalsize larger than data")
    if version < 16:
        raise FdtError(f"FDT version {version} not supported")
    if version < 17:
        size_struct = totalsize - off_struct

    # Memory reservation block, ends with an empty entry
    rsvmap = []
    pos = off_rsvmap
    while True:
        address, size = struct.unpack(">QQ", blob[pos:pos + 16])
        pos += 16
        if address == 0 and size == 0:
            break
        rsvmap.append((address, size))

    # Strings block: names of all properties
    strings = blob[off_strings:off_strings + size_strings]

    def get_string(offset):
        end = strings.index(b"\0", offset)
        return strings[offset:end].decode("ascii")

    # Structure block: nodes and properties
    root = None
    open_nodes = []   # path from the root to the current node
    pos = off_struct
    end_struct = off_struct + size_struct
    while pos < end_struct:
        token_pos = pos
        (token,) = struct.unpack(">I", blob[pos:pos + 4])
        pos += 4

        if token == FDT_BEGIN_NODE:
            end = blob.index(b"\0", pos)
            node = Node(blob[pos:end].decode("ascii"))
            pos = _align4(end + 1)
            if open_nodes:
                open_nodes[-1].children.append(node)
            elif root is None:
                root = node
            else:
                raise FdtError("second root node")
            open_nodes.append(node)

        elif token == FDT_END_NODE:
            if not open_nodes:
                raise FdtError("unbalanced END_NODE")
            open_nodes.pop()

        elif token == FDT_PROP:
            length, name_offset = struct.unpack(">II", blob[pos:pos + 8])
            pos += 8
            if not open_nodes:
                raise FdtError("property outside node")
            value = bytes(blob[pos:pos + length])
            open_nodes[-1].props.append([get_string(name_offset), value])
            pos = _align4(pos + length)

        elif token == FDT_NOP:
            pass

        elif token == FDT_END:
            break

        else:
            raise FdtError(f"bad token 0x{token:x} at 0x{token_pos:x}")

    if root is None or open_nodes:
        raise FdtError("incomplete structure block")
    return Fdt(root, rsvmap, boot_cpuid)


def fdt_build(fdt):
    """Convert an Fdt object back to a binary device tree (DTB)."""
    # Strings block: every property name is stored only once
    strings = bytearray()
    string_offsets = {}

    def string_offset(name):
        if name not in string_offsets:
            string_offsets[name] = len(strings)
            strings.extend(name.encode("ascii") + b"\0")
        return string_offsets[name]

    # Structure block: nodes and properties
    structure = bytearray()

    def add_node(node):
        structure.extend(u32_cells(FDT_BEGIN_NODE))
        structure.extend(_pad4(node.name.encode("ascii") + b"\0"))
        for name, value in node.props:
            structure.extend(u32_cells(FDT_PROP, len(value), string_offset(name)))
            structure.extend(_pad4(value))
        for child in node.children:
            add_node(child)
        structure.extend(u32_cells(FDT_END_NODE))

    add_node(fdt.root)
    structure.extend(u32_cells(FDT_END))

    # Memory reservation block, ends with an empty entry
    rsvmap = bytearray()
    for address, size in fdt.rsvmap + [(0, 0)]:
        rsvmap.extend(struct.pack(">QQ", address, size))

    # Header
    off_rsvmap = FDT_HEADER_SIZE       # already 8-byte aligned
    off_struct = off_rsvmap + len(rsvmap)
    off_strings = off_struct + len(structure)
    totalsize = off_strings + len(strings)
    version = 17
    last_comp_version = 16
    header = struct.pack(">10I", FDT_MAGIC, totalsize, off_struct, off_strings,
                         off_rsvmap, version, last_comp_version, fdt.boot_cpuid,
                         len(strings), len(structure))
    return header + bytes(rsvmap) + bytes(structure) + bytes(strings)


def _tree_repr(node):
    """Return the node and everything below it as tuples, for comparing."""
    return (node.name,
            [(name, value) for name, value in node.props],
            [_tree_repr(child) for child in node.children])


def check_roundtrip(fdt):
    """Make sure that writing and reading the tree does not change it."""
    again = fdt_parse(fdt_build(fdt))
    if _tree_repr(again.root) != _tree_repr(fdt.root) or again.rsvmap != fdt.rsvmap:
        raise FdtError("DTB writer self-check failed, refusing to continue")


# ---------------------------------------------------------------------------
# Searching the device tree
# ---------------------------------------------------------------------------

# Only controllers with 2 cells (pin, flags) per GPIO are supported
GPIO_CELLS = 2


def find_node(fdt, selector, candidates=None):
    """Find one node by full path, path suffix or node name.

    Searches the list of (path, node) in candidates, by default all nodes.
    """
    if candidates is None:
        candidates = list(fdt.root.walk())
    selector_path = selector.rstrip("/")

    for path, node in candidates:
        if path == selector_path:
            return path, node

    suffix = "/" + selector_path.lstrip("/")
    found = []
    for path, node in candidates:
        name_without_address = node.name.split("@")[0]
        if (path.endswith(suffix) or node.name == selector_path
                or name_without_address == selector_path):
            found.append((path, node))

    if not found:
        raise FdtError(f"node '{selector}' not found")
    if len(found) > 1:
        paths = ", ".join(path for path, _ in found)
        raise FdtError(f"node '{selector}' is ambiguous: {paths}")
    return found[0]


def get_phandle(node):
    """Return the number other nodes use to refer to this one, None if not set."""
    value = node.prop("phandle") or node.prop("linux,phandle")
    return cells(value)[0] if value else None


def all_phandles(fdt):
    """Return the set of all phandles used in the device tree."""
    phandles = set()
    for _, node in fdt.root.walk():
        for name in ("phandle", "linux,phandle"):
            value = node.prop(name)
            if value is not None and len(value) == 4:
                phandles.add(cells(value)[0])
    return phandles


def ensure_phandle(fdt, node):
    """Return the phandle of the node, add it if there is none."""
    phandle = get_phandle(node)
    if phandle is None:
        phandle = max(all_phandles(fdt) | {0}) + 1
        node.props.append(["phandle", u32_cells(phandle)])
    return phandle


def get_status(node):
    """Return the status of a node, which is "okay" if not set."""
    value = node.prop("status")
    if value is None:
        return "okay"
    return value.rstrip(b"\0").decode("ascii", "replace")


def get_compatible(node):
    return node.prop("compatible") or b""


def get_pin_count(gpio_node):
    """Return the number of pins of a GPIO controller, None if not known."""
    value = gpio_node.prop("ngpios")
    return cells(value)[0] if value else None


def gpio_controllers(fdt):
    """Return a list of (path, node) of all GPIO controllers."""
    return [(path, node) for path, node in fdt.root.walk()
            if node.prop("gpio-controller") is not None]


def find_gpio_controller(fdt, selector=None):
    """Return (path, node) of the GPIO controller to use for the bus."""
    found = gpio_controllers(fdt)
    if selector:
        return find_node(fdt, selector, found)
    if len(found) == 1:
        return found[0]

    # several controllers: prefer the one of the ath79 SoC
    ath79_soc = [(path, node) for path, node in found if node.name == "gpio@18040000"]
    if len(ath79_soc) == 1:
        return ath79_soc[0]

    paths = ", ".join(path for path, _ in found) or "none"
    raise FdtError("several GPIO controllers, choose one with --gpio-controller: "
                   + paths)


def is_gpio_property(name):
    return name in ("gpio", "gpios") or name.endswith(("-gpio", "-gpios"))


def gpio_users(fdt, phandle):
    """Yield (path, property, pin) for every reference to the GPIO controller."""
    for path, node in fdt.root.walk():
        # pins set permanently by the controller itself: list of pin, flags
        if get_phandle(node) == phandle:
            for hog in node.children:
                if hog.prop("gpio-hog") is not None:
                    for pin in cells(hog.prop("gpios") or b"")[::GPIO_CELLS]:
                        yield f"{path}/{hog.name}", "gpios", pin

        if node.prop("gpio-hog") is not None:
            continue
        for name, value in node.props:
            if not is_gpio_property(name):
                continue
            # the value is a list of: phandle of the controller, pin, flags
            numbers = cells(value)
            i = 0
            while i < len(numbers):
                if numbers[i] == phandle and i + 1 < len(numbers):
                    yield path, name, numbers[i + 1]
                    i += 1 + GPIO_CELLS
                else:
                    i += 1


def is_i2c_controller(node):
    """True for a node named i2c@... or with an i2c compatible string."""
    return node.name.split("@")[0] == "i2c" or b"i2c" in get_compatible(node)


def i2c_controllers(fdt):
    """Return a list of (path, node) of all I2C controllers."""
    return [(path, node) for path, node in fdt.root.walk()
            if is_i2c_controller(node)]


def set_prop(node, name, value, add=False):
    """Set the value of a property; add it if add is True, else it must exist."""
    for prop in node.props:
        if prop[0] == name:
            prop[1] = value
            return
    if not add:
        raise FdtError(f"no property '{name}' in {node.name}")
    node.props.append([name, value])


# ---------------------------------------------------------------------------
# Adding an I2C bus to the device tree
# ---------------------------------------------------------------------------

# include/dt-bindings/gpio/gpio.h: GPIO_ACTIVE_HIGH = 0,
# GPIO_OPEN_DRAIN = GPIO_SINGLE_ENDED (2) | GPIO_LINE_OPEN_DRAIN (4)
GPIO_OPEN_DRAIN = 6


def check_bus_options(args):
    """Check the options that choose the bus, before anything is modified."""
    if args.enable:
        if args.jtag_disable:
            raise FdtError("--jtag-disable (I2C_JTAG_DISABLE) works only with "
                           "--sda/--scl (I2C_GPIO)")
        if args.sda is not None or args.scl is not None:
            raise FdtError("use either --enable (I2C_ENABLE) or --sda/--scl "
                           "(I2C_GPIO), not both")
        return

    if args.sda is None or args.scl is None:
        raise FdtError("give --sda and --scl (I2C_GPIO), or --enable (I2C_ENABLE)")
    if args.sda == args.scl:
        raise FdtError(f"SDA and SCL must be different GPIOs, both are {args.sda}")
    if args.sda < 0 or args.scl < 0:
        raise FdtError("GPIO numbers must not be negative")
    if args.delay < 0:
        raise FdtError("--delay (I2C_DELAY) must not be negative")


def check_gpio_controller(path, gpio_node, pins):
    """Make sure that the controller is supported and has the given pins."""
    value = gpio_node.prop("#gpio-cells")
    gpio_cells = cells(value)[0] if value else GPIO_CELLS
    if gpio_cells != GPIO_CELLS:
        raise FdtError(f"unexpected #gpio-cells = {gpio_cells} on {path}")

    pin_count = get_pin_count(gpio_node)
    for pin in pins:
        if pin_count is not None and pin >= pin_count:
            raise FdtError(f"GPIO{pin} does not exist, {path} has only "
                           f"GPIO0 to GPIO{pin_count - 1}")


def check_node_name_free(fdt, node_name):
    """Make sure that there is no node with the name of the new one."""
    node = fdt.root.child(node_name)
    if node is None:
        return
    if b"i2c-gpio" in get_compatible(node):
        raise FdtError(f"node /{node_name} with i2c-gpio already exists, the "
                       "device probably has an I2C bus already")
    raise FdtError(f"node /{node_name} already exists")


def check_conflicts(fdt, phandle, pins):
    """Make sure that nothing else uses the given pins, e.g. LEDs or buttons."""
    conflicts = [(path, name, pin) for path, name, pin in gpio_users(fdt, phandle)
                 if pin in pins]
    if conflicts:
        users = "; ".join(f"{path} {name} uses GPIO{pin}"
                          for path, name, pin in conflicts)
        raise FdtError(f"GPIO already used in the device tree: {users}")


# Node of the ath79 device trees with the pin settings which turn JTAG off.
# They are applied only if some device refers to this node.
JTAG_NODE = "pinmux_jtag_disable_pins"


def used_pin_settings(node):
    """Return phandles of the pin settings used by the enabled devices."""
    if get_status(node) not in ("okay", "ok"):
        return set()
    phandles = set(cells(node.prop("pinctrl-0") or b""))
    for child in node.children:
        phandles |= used_pin_settings(child)
    return phandles


def pin_bits(node):
    """Return a list of (register, value, mask) set by the node."""
    numbers = cells(node.prop("pinctrl-single,bits") or b"")
    return list(zip(numbers[::3], numbers[1::3], numbers[2::3]))


def disable_jtag(fdt, i2c_node):
    """Turn JTAG off when the bus starts, so that its pins can be used as GPIO."""
    for path, pinmux in fdt.root.walk():
        jtag = pinmux.child(JTAG_NODE)
        if jtag is not None:
            break
    else:
        raise FdtError(f"no {JTAG_NODE} in the device tree, turning JTAG off "
                       "is not supported on this device")
    if len(pin_bits(jtag)) != 1:
        raise FdtError(f"unexpected content of {path}/{JTAG_NODE}")
    register, value, mask = pin_bits(jtag)[0]

    # The same setting cannot be used by two devices, the second one would fail.
    used = used_pin_settings(fdt.root)
    for node in pinmux.children:
        if get_phandle(node) not in used:
            continue
        for other_register, other_value, other_mask in pin_bits(node):
            if other_register != register or not other_mask & mask:
                continue
            if (other_mask & mask, other_value & mask) == (mask, value):
                info(f"JTAG is already turned off by {path}/{node.name}")
                return
            raise FdtError(f"{path}/{node.name} sets JTAG differently")

    i2c_node.props += [
        ["pinctrl-names", b"default\0"],
        ["pinctrl-0", u32_cells(ensure_phandle(fdt, jtag))],
    ]
    info(f"JTAG turned off with {path}/{JTAG_NODE}")


def add_i2c_gpio(fdt, args):
    """Add an i2c-gpio (bit-banged) bus to the root of the device tree."""
    pins = (args.sda, args.scl)
    path, gpio_node = find_gpio_controller(fdt, args.gpio_controller)
    check_gpio_controller(path, gpio_node, pins)
    check_node_name_free(fdt, args.node)

    # The new node refers to the GPIO controller by its phandle, so it needs one.
    phandle = ensure_phandle(fdt, gpio_node)
    check_conflicts(fdt, phandle, pins)

    node = Node(args.node)
    node.props = [
        ["compatible", b"i2c-gpio\0"],
        ["sda-gpios", u32_cells(phandle, args.sda, GPIO_OPEN_DRAIN)],
        ["scl-gpios", u32_cells(phandle, args.scl, GPIO_OPEN_DRAIN)],
        ["i2c-gpio,delay-us", u32_cells(args.delay)],
        ["#address-cells", u32_cells(1)],
        ["#size-cells", u32_cells(0)],
    ]
    if args.jtag_disable:
        disable_jtag(fdt, node)
    fdt.root.children.append(node)

    info(f"GPIO controller {path}, phandle 0x{phandle:x}")


def enable_i2c(fdt, selector):
    """Enable an I2C controller that the device tree already has."""
    path, node = find_node(fdt, selector)
    if not is_i2c_controller(node):
        raise FdtError(f"{path} does not look like an I2C controller")
    old_status = get_status(node)
    # status = "okay" enables the device
    set_prop(node, "status", b"okay\0", add=True)
    info(f"enabled {path} (status was '{old_status}')")
    return path


def patch_dtb_bytes(blob, args):
    """Return the DTB with the bus added or enabled, as requested in args."""
    check_bus_options(args)
    fdt = fdt_parse(blob)
    # Self-check of the writer on this very DTB before changing anything.
    check_roundtrip(fdt)

    if args.enable:
        path = enable_i2c(fdt, args.enable)
        new_blob = fdt_build(fdt)
        _, node = find_node(fdt_parse(new_blob), path)
        if get_status(node) != "okay":
            raise FdtError("internal error: status not set after rebuild")
        return new_blob

    add_i2c_gpio(fdt, args)
    new_blob = fdt_build(fdt)
    if fdt_parse(new_blob).root.child(args.node) is None:
        raise FdtError("internal error: node missing after rebuild")
    info(f"added /{args.node}: SDA=GPIO{args.sda} SCL=GPIO{args.scl} "
         f"delay={args.delay} us (DTB {len(blob)} -> {len(new_blob)} bytes)")
    return new_blob


# ---------------------------------------------------------------------------
# LZMA compression
# ---------------------------------------------------------------------------

def lzma_props(stream):
    """Decode the parameters (lc, lp, pb) from the header of an LZMA stream."""
    # the first byte is (pb * 5 + lp) * 9 + lc
    rest, lc = divmod(stream[0], 9)
    pb, lp = divmod(rest, 5)
    return lc, lp, pb


def lzma_split(data):
    """Decompress an LZMA stream, return (decompressed data, what follows it)."""
    decompressor = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE)
    raw = decompressor.decompress(data)
    if not decompressor.eof:
        raise FdtError("LZMA stream incomplete")
    return raw, decompressor.unused_data


# Start of an LZMA stream: parameters, dictionary size (a power of 2, from 64 KiB),
# uncompressed size (64 bits, less than 4 GiB or unknown)
LZMA_START = re.compile(
    rb"(?=[\0-\xe0]\0(?:\0[\x01\x02\x04\x08\x10\x20\x40\x80]\0|\0\0[\x01\x02\x04])"
    rb"(?:.{4}\0{4}|\xff{8}))", re.DOTALL)


def is_lzma(data):
    return LZMA_START.match(data) is not None


# values of the -fb option to try, which one is the best depends on the data
LZMA_WORD_SIZES = [273, 240, 208, 176, 152, 120, 104, 88, 72, 64, 56, 48, 40, 32]


def lzma_pack(data, reference_stream, lzma_tool, limit=None):
    """Compress with OpenWrt's own lzma tool, like the reference stream.

    Only OpenWrt's tool is used, so the result has exactly the format of an
    official kernel. Python's lzma module is used only to decompress (for
    checking), never to produce a kernel.

    If the result is longer than limit, other compression settings are tried,
    which make no difference when decompressing.
    """
    if not lzma_tool or not os.access(lzma_tool, os.X_OK):
        raise FdtError(f"OpenWrt lzma tool not found: {lzma_tool} "
                       "(expected staging_dir/host/bin/lzma in the ImageBuilder)")
    lc, lp, pb = lzma_props(reference_stream)
    # Same call as OpenWrt's Build/lzma in include/image-commands.mk
    options = [f"-lc{lc}", f"-lp{lp}", f"-pb{pb}"]
    # the bootloader may have memory only for the dictionary of the original size
    dict_size = int.from_bytes(reference_stream[1:5], "little")
    options.append(f"-d{dict_size.bit_length() - 1}")

    info(f"compressing with {lzma_tool}")
    stream = _run_lzma_tool(data, lzma_tool, options)
    if limit is not None and len(stream) > limit:
        info("the kernel must not grow, looking for a better compression")
        for word_size in LZMA_WORD_SIZES:
            stream = _run_lzma_tool(data, lzma_tool, options + [f"-fb{word_size}"])
            if len(stream) <= limit:
                break
    if limit is not None and len(stream) > limit:
        raise FdtError(f"the new kernel is too big: {len(stream)} bytes, "
                       f"there is place for {limit}")

    if stream[:5] != reference_stream[:5]:
        raise FdtError("LZMA parameters differ from the original kernel")
    if lzma_split(stream) != (data, b""):
        raise FdtError("LZMA re-compression check failed")
    return stream


def _run_lzma_tool(data, lzma_tool, options):
    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "in")
        target = os.path.join(temp_dir, "out")
        write_file(source, data)
        subprocess.run([lzma_tool, "e", source, target] + options,
                       check=True, stdout=subprocess.DEVNULL)
        return read_file(target)


# ---------------------------------------------------------------------------
# Kernel image: uImage
# ---------------------------------------------------------------------------

UIMAGE_HEADER = ">7I4B32s"
UIMAGE_HEADER_SIZE = 64
UIMAGE_COMPRESSION_NONE = 0
UIMAGE_COMPRESSION_GZIP = 1
UIMAGE_COMPRESSION_LZMA = 3

# The kernel reserves this much space for the appended DTB
MAX_DTB_SIZE = 0x100000


class UImage:
    """Kernel image with the legacy U-Boot header, checks its CRCs when read.

    Some vendors use their own magic number, so it is not checked.
    """

    def __init__(self, data):
        if not is_uimage(data):
            raise FdtError("no valid uImage header")
        header = data[:UIMAGE_HEADER_SIZE]
        (self.magic, _header_crc, self.time, self.size, self.load, self.entry,
         data_crc, self.os, self.arch, self.type, self.compression, self.name
         ) = struct.unpack(UIMAGE_HEADER, header)

        # there may be something after the kernel, e.g. rootfs in sysupgrade.bin
        self.payload = data[UIMAGE_HEADER_SIZE:UIMAGE_HEADER_SIZE + self.size]
        self.rest = data[UIMAGE_HEADER_SIZE + self.size:]
        if len(self.payload) != self.size:
            raise FdtError("uImage truncated")
        if zlib.crc32(self.payload) != data_crc:
            raise FdtError("uImage data CRC mismatch")

    def _header(self, header_crc, payload):
        return struct.pack(UIMAGE_HEADER, self.magic, header_crc, self.time,
                           len(payload), self.load, self.entry, zlib.crc32(payload),
                           self.os, self.arch, self.type, self.compression, self.name)

    def build(self, payload):
        """Return the image with a new payload and the sizes and CRCs updated."""
        header_crc = zlib.crc32(self._header(0, payload))
        return self._header(header_crc, payload) + payload


def is_uimage(data):
    """True if data starts with a uImage header, judging by the CRC of the header."""
    header = data[:UIMAGE_HEADER_SIZE]
    if len(header) < UIMAGE_HEADER_SIZE:
        return False
    # the CRC of the header is calculated with zeros in place of that CRC
    crc = zlib.crc32(header[:4] + b"\0\0\0\0" + header[8:])
    return crc == int.from_bytes(header[4:8], "big")


def split_appended_dtb(raw):
    """Split a raw kernel into (kernel, dtb, tail), None if it has no DTB.

    dtb is the FDT appended at the very end, tail is the zero padding after it.
    """
    pos = len(raw)
    while True:
        pos = raw.rfind(FDT_MAGIC_BYTES, 0, pos)
        if pos < 0:
            return None
        dtb_size = int.from_bytes(raw[pos + 4:pos + 8], "big")
        end = pos + dtb_size
        tail = raw[end:]
        if dtb_size >= FDT_HEADER_SIZE and end <= len(raw) and not tail.strip(b"\0"):
            return raw[:pos], raw[pos:end], tail
        # magic found inside something else, keep searching backwards


# ---------------------------------------------------------------------------
# TP-Link v1 header: MD5 of the header and kernel, with a salt
# ---------------------------------------------------------------------------

TPLINK_HEADER_SIZE = 512
TPLINK_MAGIC = b"\x01\0\0\0"
TPLINK_MD5 = slice(76, 92)
# tools/firmware-utils/src/mktplinkfw.c: md5salt_normal, md5salt_boot
TPLINK_SALTS = [bytes.fromhex("dcd73aa5c39598fbddf9e7f40eae4738"),
                bytes.fromhex("8cef335bd5c5cefaa79c28dab2e90f42")]


def is_tplink(data):
    return data[:4] == TPLINK_MAGIC and is_lzma(data[TPLINK_HEADER_SIZE:])


def tplink_md5(data, salt):
    salted = bytearray(data)
    salted[TPLINK_MD5] = salt
    return hashlib.md5(salted).digest()


# ---------------------------------------------------------------------------
# FIT image
# ---------------------------------------------------------------------------

def fit_data(data, image):
    """Return the content of one image of a FIT, also if stored after its tree."""
    value = image.prop("data")
    if value is not None:
        return value

    size = image.prop("data-size")
    position = image.prop("data-position")
    offset = image.prop("data-offset")
    if size is None or (position is None and offset is None):
        raise FdtError(f"no data of {image.name} in the FIT image")
    if position is not None:
        start = cells(position)[0]
    else:
        # relative to the end of the FIT tree
        start = _align4(int.from_bytes(data[4:8], "big")) + cells(offset)[0]
    return data[start:start + cells(size)[0]]


def fit_dtb_node(root):
    """Return the node of the device tree used by the default configuration."""
    def get_child(node, name):
        child = node.child(name)
        if child is None:
            raise FdtError(f"no '{name}' in the FIT image")
        return child

    def first_string(node, name):
        value = node.prop(name)
        if value is None:
            raise FdtError(f"no property '{name}' in the FIT image")
        return value.split(b"\0")[0].decode("ascii", "replace")

    configurations = get_child(root, "configurations")
    config = get_child(configurations, first_string(configurations, "default"))
    # the first one is the device tree, the next ones are overlays
    return get_child(get_child(root, "images"), first_string(config, "fdt"))


FIT_HASHES = {
    b"crc32\0": lambda data: u32_cells(zlib.crc32(data)),
    b"md5\0": lambda data: hashlib.md5(data).digest(),
    b"sha1\0": lambda data: hashlib.sha1(data).digest(),
    b"sha256\0": lambda data: hashlib.sha256(data).digest(),
}


def fit_hashes(image):
    """Return a list of (node, value, function) of hashes of an image in a FIT."""
    result = []
    for node in image.children:
        algo = node.prop("algo")
        if algo not in FIT_HASHES or node.prop("value") is None:
            raise FdtError(f"unknown {node.name} of {image.name} in the FIT image")
        result.append((node, node.prop("value"), FIT_HASHES[algo]))
    return result


def check_fit_hashes(image, data):
    for node, value, function in fit_hashes(image):
        if function(data) != value:
            raise FdtError(f"wrong {node.name} of {image.name} in the FIT image")


# ---------------------------------------------------------------------------
# Patching a kernel in any of the supported layouts
# ---------------------------------------------------------------------------

# start of an ELF file, e.g. the loader of MikroTik
ELF_MAGIC = b"\x7fELF"

# magic number of the uImage started by the lzma-loader
OKLI_MAGIC = b"OKLI"


def split_padding(rest):
    """Return the length of the padding (zeros or 0xff) at the start of rest."""
    if rest[:1] not in (b"\0", b"\xff"):
        return 0
    return len(rest) - len(rest.lstrip(rest[:1]))


def find_lzma(data):
    """Return the position of an LZMA stream with a kernel, None if not found."""
    for match in LZMA_START.finditer(data):
        pos = match.start()
        try:
            raw, _ = lzma_split(data[pos:])
        except (FdtError, lzma.LZMAError, EOFError):
            continue
        # the kernel itself or a loader with the kernel
        if split_appended_dtb(raw) is not None or find_lzma(raw) is not None:
            return pos
    return None


class KernelPatcher:
    """Replaces the device tree in a kernel.

    patch(dtb) returns the new device tree, pack(data, reference, limit) returns
    data compressed like the reference LZMA stream, to at most limit bytes.
    """

    def __init__(self, patch, pack):
        self.patch = patch
        self.pack = pack

    def kernel(self, data):
        """Return the kernel with the device tree replaced."""
        if data[:4] == FDT_MAGIC_BYTES:
            return self.fit(data)
        if is_uimage(data):
            return self.uimage(data)
        if is_tplink(data):
            return self.tplink(data)
        if data[:4] == ELF_MAGIC:
            return self.loader(data)
        if is_lzma(data):
            return self.lzma(data)
        raise FdtError(f"unknown kernel layout (starts with {data[:8].hex()})")

    def with_rest(self, old, new, rest):
        """Add what followed the original kernel, at the same offset as before.

        It can be moved only at the cost of padding. Unknown data is refused, as
        it may be e.g. a checksum.
        """
        if not rest:
            return new
        padding = split_padding(rest)
        after = rest[padding:]
        # some NAND devices have another uImage header there, with no data
        if after and not (len(after) == UIMAGE_HEADER_SIZE and is_uimage(after)):
            raise FdtError("unknown data after the kernel, this kernel layout "
                           "is not supported")
        growth = len(new) - len(old)
        if growth > padding:
            raise FdtError("the new kernel does not fit in the padding "
                           "of the original one")
        if growth < 0:
            return new + rest[:1] * -growth + rest
        return new + rest[growth:]

    def uimage(self, data):
        image = UImage(data)
        if image.compression == UIMAGE_COMPRESSION_LZMA:
            payload = self.lzma(image.payload)
        elif image.compression == UIMAGE_COMPRESSION_GZIP:
            payload = gzip.compress(self.raw(gzip.decompress(image.payload)), 9,
                                    mtime=0)
        elif image.compression == UIMAGE_COMPRESSION_NONE:
            payload = self.loader(image.payload)
        else:
            raise FdtError(f"unknown uImage compression {image.compression}")
        new = image.build(payload)
        UImage(new)  # re-check header and CRCs
        return self.with_rest(data[:len(data) - len(image.rest)], new, image.rest)

    def tplink(self, data):
        payload = data[TPLINK_HEADER_SIZE:]
        new_payload = self.lzma(payload)

        # update the sizes in the header: of the kernel and of everything
        header = bytearray(data[:TPLINK_HEADER_SIZE])
        growth = len(new_payload) - len(payload)
        updated = []
        for pos in range(TPLINK_MD5.stop, TPLINK_HEADER_SIZE, 4):
            value = int.from_bytes(header[pos:pos + 4], "big")
            if value in (len(payload), len(data)):
                header[pos:pos + 4] = u32_cells(value + growth)
                updated.append(value)
        if len(payload) not in updated:
            raise FdtError("no size of the kernel in the TP-Link header")

        new = header + new_payload
        # knowing how to calculate the original checksum, calculate the new one
        for salt in TPLINK_SALTS:
            if tplink_md5(data, salt) == data[TPLINK_MD5]:
                new[TPLINK_MD5] = tplink_md5(new, salt)
                return bytes(new)
        raise FdtError("unknown checksum in the TP-Link header")

    def fit(self, data):
        size = int.from_bytes(data[4:8], "big")
        old, rest = data[:size], data[size:]
        fdt = fdt_parse(old)
        check_roundtrip(fdt)
        image = fit_dtb_node(fdt.root)
        dtb = fit_data(data, image)
        if image.prop("data") is None:
            raise FdtError("FIT kernel with external data is not supported")

        check_fit_hashes(image, dtb)
        new_dtb = self.patch(dtb)
        set_prop(image, "data", new_dtb)
        for node, _, function in fit_hashes(image):
            set_prop(node, "value", function(new_dtb))
        return self.with_rest(old, fdt_build(fdt), rest)

    def lzma(self, data, keep_size=False):
        """LZMA stream; keep_size = fill it with zeros to the original size."""
        raw, rest = lzma_split(data)
        stream = data[:len(data) - len(rest)]
        new_raw = self.raw(raw)
        if keep_size:
            return self.pack(new_raw, stream, len(stream)).ljust(
                len(stream), b"\0") + rest
        limit = len(stream) + split_padding(rest) if rest else None
        return self.with_rest(stream, self.pack(new_raw, stream, limit), rest)

    def raw(self, raw):
        """Uncompressed kernel: with appended DTB, or a loader with the kernel."""
        parts = split_appended_dtb(raw)
        if parts is None:
            return self.loader(raw)
        kernel, dtb, tail = parts
        new_dtb = self.patch(dtb)
        if len(new_dtb) > MAX_DTB_SIZE:
            raise FdtError("DTB larger than the 1 MiB space the kernel reserves")
        return kernel + new_dtb + tail

    def loader(self, data):
        """Program (e.g. lzma-loader) with the kernel inside.

        The program has the size and address of the kernel built in, so these
        must not change. The exception is a kernel with its own uImage header.
        """
        for match in re.finditer(re.escape(OKLI_MAGIC), data):
            pos = match.start()
            if is_uimage(data[pos:]):
                return data[:pos] + self.uimage(data[pos:])

        pos = find_lzma(data)
        if pos is None:
            raise FdtError("no device tree found in the kernel, this kernel "
                           "layout is not supported")
        return data[:pos] + self.lzma(data[pos:], keep_size=True)


class _Found(Exception):
    """Stops patching when the device tree is found."""


def find_dtb(data):
    """Return the device tree of a kernel or a whole image."""
    def found(dtb):
        raise _Found(dtb)

    patcher = KernelPatcher(found, None)
    try:
        try:
            patcher.kernel(data)
        except FdtError:
            # header of the vendor, look for the kernel after it
            pos = find_lzma(data)
            if pos is None:
                raise
            patcher.lzma(data[pos:])
    except _Found as e:
        return e.args[0]
    raise FdtError("no device tree found")


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def read_file(path):
    with open(path, "rb") as f:
        return f.read()


def write_file(path, data):
    with open(path, "wb") as f:
        f.write(data)


def is_plain_dtb(data):
    """True for a .dtb, False for a FIT image, which is a device tree as well."""
    return (data[:4] == FDT_MAGIC_BYTES
            and fdt_parse(data).root.child("images") is None)


def is_tar(data):
    return data[257:262] == b"ustar"


def kernel_from_tar(data):
    """Return the kernel from a sysupgrade.bin for NAND, which is a tar archive."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        for member in tar:
            if member.isfile() and member.name.split("/")[-1] == "kernel":
                return tar.extractfile(member).read()
    raise FdtError("no kernel in the tar archive")


def read_device_tree(path):
    """Read the device tree from any of the supported images."""
    data = read_file(path)
    if is_tar(data):
        data = kernel_from_tar(data)
    if data[:4] == FDT_MAGIC_BYTES:
        if is_plain_dtb(data):
            return fdt_parse(data)
        image = fit_dtb_node(fdt_parse(data).root)
        dtb = fit_data(data, image)
        check_fit_hashes(image, dtb)
        return fdt_parse(dtb)
    return fdt_parse(find_dtb(data))


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

# Flash partitions consist of blocks of at least this size
FLASH_BLOCK = 0x10000


def check_growth(old_size, new_size):
    """Warn if the kernel needs one more flash block than the original one."""
    def blocks(size):
        return (size + FLASH_BLOCK - 1) // FLASH_BLOCK

    if blocks(new_size) > blocks(old_size):
        warn(f"the kernel has grown from {old_size} to {new_size} bytes and takes "
             "more flash blocks; if the device has a kernel partition of a fixed "
             "size (usual on NAND), make sure that it still fits")


def cmd_patch_kernel(args):
    """Patch the device tree in a kernel."""
    data = read_file(args.input)
    patcher = KernelPatcher(
        lambda dtb: patch_dtb_bytes(dtb, args),
        lambda raw, reference, limit: lzma_pack(raw, reference, args.lzma, limit))
    new_data = patcher.kernel(data)
    check_growth(len(data), len(new_data))

    write_file(args.output, new_data)
    info(f"written {args.output} ({len(data)} -> {len(new_data)} bytes)")
    return 0


def cmd_patch_dtb(args):
    """Patch a standalone .dtb file."""
    new_blob = patch_dtb_bytes(read_file(args.input), args)
    write_file(args.output, new_blob)
    info(f"written {args.output}")
    return 0


def gpio_pin(node, name):
    """Return the pin of a GPIO property with one GPIO, None if there is none."""
    # value of a GPIO property: phandle of the controller, pin, flags
    numbers = cells(node.prop(name) or b"")
    return numbers[1] if len(numbers) == 1 + GPIO_CELLS else None


def cmd_verify(args):
    """Check that the image has the I2C bus."""
    fdt = read_device_tree(args.image)

    if args.enable:
        path, node = find_node(fdt, args.enable)
        status = get_status(node)
        if status != "okay":
            info(f"FAIL: {path} is '{status}' in {args.image}")
            return 2
        info(f"OK: {args.image} has {path} enabled")
        return 0

    node = fdt.root.child(args.node)
    if node is None or b"i2c-gpio" not in get_compatible(node):
        info(f"FAIL: no /{args.node} i2c-gpio node in {args.image}")
        return 2
    sda = gpio_pin(node, "sda-gpios")
    scl = gpio_pin(node, "scl-gpios")
    if sda is None or scl is None:
        info(f"FAIL: /{args.node} in {args.image} has no sda-gpios or scl-gpios")
        return 2
    if args.sda not in (None, sda) or args.scl not in (None, scl):
        info(f"FAIL: /{args.node} in {args.image} has SDA=GPIO{sda} SCL=GPIO{scl}, "
             f"expected SDA=GPIO{args.sda} SCL=GPIO{args.scl}")
        return 2
    info(f"OK: {args.image} has /{args.node} (i2c-gpio) SDA=GPIO{sda} SCL=GPIO{scl}")
    return 0


def cmd_list(args):
    """Show GPIO and I2C controllers and used GPIOs."""
    fdt = read_device_tree(args.image)
    model = (fdt.root.prop("model") or b"?").rstrip(b"\0").decode("utf-8", "replace")
    print(f"model: {model}")

    print("\nGPIO controllers:")
    for path, node in gpio_controllers(fdt):
        phandle = get_phandle(node)
        phandle_text = "-" if phandle is None else f"0x{phandle:x}"
        pin_count = get_pin_count(node)
        pins_text = "?" if pin_count is None else pin_count
        print(f"  {path:<40} phandle={phandle_text} ngpios={pins_text} "
              f"status={get_status(node)}")
        if phandle is None:
            continue
        users = sorted(gpio_users(fdt, phandle), key=lambda user: user[2])
        for user_path, name, pin in users:
            print(f"      GPIO{pin:<3} {user_path} {name}")

    print("\nI2C controllers:")
    found = i2c_controllers(fdt)
    for path, node in found:
        compatible = get_compatible(node).split(b"\0")[0].decode("utf-8", "replace")
        print(f"  {path:<40} {compatible:<28} status={get_status(node)}")
    if not found:
        print("  (none)")
    return 0


def format_property(name, value):
    """Format a property like in a .dts file, guessing the type of its value."""
    if value == b"":
        return f"{name};"

    is_text = (value.endswith(b"\0") and b"\0\0" not in value
               and all(byte == 0 or 32 <= byte < 127 for byte in value))
    if is_text:
        texts = value[:-1].decode().split("\0")
        return f"{name} = " + ", ".join(f'"{text}"' for text in texts) + ";"

    if len(value) % 4 == 0:
        numbers = " ".join(f"0x{number:x}" for number in cells(value))
        return f"{name} = <{numbers}>;"

    numbers = " ".join(f"{byte:02x}" for byte in value)
    return f"{name} = [{numbers}];"


def dump_node(node, indent=0):
    """Print a node and everything below it like in a .dts file."""
    tabs = "\t" * indent
    print(f"{tabs}{node.name or '/'} {{")
    for name, value in node.props:
        print(f"{tabs}\t{format_property(name, value)}")
    for child in node.children:
        dump_node(child, indent + 1)
    print(f"{tabs}}};")


def cmd_dump(args):
    """Print the whole device tree."""
    dump_node(read_device_tree(args.image).root)
    return 0


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def add_bus_options(parser):
    """Add the options common to patch-kernel and patch-dtb."""
    parser.add_argument("--sda", type=int, help="SDA GPIO number")
    parser.add_argument("--scl", type=int, help="SCL GPIO number")
    parser.add_argument(
        "--gpio-controller",
        help="GPIO controller node (path or name) when there are several")
    parser.add_argument(
        "--enable", metavar="NODE",
        help="enable an existing I2C controller instead of adding i2c-gpio")
    parser.add_argument(
        "--delay", type=int, default=5,
        help="half clock period in us (default 5, about 100 kHz)")
    parser.add_argument("--node", default="i2c", help="node name (default i2c)")
    parser.add_argument(
        "--jtag-disable", action="store_true",
        help="ath79: turn JTAG off, if the GPIOs are its pins")


def parse_args():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="cmd", required=True)

    command = commands.add_parser("patch-kernel")
    command.add_argument("input")
    command.add_argument("output")
    command.add_argument(
        "--lzma", required=True,
        help="OpenWrt host lzma tool (staging_dir/host/bin/lzma in the ImageBuilder)")
    add_bus_options(command)
    command.set_defaults(func=cmd_patch_kernel)

    command = commands.add_parser("patch-dtb")
    command.add_argument("input")
    command.add_argument("output")
    add_bus_options(command)
    command.set_defaults(func=cmd_patch_dtb)

    command = commands.add_parser("verify")
    command.add_argument("image")
    command.add_argument("--node", default="i2c")
    command.add_argument("--enable", metavar="NODE",
                         help="check this controller is enabled")
    command.add_argument("--sda", type=int, help="expected SDA GPIO number")
    command.add_argument("--scl", type=int, help="expected SCL GPIO number")
    command.set_defaults(func=cmd_verify)

    command = commands.add_parser("list")
    command.add_argument("image")
    command.set_defaults(func=cmd_list)

    command = commands.add_parser("dump")
    command.add_argument("image")
    command.set_defaults(func=cmd_dump)

    return parser.parse_args()


def main():
    args = parse_args()
    try:
        return args.func(args)
    except (FdtError, OSError, lzma.LZMAError, tarfile.TarError,
            zlib.error, EOFError,
            subprocess.CalledProcessError) as e:
        print(f"dtb_i2c: error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
