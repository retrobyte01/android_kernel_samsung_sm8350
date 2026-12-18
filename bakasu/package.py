#!/usr/bin/env python3
"""
Generic, self-validating Android kernel image and recovery-ZIP packager.

Responsibilities:
  1. Validate tool executables, reference images/metadata, and reference vendor_ramdisk.
  2. Collect built kernel modules (.ko), verify all reference vendor_boot modules exist,
     strip debug symbols using the validated llvm-strip, and rebuild vendor_ramdisk cpio.
  3. Maintain consistent module metadata (modules.load, modules.dep, modules.alias,
     modules.softdep, modules.order) using reference order + depmod verification.
  4. Build boot.img and vendor_boot.img with the validated mkbootimg executable and
     verify their resulting headers via unpack_bootimg.
  5. Add AVB hashtree footers with the validated avbtool executable and verify via
     avbtool info_image.
  6. Reuse reference dtbo.img untouched and verify SHA256 equality.
  7. Package recovery-flashable ZIP, verify ZIP CRC and contents, and print final SHA256s.
"""

from __future__ import annotations

import argparse
import datetime
import gzip
import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple


SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent


@dataclass(frozen=True)
class Config:
    workdir: Path
    out_dir: Path
    device: str
    model: str
    arch: str
    ref_image_subdir: str
    boot_header_version: int
    vendor_boot_header_version: int
    os_version: str
    os_patch_level: str
    page_size: int
    base_addr: int
    kernel_offset: int
    ramdisk_offset: int
    tags_offset: int
    dtb_offset: int
    board: str
    partition_size: int
    avb_hash_algorithm: str
    avb_algorithm: str
    cmdline: str
    zip_prefix: str
    installer_banner: str
    llvm_strip: str
    mkbootimg: str
    unpack_bootimg: str
    avbtool: str
    depmod: str
    openssl: str
    lz4: str

    @property
    def ref_dir(self) -> Path:
        return self.workdir / "ref"

    @property
    def ref_ext_dir(self) -> Path:
        return self.ref_dir / "extracted"

    @property
    def ref_boot_unpacked(self) -> Path:
        return self.ref_dir / "boot_unpacked"

    @property
    def ref_vb_unpacked(self) -> Path:
        return self.ref_dir / "vb_unpacked"

    @property
    def dist_dir(self) -> Path:
        return self.workdir / "dist"

    @property
    def work_dir(self) -> Path:
        return self.dist_dir / "work"

    @property
    def kernel_image(self) -> Path:
        return self.out_dir / "arch" / self.arch / "boot" / "Image"


def _int_env(name: str, default: str) -> int:
    return int(os.environ.get(name, default), 0)


def load_config(args: argparse.Namespace) -> Config:
    workdir = Path(args.workdir or os.environ.get("WORKDIR", ROOT / "work")).resolve()
    out_dir = Path(args.out_dir or os.environ.get("OUT_DIR", ROOT / "out")).resolve()
    device = os.environ.get("DEVICE", "r9q2")
    model = os.environ.get("MODEL", "SM-G990B2")

    def resolve_tool(cli_val: Optional[str], env_name: str, fallback_name: str) -> str:
        val = cli_val or os.environ.get(env_name) or shutil.which(fallback_name)
        if not val:
            sys.exit(f"ERROR: Required tool '{fallback_name}' not configured via --{fallback_name.replace('_', '-')} or {env_name}")
        p = Path(val)
        if not (p.is_file() and os.access(p, os.X_OK)):
            sys.exit(f"ERROR: Tool '{fallback_name}' is not executable: {val}")
        return str(p)

    return Config(
        workdir=workdir,
        out_dir=out_dir,
        device=device,
        model=model,
        arch=os.environ.get("ARCH", "arm64"),
        ref_image_subdir=os.environ.get("REF_IMAGE_SUBDIR", "eureka"),
        boot_header_version=_int_env("BOOT_HEADER_VERSION", "3"),
        vendor_boot_header_version=_int_env("VENDOR_BOOT_HEADER_VERSION", "3"),
        os_version=os.environ.get("OS_VERSION", "11.0.0"),
        os_patch_level=os.environ.get("OS_PATCH_LEVEL", "2025-12"),
        page_size=_int_env("PAGE_SIZE", "0x00001000"),
        base_addr=_int_env("BASE_ADDR", "0x00000000"),
        kernel_offset=_int_env("KERNEL_OFFSET", "0x00008000"),
        ramdisk_offset=_int_env("RAMDISK_OFFSET", "0x02000000"),
        tags_offset=_int_env("TAGS_OFFSET", "0x01e00000"),
        dtb_offset=_int_env("DTB_OFFSET", "0x0000000001f00000"),
        board=os.environ.get("BOARD", "SRPVC21A015"),
        partition_size=_int_env("PARTITION_SIZE", "100663296"),
        avb_hash_algorithm=os.environ.get("AVB_HASH_ALGORITHM", "sha256"),
        avb_algorithm=os.environ.get("AVB_ALGORITHM", "SHA256_RSA4096"),
        cmdline=os.environ.get(
            "CMDLINE",
            "console=null androidboot.hardware=qcom androidboot.memcg=1 lpm_levels.sleep_disabled=1 "
            "video=vfb:640x400,bpp=32,memsize=3072000 msm_rtb.filter=0x237 service_locator.enable=1 "
            "androidboot.usbcontroller=a600000.dwc3 swiotlb=2048 loop.max_part=7 cgroup.memory=nokmem,nosocket "
            "firmware_class.path=/vendor/firmware_mnt/image printk.devkmsg=on pcie_ports=compat "
            "cpuinfo.chipname=SM8350 panic=4",
        ),
        zip_prefix=os.environ.get("ZIP_PREFIX", "Kernel"),
        installer_banner=os.environ.get("INSTALLER_BANNER", f"Kernel ({device} / {model})"),
        llvm_strip=resolve_tool(args.llvm_strip, "LLVM_STRIP_BIN", "llvm-strip"),
        mkbootimg=resolve_tool(args.mkbootimg, "MKBOOTIMG_BIN", "mkbootimg"),
        unpack_bootimg=resolve_tool(args.unpack_bootimg, "UNPACK_BOOTIMG_BIN", "unpack_bootimg"),
        avbtool=resolve_tool(args.avbtool, "AVBTOOL_BIN", "avbtool"),
        depmod=resolve_tool(args.depmod, "DEPMOD_BIN", "depmod"),
        openssl=resolve_tool(args.openssl, "OPENSSL_BIN", "openssl"),
        lz4=resolve_tool(args.lz4, "LZ4_BIN", "lz4"),
    )


