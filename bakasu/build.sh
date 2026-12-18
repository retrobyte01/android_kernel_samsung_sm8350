#!/usr/bin/env bash
# Generic, self-checking Android kernel build and image packaging orchestrator.
# Default target configuration below is set for Samsung Galaxy S21 FE Snapdragon
# (SM-G990B2 / r9q2 / openx2 / Qualcomm SM8350).
#
# Usage:
#   ./bakasu/build.sh [-jN] [--jobs N] [--clean] [--package-only] [-h|--help]
#
# Overridable environment variables:
#   WORKDIR, OUT_DIR, DEFCONFIG, CONFIG_FRAGMENTS, REQUIRED_CONFIGS,
#   REQUIRED_SUBMODULES, UNSHALLOW_SUBMODULES, SKIP_APT_INSTALL=1

set -euo pipefail

# ==============================================================================
# 1. PATH RESOLUTION (CWD-INDEPENDENT)
# ==============================================================================
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PACKAGE_SCRIPT="$SCRIPT_DIR/package.py"

WORKDIR="${WORKDIR:-$ROOT/work}"
OUT_DIR="${OUT_DIR:-$ROOT/out}"

# ==============================================================================
# 2. DEVICE & BUILD CONFIGURATION (EDIT HERE FOR OTHER TARGETS)
# ==============================================================================
DEVICE="${DEVICE:-r9q2}"
MODEL="${MODEL:-SM-G990B2}"
VARIANT="${VARIANT:-openx2}"
ARCH="${ARCH:-arm64}"

DEFCONFIG="${DEFCONFIG:-eureka/r9q_eur_openx2_defconfig}"
# Space-separated optional kconfig fragments relative to $ROOT (or absolute):
CONFIG_FRAGMENTS="${CONFIG_FRAGMENTS:-}"
# Space-separated kconfig entries that must be present after olddefconfig:
REQUIRED_CONFIGS="${REQUIRED_CONFIGS:-CONFIG_MODULES=y CONFIG_KSU=y CONFIG_KSU_SUSFS=y}"
# Space-separated optional git submodules to initialize (non-recursive):
REQUIRED_SUBMODULES="${REQUIRED_SUBMODULES:-}"
# Space-separated submodules requiring full git history (unshallow):
UNSHALLOW_SUBMODULES="${UNSHALLOW_SUBMODULES:-}"

CROSS_COMPILE="${CROSS_COMPILE:-aarch64-linux-gnu-}"
CLANG_TRIPLE="${CLANG_TRIPLE:-aarch64-linux-gnu-}"
TARGET_TRIPLE="${TARGET_TRIPLE:-aarch64-linux-gnu}"
DTC_EXT="${DTC_EXT:-}"

# Toolchain & Reference URLs
CLANG_URL="${CLANG_URL:-https://android.googlesource.com/platform/prebuilts/clang/host/linux-x86/+archive/refs/heads/main/clang-r530567.tar.gz}"
REFERENCE_ZIP_URL="${REFERENCE_ZIP_URL:-https://github.com/saadelasfur/eureka_releases/releases/download/20251229/Eureka_Vanilla_20251229_r9q2.zip}"
AVBTOOL_URL="${AVBTOOL_URL:-https://android.googlesource.com/platform/external/avb/+archive/refs/heads/main.tar.gz}"
MKBOOTIMG_ARCHIVE_URL="${MKBOOTIMG_ARCHIVE_URL:-https://android.googlesource.com/platform/system/tools/mkbootimg/+archive/refs/heads/main.tar.gz}"

# Reference Archive & Image Metadata
REF_IMAGE_SUBDIR="${REF_IMAGE_SUBDIR:-eureka}"
BOOT_HEADER_VERSION="${BOOT_HEADER_VERSION:-3}"
VENDOR_BOOT_HEADER_VERSION="${VENDOR_BOOT_HEADER_VERSION:-3}"
OS_VERSION="${OS_VERSION:-11.0.0}"
OS_PATCH_LEVEL="${OS_PATCH_LEVEL:-2025-12}"
PAGE_SIZE="${PAGE_SIZE:-0x00001000}"
BASE_ADDR="${BASE_ADDR:-0x00000000}"
KERNEL_OFFSET="${KERNEL_OFFSET:-0x00008000}"
RAMDISK_OFFSET="${RAMDISK_OFFSET:-0x02000000}"
TAGS_OFFSET="${TAGS_OFFSET:-0x01e00000}"
DTB_OFFSET="${DTB_OFFSET:-0x0000000001f00000}"
BOARD="${BOARD:-SRPVC21A015}"
PARTITION_SIZE="${PARTITION_SIZE:-100663296}"
AVB_HASH_ALGORITHM="${AVB_HASH_ALGORITHM:-sha256}"
AVB_ALGORITHM="${AVB_ALGORITHM:-SHA256_RSA4096}"