def run(cmd: Iterable[str], capture: bool = False) -> subprocess.CompletedProcess:
    cmd_list = [str(c) for c in cmd]
    print("+", " ".join(cmd_list), flush=True)
    return subprocess.run(
        cmd_list,
        check=True,
        text=capture,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
    )


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ==============================================================================
# CPIO (newc 070701) & RAMDISK COMPRESSION HELPERS
# ==============================================================================
def detect_and_decompress_ramdisk(raw: bytes, lz4_bin: str) -> Tuple[bytes, str]:
    if raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw), "gzip"
    if raw[:4] in (b"\x02\x21\x4c\x18", b"\x04\x22\x4d\x18"):
        proc = subprocess.run([lz4_bin, "-d", "-c"], input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        return proc.stdout, "lz4"
    if raw[:6] == b"070701":
        return raw, "raw"
    raise ValueError(f"Unsupported vendor_ramdisk compression/magic: {raw[:8].hex()}")


def compress_ramdisk(cpio_data: bytes, fmt: str, lz4_bin: str) -> bytes:
    if fmt == "gzip":
        import io
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as gz:
            gz.write(cpio_data)
        return buf.getvalue()
    if fmt == "lz4":
        proc = subprocess.run([lz4_bin, "-l", "-9", "-c"], input=cpio_data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        return proc.stdout
    if fmt == "raw":
        return cpio_data
    raise ValueError(f"Unsupported ramdisk format: {fmt}")


def cpio_entries(data: bytes):
    off = 0
    total = len(data)
    while off < total:
        if data[off:off + 6] != b"070701":
            raise ValueError(f"Invalid newc cpio magic at offset {off}: {data[off:off + 6]!r}")
        hdr = data[off:off + 110]
        if len(hdr) < 110:
            raise ValueError(f"Truncated cpio header at offset {off}")
        fields = [int(hdr[6 + 8 * i:14 + 8 * i], 16) for i in range(13)]
        filesize = fields[6]
        namesize = fields[11]
        name_end = off + 110 + namesize
        rawname = data[off + 110:name_end]
        name = rawname[:-1].decode("utf-8", errors="surrogateescape")
        data_off = (name_end + 3) & ~3
        data_end = data_off + filesize
        if data_end > total:
            raise ValueError(f"Truncated cpio payload for '{name}' at offset {off}")
        body = data[data_off:data_end]
        off = (data_end + 3) & ~3
        yield name, hdr, rawname, body
        if name == "TRAILER!!!":
            return
    raise ValueError("Missing TRAILER!!! in cpio archive")


def pad4(b: bytes) -> bytes:
    return b + b"\0" * ((-len(b)) % 4)


def cpio_rebuild(data: bytes, replacements: Dict[str, bytes]) -> bytes:
    pending = dict(replacements)
    out = bytearray()
    for name, hdr, rawname, body in cpio_entries(data):
        if name in pending:
            body = pending.pop(name)
            hdr = hdr[:54] + (b"%08X" % len(body)) + hdr[62:]
        out += pad4(hdr + rawname)
        out += pad4(body)
    if pending:
        raise ValueError(f"Unreplaced cpio entries: {sorted(pending)}")
    out += b"\0" * ((-len(out)) % 512)
    return bytes(out)


# ==============================================================================
# BOOT / VENDOR_BOOT / AVB METADATA PARSING & VALIDATION
# ==============================================================================
def parse_unpack_info(text: str) -> Dict[str, str]:
    info: Dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        info[k.strip().lower()] = v.strip()
    return info


def get_unpack_info(unpack_bootimg_bin: str, image_path: Path, tmp_out: Path) -> Dict[str, str]:
    shutil.rmtree(tmp_out, ignore_errors=True)
    tmp_out.mkdir(parents=True, exist_ok=True)
    proc = run([unpack_bootimg_bin, "--boot_img", str(image_path), "--out", str(tmp_out)], capture=True)
    return parse_unpack_info(proc.stdout)


def _assert_int_match(info: Dict[str, str], keys: Iterable[str], expected: int, label: str, required: bool = False) -> None:
    for key in keys:
        if key in info:
            actual = int(info[key], 0)
            if actual != expected:
                raise ValueError(f"{label} mismatch ({key}): expected {hex(expected)} ({expected}), got {hex(actual)} ({actual})")
            return
    if required:
        raise ValueError(f"Missing expected '{label}' field in unpack_bootimg output (checked {list(keys)})")


def _assert_str_match(info: Dict[str, str], keys: Iterable[str], expected: str, label: str, required: bool = False) -> None:
    for key in keys:
        if key in info:
            actual = info[key]
            if actual != expected:
                raise ValueError(f"{label} mismatch ({key}): expected '{expected}', got '{actual}'")
            return
    if required:
        raise ValueError(f"Missing expected '{label}' field in unpack_bootimg output (checked {list(keys)})")


def validate_boot_metadata(info: Dict[str, str], cfg: Config, check_cmdline: bool = False) -> None:
    _assert_int_match(info, ["boot image header version", "header version"], cfg.boot_header_version, "boot header version", required=True)
    _assert_str_match(info, ["os version"], cfg.os_version, "boot os_version", required=False)
    _assert_str_match(info, ["os patch level"], cfg.os_patch_level, "boot os_patch_level", required=False)
    if check_cmdline:
        _assert_str_match(info, ["command line args", "cmdline"], cfg.cmdline, "boot cmdline", required=True)


def validate_vendor_boot_metadata(info: Dict[str, str], cfg: Config, expected_dtb_size: int) -> None:
    _assert_int_match(info, ["vendor boot image header version", "header version"], cfg.vendor_boot_header_version, "vendor_boot header version", required=True)
    _assert_int_match(info, ["page size"], cfg.page_size, "vendor_boot page size", required=True)
    _assert_int_match(info, ["kernel load address"], cfg.base_addr + cfg.kernel_offset, "vendor_boot kernel load address", required=False)
    _assert_int_match(info, ["ramdisk load address"], cfg.base_addr + cfg.ramdisk_offset, "vendor_boot ramdisk load address", required=False)
    _assert_int_match(info, ["dtb load address"], cfg.base_addr + cfg.dtb_offset, "vendor_boot dtb load address", required=False)
    _assert_int_match(info, ["dtb size"], expected_dtb_size, "vendor_boot dtb size", required=True)
    _assert_str_match(info, ["product name", "board"], cfg.board, "vendor_boot board", required=False)


def verify_avb_image(cfg: Config, image_path: Path, part_name: str, require_footer: bool = True) -> None:
    proc = run([cfg.avbtool, "info_image", "--image", str(image_path)], capture=True)
    out = proc.stdout
    m_size = re.search(r"Image size:\s+(\d+)\s+bytes", out)
    if not m_size:
        raise ValueError(f"avbtool info_image did not report Image size for {image_path}")
    actual_size = int(m_size.group(1))
    if actual_size != cfg.partition_size:
        raise ValueError(f"AVB image size mismatch for {part_name}: expected {cfg.partition_size}, got {actual_size}")

    if require_footer:
        m_alg = re.search(r"Algorithm:\s+(\S+)", out)
        if not m_alg or m_alg.group(1) != cfg.avb_algorithm:
            raise ValueError(f"AVB algorithm mismatch for {part_name}: expected {cfg.avb_algorithm}, got {m_alg.group(1) if m_alg else 'none'}")
        m_hash = re.search(r"Hash Algorithm:\s+(\S+)", out)
        if not m_hash or m_hash.group(1) != cfg.avb_hash_algorithm:
            raise ValueError(f"AVB hash algorithm mismatch for {part_name}: expected {cfg.avb_hash_algorithm}, got {m_hash.group(1) if m_hash else 'none'}")
        m_part = re.search(r"Partition Name:\s+(\S+)", out)
        if not m_part or m_part.group(1) != part_name:
            raise ValueError(f"AVB partition name mismatch for {part_name}: expected {part_name}, got {m_part.group(1) if m_part else 'none'}")


# ==============================================================================
# MODULE METADATA CONSISTENCY HELPERS
# ==============================================================================
def build_filtered_module_list(ref_bytes: bytes, shipped_basenames: Set[str]) -> Tuple[bytes, List[str]]:
    """
    Algorithm:
      reference list -> filter to shipped/rebuilt modules -> preserve reference order
      -> append any additional shipped rebuilt modules -> deduplicate.
    If the resulting ordered module list matches the reference list exactly, return
    the reference bytes unchanged.
    """
    ref_text = ref_bytes.decode("utf-8", errors="strict")
    ref_entries: List[str] = []
    filtered: List[str] = []
    seen_basenames: Set[str] = set()

    for raw_line in ref_text.splitlines():
        entry = raw_line.strip()
        if not entry or entry.startswith("#"):
            continue
        ref_entries.append(entry)
        base = os.path.basename(entry)
        if base in shipped_basenames and base not in seen_basenames:
            filtered.append(entry)
            seen_basenames.add(base)

    # Preserve prefix style of reference entries if any extra shipped modules exist
    sample_prefix = ""
    if filtered and "/" in filtered[0]:
        sample_prefix = filtered[0].rsplit("/", 1)[0] + "/"

    for base in sorted(shipped_basenames - seen_basenames):
        filtered.append(f"{sample_prefix}{base}")
        seen_basenames.add(base)

    if filtered == ref_entries:
        return ref_bytes, filtered

    out_text = ("\n".join(filtered) + "\n") if filtered else ""
    return out_text.encode("utf-8"), filtered


def detect_depmod_path_prefix(ref_dep_bytes: bytes, kver: str) -> str:
    for line in ref_dep_bytes.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        target = line.split(":", 1)[0].strip()
        if target.startswith(f"/lib/modules/{kver}/"):
            return f"/lib/modules/{kver}/"
        if target.startswith(f"lib/modules/{kver}/"):
            return f"lib/modules/{kver}/"
        if target.startswith("/lib/modules/"):
            return "/lib/modules/"
        if target.startswith("lib/modules/"):
            return "lib/modules/"
        return ""
    return ""


def rewrite_dep_paths(dep_bytes: bytes, prefix: str, shipped_basenames: Set[str]) -> bytes:
    lines_out: List[str] = []
    for raw_line in dep_bytes.decode("utf-8", errors="utf-8").splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        lhs, rhs = line.split(":", 1)
        lhs_base = os.path.basename(lhs.strip())
        if lhs_base not in shipped_basenames:
            raise ValueError(f"depmod generated entry for unshipped module: {lhs_base}")
        deps = []
        for dep in rhs.strip().split():
            dep_base = os.path.basename(dep)
            if dep_base not in shipped_basenames:
                raise ValueError(f"Module '{lhs_base}' depends on unshipped module '{dep_base}'")
            deps.append(f"{prefix}{dep_base}")
        rhs_str = (" " + " ".join(deps)) if deps else ""
        lines_out.append(f"{prefix}{lhs_base}:{rhs_str}")
    return ("\n".join(lines_out) + ("\n" if lines_out else "")).encode("utf-8")


def parse_dep_map(dep_bytes: bytes) -> Dict[str, List[str]]:
    dep_map: Dict[str, List[str]] = {}
    for line in dep_bytes.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        lhs, rhs = line.split(":", 1)
        lhs_base = os.path.basename(lhs.strip())
        deps = [os.path.basename(d) for d in rhs.strip().split()]
        dep_map[lhs_base] = deps
    return dep_map


def validate_alias_or_softdep_modules(meta_bytes: bytes, shipped_basenames: Set[str], filename: str) -> None:
    for line in meta_bytes.decode("utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if parts[0] == "alias" and len(parts) >= 3:
            mod_ref = parts[-1]
            # modprobe uses normalized module names (hyphens -> underscores, without .ko)
            norm_shipped = {os.path.splitext(b)[0].replace("-", "_") for b in shipped_basenames}
            if mod_ref.replace("-", "_") not in norm_shipped:
                raise ValueError(f"{filename} references unshipped module '{mod_ref}'")


def regenerate_and_reconcile_metadata(
    cfg: Config,
    cpio_raw: bytes,
    staged_kos: Dict[str, Path],
    replacements: Dict[str, bytes],
) -> None:
    """
    Reconcile modules.load, modules.order, modules.dep, modules.alias, modules.softdep
    in the vendor ramdisk so newly rebuilt .ko files are never paired with stale metadata.
    """
    entries_by_name = {name: body for name, _, _, body in cpio_entries(cpio_raw)}
    shipped_basenames = set(staged_kos.keys())

    # Determine kernel release from built kernel if available
    krel_file = cfg.out_dir / "include" / "config" / "kernel.release"
    kver = krel_file.read_text(encoding="utf-8").strip() if krel_file.is_file() else "0.0.0"

    # Find module metadata entries inside vendor ramdisk
    meta_paths: Dict[str, str] = {}
    for meta_name in ("modules.load", "modules.order", "modules.dep", "modules.alias", "modules.softdep"):
        matches = [n for n in entries_by_name if n.startswith("lib/modules/") and os.path.basename(n) == meta_name]
        if len(matches) > 1:
            raise ValueError(f"Multiple {meta_name} entries found in vendor_ramdisk: {matches}")
        if matches:
            meta_paths[meta_name] = matches[0]

    # 1) modules.load & modules.order: reference order filtered to shipped modules + append + dedup
    for list_key in ("modules.load", "modules.order"):
        if list_key in meta_paths:
            cpio_key = meta_paths[list_key]
            new_bytes, filtered = build_filtered_module_list(entries_by_name[cpio_key], shipped_basenames)
            if new_bytes != entries_by_name[cpio_key]:
                print(f"Updating {cpio_key} ({len(filtered)} entries)")
                replacements[cpio_key] = new_bytes
            else:
                print(f"Preserving {cpio_key} byte-for-byte ({len(filtered)} entries)")

    # 2) Run depmod in an isolated staging tree containing ONLY the packaged stripped .ko files
    depmod_root = cfg.work_dir / "depmod_stage"
    depmod_moddir = depmod_root / "lib" / "modules" / kver
    shutil.rmtree(depmod_root, ignore_errors=True)
    depmod_moddir.mkdir(parents=True, exist_ok=True)
    for base, ko_path in staged_kos.items():
        shutil.copy2(ko_path, depmod_moddir / base)
    if "modules.order" in meta_paths:
        ord_key = meta_paths["modules.order"]
        ord_bytes = replacements.get(ord_key, entries_by_name[ord_key])
        (depmod_moddir / "modules.order").write_bytes(ord_bytes)

    run([cfg.depmod, "-a", "-b", str(depmod_root), kver])

    # 3) Reconcile modules.dep
    gen_dep_file = depmod_moddir / "modules.dep"
    if not gen_dep_file.is_file():
        raise ValueError("depmod did not generate modules.dep")
    gen_dep_raw = gen_dep_file.read_bytes()

    if "modules.dep" in meta_paths:
        dep_key = meta_paths["modules.dep"]
        ref_dep_bytes = entries_by_name[dep_key]
        prefix = detect_depmod_path_prefix(ref_dep_bytes, kver)
        fresh_dep_bytes = rewrite_dep_paths(gen_dep_raw, prefix, shipped_basenames)

        if parse_dep_map(fresh_dep_bytes) == parse_dep_map(ref_dep_bytes):
            print(f"Validated {dep_key}: dependency graph matches rebuilt modules exactly")
        else:
            print(f"Updating {dep_key} from rebuilt module dependencies")
            replacements[dep_key] = fresh_dep_bytes

    # 4) Reconcile modules.alias and modules.softdep
    for meta_key in ("modules.alias", "modules.softdep"):
        gen_file = depmod_moddir / meta_key
        if meta_key in meta_paths and gen_file.is_file():
            cpio_key = meta_paths[meta_key]
            ref_bytes = entries_by_name[cpio_key]
            gen_bytes = gen_file.read_bytes()
            validate_alias_or_softdep_modules(gen_bytes, shipped_basenames, meta_key)
            if ref_bytes == gen_bytes:
                print(f"Preserving {cpio_key} byte-for-byte")
            else:
                # Compare non-comment lines so harmless depmod header comment differences don't churn unnecessarily
                ref_lines = [l for l in ref_bytes.decode("utf-8", errors="replace").splitlines() if l.strip() and not l.startswith("#")]
                gen_lines = [l for l in gen_bytes.decode("utf-8", errors="replace").splitlines() if l.strip() and not l.startswith("#")]
                if sorted(ref_lines) == sorted(gen_lines):
                    print(f"Validated {cpio_key}: entries match rebuilt modules")
                else:
                    print(f"Updating {cpio_key} from rebuilt modules")
                    replacements[cpio_key] = gen_bytes


# ==============================================================================
# PREFLIGHT & MAIN PACKAGING
# ==============================================================================
def run_preflight(cfg: Config) -> None:
    ref_boot_img = cfg.ref_ext_dir / cfg.ref_image_subdir / "boot.img"
    ref_vb_img = cfg.ref_ext_dir / cfg.ref_image_subdir / "vendor_boot.img"
    ref_dtbo_img = cfg.ref_ext_dir / cfg.ref_image_subdir / "dtbo.img"
    ref_ub = cfg.ref_ext_dir / "META-INF" / "com" / "google" / "android" / "update-binary"
    ref_boot_ramdisk = cfg.ref_boot_unpacked / "ramdisk"
    ref_vb_ramdisk = cfg.ref_vb_unpacked / "vendor_ramdisk"
    ref_vb_dtb = cfg.ref_vb_unpacked / "dtb"

    required_files = [
        ref_boot_img, ref_vb_img, ref_dtbo_img, ref_ub,
        ref_boot_ramdisk, ref_vb_ramdisk, ref_vb_dtb,
    ]
    for path in required_files:
        if not (path.is_file() and path.stat().st_size > 0):
            sys.exit(f"ERROR: Required reference file missing or empty: {path}")

    # Validate reference boot.img & vendor_boot.img headers + AVB partition sizes
    boot_info_file = cfg.ref_boot_unpacked / "unpack_info.txt"
    boot_info = parse_unpack_info(boot_info_file.read_text(encoding="utf-8")) if boot_info_file.is_file() else \
        get_unpack_info(cfg.unpack_bootimg, ref_boot_img, cfg.workdir / ".tmp" / "preflight_boot")
    validate_boot_metadata(boot_info, cfg, check_cmdline=False)

    vb_info_file = cfg.ref_vb_unpacked / "unpack_info.txt"
    vb_info = parse_unpack_info(vb_info_file.read_text(encoding="utf-8")) if vb_info_file.is_file() else \
        get_unpack_info(cfg.unpack_bootimg, ref_vb_img, cfg.workdir / ".tmp" / "preflight_vb")
    validate_vendor_boot_metadata(vb_info, cfg, expected_dtb_size=ref_vb_dtb.stat().st_size)

    verify_avb_image(cfg, ref_boot_img, "boot", require_footer=False)
    verify_avb_image(cfg, ref_vb_img, "vendor_boot", require_footer=False)

    # Validate reference vendor_ramdisk can be decompressed, parsed as cpio, and has modules
    vr_cpio, vr_fmt = detect_and_decompress_ramdisk(ref_vb_ramdisk.read_bytes(), cfg.lz4)
    ref_kos = [name for name, *_ in cpio_entries(vr_cpio) if name.startswith("lib/modules/") and name.endswith(".ko")]
    if not ref_kos:
        sys.exit("ERROR: Reference vendor_ramdisk contains 0 kernel modules under lib/modules/")

    print(f"Preflight OK: vendor_ramdisk format={vr_fmt}, reference modules={len(ref_kos)}, dtb_size={ref_vb_dtb.stat().st_size}")


def collect_built_modules(out_dir: Path) -> Dict[str, Path]:
    built: Dict[str, Path] = {}
    for root, _, files in os.walk(out_dir):
        for fn in files:
            if not fn.endswith(".ko"):
                continue
            full = Path(root) / fn
            if fn in built and not os.path.samefile(built[fn], full):
                sys.exit(f"ERROR: Duplicate built module basename '{fn}': {built[fn]} vs {full}")
            built[fn] = full
    return built


def build_installer_script(cfg: Config, ref_ub_path: Path) -> bytes:
    ub_text = ref_ub_path.read_text(encoding="utf-8", errors="surrogateescape")
    ub_text = re.sub(
        r'ui_print\s+"Eureka Kernel[^"]*"',
        f'ui_print "{cfg.installer_banner}"',
        ub_text,
        count=1,
    )
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ub_text = re.sub(
        r'ui_print\s+"Build date:[^"]*"',
        f'ui_print "Build date: {now_str} (unofficial)"',
        ub_text,
        count=1,
    )
    return ub_text.encode("utf-8", errors="surrogateescape")


def validate_final_artifacts(
    cfg: Config,
    ref_dtbo: Path,
    zip_path: Path,
    final_files: Dict[str, Path],
) -> None:
    for label, path in final_files.items():
        if not (path.is_file() and path.stat().st_size > 0):
            sys.exit(f"ERROR: Final artifact '{label}' missing or empty: {path}")

    ref_dtbo_sha = sha256_file(ref_dtbo)
    dist_dtbo_sha = sha256_file(final_files["dtbo.img"])
    if dist_dtbo_sha != ref_dtbo_sha:
        sys.exit(f"ERROR: Packaged dtbo.img SHA256 ({dist_dtbo_sha}) != reference SHA256 ({ref_dtbo_sha})")

    required_zip_entries = [
        "META-INF/com/google/android/update-binary",
        "META-INF/com/google/android/updater-script",
        f"{cfg.ref_image_subdir}/boot.img",
        f"{cfg.ref_image_subdir}/vendor_boot.img",
        f"{cfg.ref_image_subdir}/dtbo.img",
    ]
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad_entry = zf.testzip()
        if bad_entry is not None:
            sys.exit(f"ERROR: ZIP CRC check failed at entry: {bad_entry}")
        infos = {zi.filename: zi for zi in zf.infolist()}
        for entry in required_zip_entries:
            if entry not in infos:
                sys.exit(f"ERROR: Required entry missing from ZIP: {entry}")
            if infos[entry].file_size <= 0:
                sys.exit(f"ERROR: Required entry in ZIP is empty: {entry}")
        zip_dtbo_sha = sha256_bytes(zf.read(f"{cfg.ref_image_subdir}/dtbo.img"))
        if zip_dtbo_sha != ref_dtbo_sha:
            sys.exit(f"ERROR: Zipped dtbo.img SHA256 ({zip_dtbo_sha}) != reference SHA256 ({ref_dtbo_sha})")


def package(cfg: Config) -> None:
    run_preflight(cfg)

    if not (cfg.kernel_image.is_file() and cfg.kernel_image.stat().st_size > 0):
        sys.exit(f"ERROR: Kernel Image not found or empty: {cfg.kernel_image}")

    shutil.rmtree(cfg.dist_dir, ignore_errors=True)
    cfg.work_dir.mkdir(parents=True, exist_ok=True)

    # 1) Collect built modules & audit against reference vendor_boot modules
    built = collect_built_modules(cfg.out_dir)
    ref_vr_path = cfg.ref_vb_unpacked / "vendor_ramdisk"
    vr_cpio, vr_fmt = detect_and_decompress_ramdisk(ref_vr_path.read_bytes(), cfg.lz4)

    ref_ko_entries = [name for name, *_ in cpio_entries(vr_cpio) if name.startswith("lib/modules/") and name.endswith(".ko")]
    ref_ko_basenames = {os.path.basename(n) for n in ref_ko_entries}
    extra_built = sorted(set(built.keys()) - ref_ko_basenames)
    missing_from_build = sorted(ref_ko_basenames - set(built.keys()))

    print(f"Built modules: {len(built)}")
    print(f"Reference vendor_boot modules: {len(ref_ko_entries)}")
    print(f"Built but not in reference vendor_boot: {len(extra_built)}")
    if missing_from_build:
        sys.exit(f"ERROR: Reference vendor_boot modules missing from build ({len(missing_from_build)}): {missing_from_build}")

    # 2) Strip and replace every reference vendor_ramdisk module
    mod_stage = cfg.work_dir / "stripped_modules"
    mod_stage.mkdir(parents=True, exist_ok=True)
    staged_kos: Dict[str, Path] = {}
    replacements: Dict[str, bytes] = {}

    for cpio_name in ref_ko_entries:
        base = os.path.basename(cpio_name)
        tmp_ko = mod_stage / base
        shutil.copy2(built[base], tmp_ko)
        run([cfg.llvm_strip, "--strip-debug", str(tmp_ko)])
        staged_kos[base] = tmp_ko
        replacements[cpio_name] = tmp_ko.read_bytes()

    # 3) Reconcile module metadata consistently with packaged modules
    regenerate_and_reconcile_metadata(cfg, vr_cpio, staged_kos, replacements)

    # 4) Rebuild & compress vendor_ramdisk
    new_vr_cpio = cpio_rebuild(vr_cpio, replacements)
    new_vr_bytes = compress_ramdisk(new_vr_cpio, vr_fmt, cfg.lz4)
    out_vr = cfg.work_dir / "vendor_ramdisk"
    out_vr.write_bytes(new_vr_bytes)

    # 5) Create boot.img & vendor_boot.img using explicit validated mkbootimg
    out_boot = cfg.work_dir / "boot.img"
    out_vb = cfg.work_dir / "vendor_boot.img"
    ref_boot_ramdisk = cfg.ref_boot_unpacked / "ramdisk"
    ref_dtb = cfg.ref_vb_unpacked / "dtb"

    run([
        cfg.mkbootimg,
        "--header_version", str(cfg.boot_header_version),
        "--os_version", cfg.os_version,
        "--os_patch_level", cfg.os_patch_level,
        "--kernel", str(cfg.kernel_image),
        "--ramdisk", str(ref_boot_ramdisk),
        "--cmdline", cfg.cmdline,
        "--output", str(out_boot),
    ])

    run([
        cfg.mkbootimg,
        "--header_version", str(cfg.vendor_boot_header_version),
        "--pagesize", hex(cfg.page_size),
        "--base", hex(cfg.base_addr),
        "--kernel_offset", hex(cfg.kernel_offset),
        "--ramdisk_offset", hex(cfg.ramdisk_offset),
        "--tags_offset", hex(cfg.tags_offset),
        "--dtb_offset", hex(cfg.dtb_offset),
        "--vendor_cmdline", cfg.cmdline,
        "--board", cfg.board,
        "--dtb", str(ref_dtb),
        "--vendor_ramdisk", str(out_vr),
        "--vendor_boot", str(out_vb),
    ])

    # Validate generated image headers before AVB signing
    gen_boot_info = get_unpack_info(cfg.unpack_bootimg, out_boot, cfg.work_dir / "verify_boot")
    validate_boot_metadata(gen_boot_info, cfg, check_cmdline=True)
    gen_vb_info = get_unpack_info(cfg.unpack_bootimg, out_vb, cfg.work_dir / "verify_vb")
    validate_vendor_boot_metadata(gen_vb_info, cfg, expected_dtb_size=ref_dtb.stat().st_size)

    # 6) Add & verify AVB hashtree footers
    avb_key = cfg.workdir / "avb_rsa4096.pem"
    if not avb_key.is_file():
        run([cfg.openssl, "genrsa", "-out", str(avb_key), "4096"])

    for part_name, img_path in (("boot", out_boot), ("vendor_boot", out_vb)):
        run([
            cfg.avbtool, "add_hashtree_footer",
            "--image", str(img_path),
            "--partition_size", str(cfg.partition_size),
            "--partition_name", part_name,
            "--hash_algorithm", cfg.avb_hash_algorithm,
            "--algorithm", cfg.avb_algorithm,
            "--key", str(avb_key),
            "--do_not_generate_fec",
        ])
        verify_avb_image(cfg, img_path, part_name, require_footer=True)

    # 7) Copy final standalone images to dist/ and build recovery ZIP
    ref_dtbo = cfg.ref_ext_dir / cfg.ref_image_subdir / "dtbo.img"
    ref_ub = cfg.ref_ext_dir / "META-INF" / "com" / "google" / "android" / "update-binary"
    ref_us = cfg.ref_ext_dir / "META-INF" / "com" / "google" / "android" / "updater-script"

    dist_image = cfg.dist_dir / "Image"
    dist_boot = cfg.dist_dir / "boot.img"
    dist_vb = cfg.dist_dir / "vendor_boot.img"
    dist_dtbo = cfg.dist_dir / "dtbo.img"

    shutil.copy2(cfg.kernel_image, dist_image)
    shutil.copy2(out_boot, dist_boot)
    shutil.copy2(out_vb, dist_vb)
    shutil.copy2(ref_dtbo, dist_dtbo)

    date_str = datetime.date.today().strftime("%Y%m%d")
    zip_path = cfg.dist_dir / f"{cfg.zip_prefix}_{cfg.device}_{date_str}.zip"

    ub_bytes = build_installer_script(cfg, ref_ub)
    us_bytes = ref_us.read_bytes() if (ref_us.is_file() and ref_us.stat().st_size > 0) else \
        b"# Dummy file; update-binary is a shell script.\n"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zi_ub = zipfile.ZipInfo("META-INF/com/google/android/update-binary")
        zi_ub.compress_type = zipfile.ZIP_DEFLATED
        zi_ub.external_attr = 0o100755 << 16
        zf.writestr(zi_ub, ub_bytes)

        zi_us = zipfile.ZipInfo("META-INF/com/google/android/updater-script")
        zi_us.compress_type = zipfile.ZIP_DEFLATED
        zi_us.external_attr = 0o100644 << 16
        zf.writestr(zi_us, us_bytes)

        zf.write(dist_boot, f"{cfg.ref_image_subdir}/boot.img")
        zf.write(dist_vb, f"{cfg.ref_image_subdir}/vendor_boot.img")
        zf.write(dist_dtbo, f"{cfg.ref_image_subdir}/dtbo.img")

    # 8) Final artifact validation & summary
    final_files = {
        "Image": dist_image,
        "boot.img": dist_boot,
        "vendor_boot.img": dist_vb,
        "dtbo.img": dist_dtbo,
        "ZIP": zip_path,
    }
    validate_final_artifacts(cfg, ref_dtbo, zip_path, final_files)

    print("\nBuild successful\n")
    print(f"Kernel Image:\n  {dist_image} ({dist_image.stat().st_size} bytes)\n")
    print(f"boot.img:\n  {dist_boot} ({dist_boot.stat().st_size} bytes)\n")
    print(f"vendor_boot.img:\n  {dist_vb} ({dist_vb.stat().st_size} bytes)\n")
    print(f"dtbo.img:\n  {dist_dtbo} ({dist_dtbo.stat().st_size} bytes)\n")
    print(f"ZIP:\n  {zip_path} ({zip_path.stat().st_size} bytes)\n")
    print("SHA256:")
    for label, path in final_files.items():
        print(f"  {sha256_file(path)}  {path.name} ({label})")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Package Android kernel images and recovery ZIP.")
    p.add_argument("--preflight", action="store_true", help="Validate tools, reference images, and ramdisk without building packages")
    p.add_argument("--workdir", help="Override WORKDIR")
    p.add_argument("--out-dir", help="Override OUT_DIR")
    p.add_argument("--llvm-strip", help="Explicit path to llvm-strip")
    p.add_argument("--mkbootimg", help="Explicit path to mkbootimg")
    p.add_argument("--unpack-bootimg", help="Explicit path to unpack_bootimg")
    p.add_argument("--avbtool", help="Explicit path to avbtool")
    p.add_argument("--depmod", help="Explicit path to depmod")
    p.add_argument("--openssl", help="Explicit path to openssl")
    p.add_argument("--lz4", help="Explicit path to lz4")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    cfg = load_config(args)
    if args.preflight:
        run_preflight(cfg)
    else:
        package(cfg)


if __name__ == "__main__":
    main()