CMDLINE="${CMDLINE:-console=null androidboot.hardware=qcom androidboot.memcg=1 lpm_levels.sleep_disabled=1 video=vfb:640x400,bpp=32,memsize=3072000 msm_rtb.filter=0x237 service_locator.enable=1 androidboot.usbcontroller=a600000.dwc3 swiotlb=2048 loop.max_part=7 cgroup.memory=nokmem,nosocket firmware_class.path=/vendor/firmware_mnt/image printk.devkmsg=on pcie_ports=compat cpuinfo.chipname=SM8350 panic=4}"

# Output Naming & Preflight Thresholds
ZIP_PREFIX="${ZIP_PREFIX:-Kernel}"
INSTALLER_BANNER="${INSTALLER_BANNER:-Kernel ($DEVICE / $MODEL)}"
MIN_OUT_FREE_MB="${MIN_OUT_FREE_MB:-4096}"
MIN_WORK_FREE_MB="${MIN_WORK_FREE_MB:-2048}"
SKIP_APT_INSTALL="${SKIP_APT_INSTALL:-0}"

# ==============================================================================
# 3. LOGGING & CLI PARSING
# ==============================================================================
log()  { printf '[build] %s\n' "$*"; }
warn() { printf '[build][WARN] %s\n' "$*" >&2; }
die()  { printf '[build][ERROR] %s\n' "$*" >&2; exit 1; }

usage() {
    cat <<EOF
Usage: $(basename "$0") [options]

Options:
  -jN, -j N, --jobs N, --jobs=N   Parallel make jobs (default: nproc)
  --clean                         Remove OUT_DIR before configuring/building
  --package-only                  Skip kernel compilation and run packaging only
  -h, --help                      Show this help message
EOF
}

JOBS_NUM=""
CLEAN_OUT=0
PACKAGE_ONLY=0

while (($# > 0)); do
    case "$1" in
        -j)
            (($# >= 2)) || die "-j requires a numeric argument"
            JOBS_NUM="$2"
            shift 2
            ;;
        -j*)
            JOBS_NUM="${1#-j}"
            shift
            ;;
        --jobs)
            (($# >= 2)) || die "--jobs requires a numeric argument"
            JOBS_NUM="$2"
            shift 2
            ;;
        --jobs=*)
            JOBS_NUM="${1#--jobs=}"
            shift
            ;;
        --clean)
            CLEAN_OUT=1
            shift
            ;;
        --package-only)
            PACKAGE_ONLY=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown argument: $1 (use --help for usage)"
            ;;
    esac
done

# ==============================================================================
# 4. WORKSPACE & PRIVILEGE HELPERS
# ==============================================================================
BIN_DIR="$WORKDIR/bin"
CLANG_DIR="$WORKDIR/clang"
REF_DIR="$WORKDIR/ref"
TMP_DIR="$WORKDIR/.tmp"

run_privileged() {
    if ((EUID == 0)); then
        "$@"
    elif command -v sudo >/dev/null 2>&1; then
        sudo "$@"
    else
        die "Root privileges or 'sudo' are required to run: $*"
    fi
}

check_free_space_mb() {
    local target_dir="$1"
    local min_mb="$2"
    local label="$3"
    local avail_kb avail_mb
    avail_kb="$(df -Pk "$target_dir" | awk 'NR==2 {print $4}')"
    [[ "$avail_kb" =~ ^[0-9]+$ ]] || die "Unable to determine free disk space for $target_dir"
    avail_mb=$((avail_kb / 1024))
    if ((avail_mb < min_mb)); then
        die "Insufficient disk space for $label ($target_dir): ${avail_mb}MB available, ${min_mb}MB required"
    fi
    log "Disk space ($label): ${avail_mb}MB available"
}

ensure_dir_writable() {
    local dir="$1"
    mkdir -p "$dir" || die "Cannot create directory: $dir"
    local probe="$dir/.write_test_$$"
    : > "$probe" || die "Directory is not writable: $dir"
    rm -f "$probe"
}

download_atomic() {
    local url="$1"
    local dest="$2"
    local tmp_dest="${dest}.downloading.$$"
    mkdir -p "$(dirname "$dest")"
    rm -f "$tmp_dest"
    log "Downloading $url -> $dest"
    if ! curl -fL --retry 3 --retry-delay 2 -o "$tmp_dest" "$url"; then
        rm -f "$tmp_dest"
        die "Failed to download: $url"
    fi
    [[ -s "$tmp_dest" ]] || { rm -f "$tmp_dest"; die "Downloaded file is empty: $url"; }
    mv -f "$tmp_dest" "$dest"
}

# ==============================================================================
# 5. HOST DEPENDENCY PREFLIGHT & PACKAGE INSTALLATION
# ==============================================================================
host_headers_present() {
    command -v gcc >/dev/null 2>&1 || return 1
    python3 - <<'PY' >/dev/null 2>&1
import subprocess, sys
code = b"#include <openssl/evp.h>\n#include <gelf.h>\nint main(void){return 0;}\n"
p = subprocess.run(["gcc", "-x", "c", "-", "-o", "/dev/null"], input=code, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
sys.exit(p.returncode)
PY
}

find_llvm_strip() {
    local candidate
    if [[ -x "$CLANG_DIR/bin/llvm-strip" ]]; then
        printf '%s\n' "$CLANG_DIR/bin/llvm-strip"
        return 0
    fi
    if candidate="$(command -v llvm-strip 2>/dev/null)"; then
        printf '%s\n' "$candidate"
        return 0
    fi
    local ver
    for ver in 21 20 19 18 17 16 15 14 13 12 11 10; do
        if candidate="$(command -v "llvm-strip-$ver" 2>/dev/null)"; then
            printf '%s\n' "$candidate"
            return 0
        fi
        if [[ -x "/usr/lib/llvm-$ver/bin/llvm-strip" ]]; then
            printf '%s\n' "/usr/lib/llvm-$ver/bin/llvm-strip"
            return 0
        fi
    done
    return 1
}

preflight_host_packages() {
    log "Running host tool preflight..."

    # Ensure standard sbin dirs are searchable for utilities like depmod
    case ":$PATH:" in
        *:/sbin:*) ;;
        *) PATH="$PATH:/sbin:/usr/sbin" ;;
    esac
    export PATH

    local -A CMD_PKG=(
        [bash]="bash"
        [git]="git"
        [curl]="curl"
        [python3]="python3"
        [make]="make"
        [gcc]="gcc"
        [g++]="g++"
        [aarch64-linux-gnu-gcc]="gcc-aarch64-linux-gnu"
        [aarch64-linux-gnu-ld]="binutils-aarch64-linux-gnu"
        [bc]="bc"
        [bison]="bison"
        [flex]="flex"
        [perl]="perl"
        [cpio]="cpio"
        [gzip]="gzip"
        [lz4]="lz4"
        [lzop]="lzop"
        [openssl]="openssl"
        [depmod]="kmod"
        [rsync]="rsync"
        [file]="file"
        [dtc]="device-tree-compiler"
        [unzip]="unzip"
        [tar]="tar"
        [sha256sum]="coreutils"
    )

    local -a REQUIRED_CMDS=(
        bash git curl python3 make gcc g++
        aarch64-linux-gnu-gcc aarch64-linux-gnu-ld
        bc bison flex perl cpio gzip lz4 lzop openssl
        depmod rsync file dtc unzip tar sha256sum
    )

    local -a missing_pkgs=()
    local -A seen_pkgs=()
    local cmd pkg

    add_missing_pkg() {
        local p="$1"
        if [[ -z "${seen_pkgs[$p]:-}" ]]; then
            seen_pkgs["$p"]=1
            missing_pkgs+=("$p")
        fi
    }

    for cmd in "${REQUIRED_CMDS[@]}"; do
        if ! command -v "$cmd" >/dev/null 2>&1; then
            pkg="${CMD_PKG[$cmd]}"
            add_missing_pkg "$pkg"
        fi
    done

    if ! find_llvm_strip >/dev/null 2>&1; then
        add_missing_pkg "llvm"
    fi

    if ! command -v gcc >/dev/null 2>&1 || ! host_headers_present; then
        add_missing_pkg "libssl-dev"
        add_missing_pkg "libelf-dev"
    fi

    if ((${#missing_pkgs[@]} > 0)); then
        if [[ "$SKIP_APT_INSTALL" == "1" ]]; then
            die "Missing host packages (SKIP_APT_INSTALL=1): ${missing_pkgs[*]}"
        fi
        command -v apt-get >/dev/null 2>&1 || die "Missing host packages (${missing_pkgs[*]}) and apt-get is unavailable"
        log "Installing missing host packages: ${missing_pkgs[*]}"
        run_privileged apt-get update -qq
        run_privileged env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing_pkgs[@]}"
    else
        log "All required base host packages are already installed (skipping apt-get update)."
    fi

    # Re-verify every required command after package installation
    for cmd in "${REQUIRED_CMDS[@]}"; do
        command -v "$cmd" >/dev/null 2>&1 || die "Required command '$cmd' is still missing after preflight"
    done

    host_headers_present || die "Host C development headers (<openssl/evp.h>, <gelf.h>) could not be compiled with gcc"

    # Resolve & verify LLVM strip tool explicitly
    LLVM_STRIP_BIN="$(find_llvm_strip || true)"
    [[ -n "$LLVM_STRIP_BIN" && -x "$LLVM_STRIP_BIN" ]] || die "llvm-strip was not found in Clang toolchain or system PATH"
    "$LLVM_STRIP_BIN" --version >/dev/null 2>&1 || die "Selected llvm-strip failed version check: $LLVM_STRIP_BIN"
    export LLVM_STRIP_BIN
    log "Using llvm-strip: $LLVM_STRIP_BIN ($("$LLVM_STRIP_BIN" --version | head -n 1))"

    # Verify host compilers explicitly (fixes fixdep/hostprogs failures)
    gcc --version >/dev/null 2>&1 || die "gcc failed version check"
    g++ --version >/dev/null 2>&1 || die "g++ failed version check"
    log "Host CC:  $(gcc --version | head -n 1)"
    log "Host CXX: $(g++ --version | head -n 1)"

    # Verify cross compiler & linker
    aarch64-linux-gnu-gcc --version >/dev/null 2>&1 || die "aarch64-linux-gnu-gcc failed"
    aarch64-linux-gnu-ld --version >/dev/null 2>&1 || die "aarch64-linux-gnu-ld failed"
    log "Cross GCC: $(aarch64-linux-gnu-gcc --version | head -n 1)"
    log "Cross LD:  $(aarch64-linux-gnu-ld --version | head -n 1)"
}

# ==============================================================================
# 6. TOOLCHAIN, MKBOOTIMG, UNPACK_BOOTIMG, AVBTOOL SETUP
# ==============================================================================
setup_clang_toolchain() {
    if [[ ! -x "$CLANG_DIR/bin/clang" ]]; then
        local tarball="$TMP_DIR/clang.tar.gz"
        local extract_tmp="$TMP_DIR/clang_extract"
        rm -rf "$extract_tmp"
        mkdir -p "$extract_tmp"
        download_atomic "$CLANG_URL" "$tarball"
        log "Extracting Clang toolchain into $CLANG_DIR..."
        tar -xzf "$tarball" -C "$extract_tmp"
        rm -f "$tarball"
        [[ -x "$extract_tmp/bin/clang" ]] || die "Extracted toolchain does not contain bin/clang"
        rm -rf "$CLANG_DIR"
        mv "$extract_tmp" "$CLANG_DIR"
    fi

    export PATH="$CLANG_DIR/bin:$BIN_DIR:$PATH"

    local clang_bin lld_bin
    clang_bin="$(command -v clang || true)"
    [[ -x "$clang_bin" && "$clang_bin" == "$CLANG_DIR/bin/clang" ]] || die "clang did not resolve to $CLANG_DIR/bin/clang (got: $clang_bin)"

    if ! command -v ld.lld >/dev/null 2>&1; then
        if [[ "$SKIP_APT_INSTALL" != "1" ]] && command -v apt-get >/dev/null 2>&1; then
            log "ld.lld missing from toolchain and PATH; installing lld..."
            run_privileged apt-get update -qq
            run_privileged env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends lld
        fi
    fi
    lld_bin="$(command -v ld.lld || true)"
    [[ -n "$lld_bin" && -x "$lld_bin" ]] || die "ld.lld is unavailable"

    log "Target Clang: $(clang --version | head -n 1)"
    log "Target LLD:   $(ld.lld --version | head -n 1)"

    # Verify Clang actually compiles and links/assembles for target architecture
    python3 - "$TARGET_TRIPLE" "$TMP_DIR" <<'PY'
import os, subprocess, sys
triple, tmpdir = sys.argv[1], sys.argv[2]
obj = os.path.join(tmpdir, "clang_test.o")
p = subprocess.run(
    ["clang", f"--target={triple}", "-x", "c", "-c", "-", "-o", obj],
    input=b"int test_fn(void) { return 42; }\n",
    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
)
if p.returncode != 0 or not os.path.exists(obj):
    sys.stderr.write(p.stderr.decode(errors="replace"))
    sys.exit("Clang target compile sanity test failed")
os.remove(obj)
PY
}

patch_mkbootimg_gki_guard() {
    local src="$1"
    local dst="$2"
    python3 - "$src" "$dst" <<'PY'
import os, stat, sys
src, dst = sys.argv[1], sys.argv[2]
with open(src, "r", encoding="utf-8", errors="surrogateescape") as f:
    text = f.read()

target = "from gki.generate_gki_certificate import generate_gki_certificate"
guard = (
    "try:\n"
    "    from gki.generate_gki_certificate import generate_gki_certificate\n"
    "except ModuleNotFoundError:\n"
    "    def generate_gki_certificate(*args, **kwargs):\n"
    "        raise RuntimeError('GKI certificate generation is unavailable')"
)

if target in text and "except ModuleNotFoundError:" not in text:
    text = text.replace(target, guard, 1)

if text.startswith("#!/usr/bin/env python\n"):
    text = "#!/usr/bin/env python3\n" + text[len("#!/usr/bin/env python\n"):]

with open(dst, "w", encoding="utf-8", errors="surrogateescape") as f:
    f.write(text)
os.chmod(dst, os.stat(dst).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
PY
}

verify_mkbootimg_bin() {
    local bin="$1"
    [[ -x "$bin" ]] || return 1
    local help_out
    help_out="$("$bin" --help 2>&1)" || return 1
    grep -q -- '--header_version' <<<"$help_out" || return 1
    grep -q -- '--vendor_boot' <<<"$help_out" || return 1
    return 0
}

verify_unpack_bootimg_bin() {
    local bin="$1"
    [[ -x "$bin" ]] || return 1
    "$bin" --help >/dev/null 2>&1
}

install_aosp_mkbootimg_tools() {
    local archive="$TMP_DIR/mkbootimg.tar.gz"
    local tool_dir="$WORKDIR/tools/mkbootimg"
    local extract_tmp="$TMP_DIR/mkbootimg_extract"
    rm -rf "$extract_tmp"
    mkdir -p "$extract_tmp"
    download_atomic "$MKBOOTIMG_ARCHIVE_URL" "$archive"
    tar -xzf "$archive" -C "$extract_tmp"
    rm -f "$archive"
    [[ -f "$extract_tmp/mkbootimg.py" && -f "$extract_tmp/unpack_bootimg.py" ]] || \
        die "AOSP mkbootimg archive missing mkbootimg.py or unpack_bootimg.py"
    rm -rf "$tool_dir"
    mkdir -p "$(dirname "$tool_dir")"
    mv "$extract_tmp" "$tool_dir"

    patch_mkbootimg_gki_guard "$tool_dir/mkbootimg.py" "$BIN_DIR/mkbootimg"
    cp -f "$tool_dir/unpack_bootimg.py" "$BIN_DIR/unpack_bootimg"
    python3 - "$BIN_DIR/unpack_bootimg" <<'PY'
import os, stat, sys
p = sys.argv[1]
txt = open(p, "r", encoding="utf-8", errors="surrogateescape").read()
if txt.startswith("#!/usr/bin/env python\n"):
    txt = "#!/usr/bin/env python3\n" + txt[len("#!/usr/bin/env python\n"):]
    open(p, "w", encoding="utf-8", errors="surrogateescape").write(txt)
os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
PY
}

setup_boot_image_tools() {
    mkdir -p "$BIN_DIR"

    # 1) mkbootimg: prefer pre-validated local wrapper, else system mkbootimg (wrapping gki if broken), else AOSP fallback
    local sys_mkbootimg=""
    if verify_mkbootimg_bin "$BIN_DIR/mkbootimg"; then
        MKBOOTIMG_BIN="$BIN_DIR/mkbootimg"
    else
        sys_mkbootimg="$(command -v mkbootimg 2>/dev/null || true)"
        if [[ -z "$sys_mkbootimg" && "$SKIP_APT_INSTALL" != "1" ]] && command -v apt-get >/dev/null 2>&1; then
            if apt-cache show mkbootimg >/dev/null 2>&1; then
                log "Installing system mkbootimg package..."
                run_privileged apt-get update -qq
                run_privileged env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends mkbootimg || true
                sys_mkbootimg="$(command -v mkbootimg 2>/dev/null || true)"
            fi
        fi

        if [[ -n "$sys_mkbootimg" ]]; then
            if verify_mkbootimg_bin "$sys_mkbootimg"; then
                cp -f "$sys_mkbootimg" "$BIN_DIR/mkbootimg"
                chmod +x "$BIN_DIR/mkbootimg"
                MKBOOTIMG_BIN="$BIN_DIR/mkbootimg"
            elif head -n 1 "$sys_mkbootimg" | grep -q python; then
                log "Creating local mkbootimg wrapper with optional GKI certificate guard..."
                patch_mkbootimg_gki_guard "$sys_mkbootimg" "$BIN_DIR/mkbootimg"
                if verify_mkbootimg_bin "$BIN_DIR/mkbootimg"; then
                    MKBOOTIMG_BIN="$BIN_DIR/mkbootimg"
                fi
            fi
        fi

        if [[ -z "${MKBOOTIMG_BIN:-}" ]]; then
            log "System mkbootimg missing or incompatible; fetching AOSP mkbootimg tools..."
            install_aosp_mkbootimg_tools
            verify_mkbootimg_bin "$BIN_DIR/mkbootimg" || die "AOSP mkbootimg failed verification"
            MKBOOTIMG_BIN="$BIN_DIR/mkbootimg"
        fi
    fi

    # 2) unpack_bootimg: prefer local, else system, else AOSP fallback
    local sys_unpack=""
    if verify_unpack_bootimg_bin "$BIN_DIR/unpack_bootimg"; then
        UNPACK_BOOTIMG_BIN="$BIN_DIR/unpack_bootimg"
    else
        sys_unpack="$(command -v unpack_bootimg 2>/dev/null || true)"
        if [[ -n "$sys_unpack" ]] && verify_unpack_bootimg_bin "$sys_unpack"; then
            UNPACK_BOOTIMG_BIN="$sys_unpack"
        else
            install_aosp_mkbootimg_tools
            verify_unpack_bootimg_bin "$BIN_DIR/unpack_bootimg" || die "AOSP unpack_bootimg failed verification"
            UNPACK_BOOTIMG_BIN="$BIN_DIR/unpack_bootimg"
        fi
    fi

    export MKBOOTIMG_BIN UNPACK_BOOTIMG_BIN
    log "Using mkbootimg:      $MKBOOTIMG_BIN"
    log "Using unpack_bootimg: $UNPACK_BOOTIMG_BIN"
}

verify_avbtool_bin() {
    local bin="$1"
    [[ -x "$bin" ]] || return 1
    "$bin" version >/dev/null 2>&1 || return 1
    local help_out
    help_out="$("$bin" add_hashtree_footer --help 2>&1)" || return 1
    grep -q -- '--do_not_generate_fec' <<<"$help_out" || return 1
    return 0
}

setup_avbtool() {
    mkdir -p "$BIN_DIR"
    if verify_avbtool_bin "$BIN_DIR/avbtool"; then
        AVBTOOL_BIN="$BIN_DIR/avbtool"
    else
        local sys_avb
        sys_avb="$(command -v avbtool 2>/dev/null || true)"
        if [[ -n "$sys_avb" ]] && verify_avbtool_bin "$sys_avb"; then
            AVBTOOL_BIN="$sys_avb"
        else
            local archive="$TMP_DIR/avb.tar.gz"
            local extract_tmp="$TMP_DIR/avb_extract"
            rm -rf "$extract_tmp"
            mkdir -p "$extract_tmp"
            download_atomic "$AVBTOOL_URL" "$archive"
            tar -xzf "$archive" -C "$extract_tmp" avbtool.py
            rm -f "$archive"
            [[ -f "$extract_tmp/avbtool.py" ]] || die "avbtool.py not found in downloaded AVB archive"
            python3 - "$extract_tmp/avbtool.py" "$BIN_DIR/avbtool" <<'PY'
import os, stat, sys
src, dst = sys.argv[1], sys.argv[2]
txt = open(src, "r", encoding="utf-8", errors="surrogateescape").read()
if txt.startswith("#!/usr/bin/env python\n"):
    txt = "#!/usr/bin/env python3\n" + txt[len("#!/usr/bin/env python\n"):]
open(dst, "w", encoding="utf-8", errors="surrogateescape").write(txt)
os.chmod(dst, os.stat(dst).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
PY
            rm -rf "$extract_tmp"
            verify_avbtool_bin "$BIN_DIR/avbtool" || die "Downloaded avbtool failed verification"
            AVBTOOL_BIN="$BIN_DIR/avbtool"
        fi
    fi

    export AVBTOOL_BIN
    log "Using avbtool:        $AVBTOOL_BIN ($("$AVBTOOL_BIN" version 2>&1 | head -n 1))"
}

# ==============================================================================
# 7. SOURCE TREE, SUBMODULE, AND REFERENCE IMAGE PREFLIGHT
# ==============================================================================
preflight_source_tree() {
    log "Validating kernel source tree at $ROOT..."
    [[ -f "$PACKAGE_SCRIPT" ]] || die "Missing packaging script: $PACKAGE_SCRIPT"
    [[ -f "$ROOT/Makefile" ]] || die "Missing kernel Makefile in $ROOT"
    [[ -f "$ROOT/Kconfig" ]] || die "Missing kernel Kconfig in $ROOT"
    [[ -f "$ROOT/arch/$ARCH/Makefile" ]] || die "Missing arch/$ARCH/Makefile in $ROOT"

    local defconfig_path="$ROOT/arch/$ARCH/configs/$DEFCONFIG"
    [[ -f "$defconfig_path" ]] || die "Missing defconfig: $defconfig_path"

    if [[ -n "$CONFIG_FRAGMENTS" ]]; then
        [[ -f "$ROOT/scripts/kconfig/merge_config.sh" ]] || \
            die "CONFIG_FRAGMENTS specified, but $ROOT/scripts/kconfig/merge_config.sh is missing"
        local frag frag_path
        for frag in $CONFIG_FRAGMENTS; do
            frag_path="$frag"
            [[ "$frag_path" = /* ]] || frag_path="$ROOT/$frag"
            [[ -f "$frag_path" ]] || die "Missing config fragment: $frag_path"
        done
    fi

    if [[ -n "$REQUIRED_SUBMODULES" ]]; then
        local submod
        for submod in $REQUIRED_SUBMODULES; do
            log "Initializing required submodule: $submod"
            git -C "$ROOT" submodule update --init -- "$submod" || die "Failed to initialize submodule: $submod"
            [[ -d "$ROOT/$submod" ]] || die "Submodule directory missing after init: $ROOT/$submod"
            if [[ -z "$(ls -A "$ROOT/$submod" 2>/dev/null)" ]]; then
                die "Submodule directory is empty: $ROOT/$submod"
            fi
        done
    fi

    if [[ -n "$UNSHALLOW_SUBMODULES" ]]; then
        local submod gitdir
        for submod in $UNSHALLOW_SUBMODULES; do
            gitdir="$(git -C "$ROOT/$submod" rev-parse --git-dir)"
            [[ "$gitdir" = /* ]] || gitdir="$ROOT/$submod/$gitdir"
            if [[ -f "$gitdir/shallow" ]]; then
                log "Unshallowing submodule $submod..."
                git -C "$ROOT/$submod" fetch --unshallow || die "Failed to unshallow submodule: $submod"
            fi
        done
    fi

    # Resolve DTC_EXT cleanly
    if [[ -n "$DTC_EXT" ]]; then
        [[ -x "$DTC_EXT" ]] || die "Configured DTC_EXT is not executable: $DTC_EXT"
        DTC_EXT_BIN="$DTC_EXT"
    elif [[ -x "$ROOT/tools/dtc" ]]; then
        DTC_EXT_BIN="$ROOT/tools/dtc"
    else
        DTC_EXT_BIN="$(command -v dtc)"
    fi
    "$DTC_EXT_BIN" --version >/dev/null 2>&1 || die "DTC_EXT failed version check: $DTC_EXT_BIN"
    log "Using DTC_EXT:        $DTC_EXT_BIN"
}

prepare_reference_images() {
    local ref_zip="$REF_DIR/reference.zip"
    local ref_ext="$REF_DIR/extracted"
    local ref_boot_unpacked="$REF_DIR/boot_unpacked"
    local ref_vb_unpacked="$REF_DIR/vb_unpacked"

    local ref_boot_img="$ref_ext/$REF_IMAGE_SUBDIR/boot.img"
    local ref_vb_img="$ref_ext/$REF_IMAGE_SUBDIR/vendor_boot.img"
    local ref_dtbo_img="$ref_ext/$REF_IMAGE_SUBDIR/dtbo.img"
    local ref_ub="$ref_ext/META-INF/com/google/android/update-binary"

    mkdir -p "$REF_DIR"

    if [[ ! -f "$ref_boot_img" || ! -f "$ref_vb_img" || ! -f "$ref_dtbo_img" || ! -f "$ref_ub" ]]; then
        if [[ ! -s "$ref_zip" ]]; then
            download_atomic "$REFERENCE_ZIP_URL" "$ref_zip"
        fi
        log "Extracting reference ZIP..."
        local ext_tmp="$TMP_DIR/ref_extract"
        rm -rf "$ext_tmp"
        mkdir -p "$ext_tmp"
        unzip -q "$ref_zip" -d "$ext_tmp"
        rm -rf "$ref_ext"
        mv "$ext_tmp" "$ref_ext"
    fi

    local f
    for f in "$ref_boot_img" "$ref_vb_img" "$ref_dtbo_img" "$ref_ub"; do
        [[ -s "$f" ]] || die "Required reference file missing or empty: $f"
    done

    if [[ ! -s "$ref_boot_unpacked/ramdisk" ]]; then
        log "Unpacking reference boot.img..."
        local boot_tmp="$TMP_DIR/boot_unpacked"
        rm -rf "$boot_tmp"
        mkdir -p "$boot_tmp"
        "$UNPACK_BOOTIMG_BIN" --boot_img "$ref_boot_img" --out "$boot_tmp" > "$boot_tmp/unpack_info.txt"
        [[ -s "$boot_tmp/ramdisk" ]] || die "Unpacked reference boot ramdisk is missing or empty"
        rm -rf "$ref_boot_unpacked"
        mv "$boot_tmp" "$ref_boot_unpacked"
    elif [[ ! -s "$ref_boot_unpacked/unpack_info.txt" ]]; then
        "$UNPACK_BOOTIMG_BIN" --boot_img "$ref_boot_img" --out "$TMP_DIR/boot_info_check" > "$ref_boot_unpacked/unpack_info.txt"
        rm -rf "$TMP_DIR/boot_info_check"
    fi

    if [[ ! -s "$ref_vb_unpacked/vendor_ramdisk" || ! -s "$ref_vb_unpacked/dtb" ]]; then
        log "Unpacking reference vendor_boot.img..."
        local vb_tmp="$TMP_DIR/vb_unpacked"
        rm -rf "$vb_tmp"
        mkdir -p "$vb_tmp"
        "$UNPACK_BOOTIMG_BIN" --boot_img "$ref_vb_img" --out "$vb_tmp" > "$vb_tmp/unpack_info.txt"
        [[ -s "$vb_tmp/vendor_ramdisk" ]] || die "Unpacked reference vendor_ramdisk is missing or empty"
        [[ -s "$vb_tmp/dtb" ]] || die "Unpacked reference dtb is missing or empty"
        rm -rf "$ref_vb_unpacked"
        mv "$vb_tmp" "$ref_vb_unpacked"
    elif [[ ! -s "$ref_vb_unpacked/unpack_info.txt" ]]; then
        "$UNPACK_BOOTIMG_BIN" --boot_img "$ref_vb_img" --out "$TMP_DIR/vb_info_check" > "$ref_vb_unpacked/unpack_info.txt"
        rm -rf "$TMP_DIR/vb_info_check"
    fi
}

# ==============================================================================
# 8. EXPORT CONFIGURATION & RUN PACKAGING PREFLIGHT
# ==============================================================================
export_build_env() {
    export WORKDIR OUT_DIR DEVICE MODEL VARIANT ARCH
    export REF_IMAGE_SUBDIR
    export BOOT_HEADER_VERSION VENDOR_BOOT_HEADER_VERSION OS_VERSION OS_PATCH_LEVEL
    export PAGE_SIZE BASE_ADDR KERNEL_OFFSET RAMDISK_OFFSET TAGS_OFFSET DTB_OFFSET
    export BOARD PARTITION_SIZE AVB_HASH_ALGORITHM AVB_ALGORITHM CMDLINE
    export ZIP_PREFIX INSTALLER_BANNER
    export LLVM_STRIP_BIN MKBOOTIMG_BIN UNPACK_BOOTIMG_BIN AVBTOOL_BIN
    export DEPMOD_BIN OPENSSL_BIN LZ4_BIN
}

run_package_preflight() {
    log "Running packaging preflight checks (reference metadata & ramdisk structure)..."
    python3 "$PACKAGE_SCRIPT" --preflight
}

# ==============================================================================
# 9. KERNEL CONFIGURATION & COMPILATION
# ==============================================================================
configure_and_build_kernel() {
    cd "$ROOT"

    if ((CLEAN_OUT == 1)); then
        log "Cleaning OUT_DIR ($OUT_DIR)..."
        rm -rf "$OUT_DIR"
        ensure_dir_writable "$OUT_DIR"
    fi

    local -a KMAKE=(
        make
        -C "$ROOT"
        "O=$OUT_DIR"
        "ARCH=$ARCH"
        LLVM=1
        LLVM_IAS=1
        HOSTCC=gcc
        HOSTCXX=g++
        CC=clang
        REAL_CC=clang
        "CROSS_COMPILE=$CROSS_COMPILE"
        "CLANG_TRIPLE=$CLANG_TRIPLE"
        "DTC_EXT=$DTC_EXT_BIN"
        CONFIG_BUILD_ARM64_DT_OVERLAY=y
        CONFIG_SECTION_MISMATCH_WARN_ONLY=y
    )

    log "Configuring kernel with defconfig: $DEFCONFIG"
    "${KMAKE[@]}" "$DEFCONFIG"

    if [[ -n "$CONFIG_FRAGMENTS" ]]; then
        local -a frag_paths=()
        local frag
        for frag in $CONFIG_FRAGMENTS; do
            if [[ "$frag" = /* ]]; then
                frag_paths+=("$frag")
            else
                frag_paths+=("$ROOT/$frag")
            fi
        done
        log "Merging config fragments: ${frag_paths[*]}"
        ARCH="$ARCH" HOSTCC=gcc HOSTCXX=g++ KCONFIG_CONFIG="$OUT_DIR/.config" \
            "$ROOT/scripts/kconfig/merge_config.sh" -m -O "$OUT_DIR" "$OUT_DIR/.config" "${frag_paths[@]}"
    fi

    "${KMAKE[@]}" olddefconfig

    if [[ -n "$REQUIRED_CONFIGS" ]]; then
        local cfg
        for cfg in $REQUIRED_CONFIGS; do
            grep -qxF "$cfg" "$OUT_DIR/.config" || \
                die "Required kernel config option not satisfied after olddefconfig: $cfg"
        done
    fi

    log "Building kernel and modules (-j$JOBS_NUM)..."
    "${KMAKE[@]}" "-j$JOBS_NUM"
}

# ==============================================================================
# 10. MAIN
# ==============================================================================
main() {
    ensure_dir_writable "$WORKDIR"
    ensure_dir_writable "$OUT_DIR"
    ensure_dir_writable "$TMP_DIR"

    check_free_space_mb "$OUT_DIR" "$MIN_OUT_FREE_MB" "OUT_DIR"
    check_free_space_mb "$WORKDIR" "$MIN_WORK_FREE_MB" "WORKDIR"

    preflight_host_packages

    if [[ -z "$JOBS_NUM" ]]; then
        JOBS_NUM="$(nproc)"
    fi
    [[ "$JOBS_NUM" =~ ^[1-9][0-9]*$ ]] || die "Invalid job count: '$JOBS_NUM'"

    DEPMOD_BIN="$(command -v depmod)"
    OPENSSL_BIN="$(command -v openssl)"
    LZ4_BIN="$(command -v lz4)"

    setup_clang_toolchain
    setup_boot_image_tools
    setup_avbtool
    preflight_source_tree
    prepare_reference_images

    export_build_env
    run_package_preflight

    if ((PACKAGE_ONLY == 0)); then
        configure_and_build_kernel
    else
        log "Skipping kernel build (--package-only)."
        [[ -s "$OUT_DIR/arch/$ARCH/boot/Image" ]] || die "Cannot run --package-only: missing $OUT_DIR/arch/$ARCH/boot/Image"
    fi

    log "Running packaging and final artifact validation..."
    python3 "$PACKAGE_SCRIPT"
}

main
