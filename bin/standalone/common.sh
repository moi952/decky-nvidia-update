#!/bin/bash
# A/B staging and compressed payload checks adapted from steamos-nvidia-installer.
# See LICENSE.steamos-nvidia for the upstream MIT notice.
set -euo pipefail
die() { echo "[fail] $*" >&2; exit 1; }
build_payload() (
    # Package hooks start background GnuPG helpers. A plain chroot leaves them
    # alive, pinning the build overlay and its Btrfs lower image. Let the kernel
    # reap the entire build PID namespace before returning to the caller.
    local worker="$1" work="$2" rc=0 loops
    shift 2
    work=$(readlink -m -- "$work")
    case "$work" in
        /home/.decky-nvidia-update/prepare-*/build|/home/.decky-nvidia-repair.*/build) ;;
        *) die "Unexpected private build workspace" ;;
    esac
    [[ ! -e "$work" && ! -L "$work" && ! -e "$work.img" && ! -L "$work.img" ]] || die "Build workspace already exists"
    unshare --mount --propagation slave --pid --fork --kill-child --mount-proc \
        /usr/bin/env DECKY_NVIDIA_BUILD_NS=1 /bin/bash "$worker" --workdir "$work" "$@" || rc=$?
    # Only the child namespace mounted these paths. Do not remove any backing
    # file until its loop device is really gone (detach can be deferred).
    for ((attempt=0; attempt<100; attempt++)); do
        loops=$(losetup -j "$work.img") || die "Cannot check build loop devices"
        [[ -n $loops ]] || break
        sleep 0.1
    done
    [[ -z $loops ]] || die "Build image is still in use; refusing to continue"
    if mountpoint -q "$work" || mountpoint -q "$work/merged"; then
        die "Build mounts remain in the caller namespace"
    fi
    rm -rf -- "$work" "$work.img"
    return "$rc"
)
require_space() {
    sync -f "$1"
    local available
    available=$(df -Pm "$1" | awk 'END {print $4}')
    [[ "$available" =~ ^[0-9]+$ ]] && (( available >= $2 )) || die "Insufficient space on $1 (need $2 MiB)"
}
check_driver() {
    local root="$1" kernel="$2" version="$3" module path magic bits loader directory library
    for module in nvidia nvidia_modeset nvidia_drm nvidia_uvm; do
        path=$(modinfo -b "$root" -k "$kernel" -F filename "$module")
        [[ "$path" == "$root/"* && -s "$path" ]] || die "Missing $module in target"
        magic=$(modinfo -F vermagic "$path")
        [[ "${magic%% *}" == "$kernel" && $(modinfo -F version "$path") == "$version" ]] || die "Wrong $module version/kernel"
    done
    for bits in 64 32; do
        if [[ $bits == 64 ]]; then loader=/usr/lib/ld-linux-x86-64.so.2; directory=/usr/lib;
        else loader=/usr/lib/ld-linux.so.2; directory=/usr/lib32; fi
        for library in libGLX_nvidia.so.0 libEGL_nvidia.so.0; do
            chroot "$root" /usr/bin/env -i LC_ALL=C "$loader" --list "$directory/$library" || die "Unresolved NVIDIA $bits-bit dependencies"
        done
    done
    [[ -s "$root/usr/share/vulkan/icd.d/nvidia_icd.json" ]] || die "Missing Vulkan ICD"
}
finish_target() {
    local root="$1" kernel="$2"
    mkdir -p "$root/etc/modprobe.d"
    cat > "$root/etc/modprobe.d/99-nvidia-patch.conf" <<'EOF'
blacklist nouveau
options nouveau modeset=0
options nvidia-drm modeset=1 fbdev=1
options nvidia NVreg_PreserveVideoMemoryAllocations=1
EOF
    chroot "$root" systemctl enable nvidia-suspend nvidia-resume nvidia-hibernate
    local options='rd.driver.blacklist=nouveau modprobe.blacklist=nouveau nvidia-drm.modeset=1 nvidia-drm.fbdev=1'
    grep -q '^GRUB_CMDLINE_LINUX_DEFAULT="' "$root/etc/default/grub" || die "Unsupported GRUB configuration"
    grep -q 'rd.driver.blacklist=nouveau' "$root/etc/default/grub" ||
        sed -i -E "s#^(GRUB_CMDLINE_LINUX_DEFAULT=\")#\1$options #" "$root/etc/default/grub"
    chroot "$root" update-grub
    grep -q 'rd.driver.blacklist=nouveau' "$root/efi/EFI/steamos/grub.cfg" || die "Missing NVIDIA boot configuration"
    # A cloned initramfs could contain the previous NVIDIA modules.
    python3 -I "$HERE/initcpio_compat.py" "$root" mkinitcpio -P
    chroot "$root" depmod "$kernel"
    chroot "$root" ldconfig
    require_space "$root" 256
    sync -f "$root/efi"
}
# Prints what cannot run in the build chroot. The compile test runs gcc, cc1
# and as with their libraries and gcc's own headers. With KVER, a test kernel
# module is built the way DKMS does, which also runs ld, objtool (libelf) and,
# for BTF, pahole.
TOOLCHAIN_PROBE='bad=
printf "#include <stdarg.h>\nint x;\n" | gcc -x c -c -o /dev/null - >/dev/null 2>&1 || bad="$bad gcc"
for c in $COMMANDS; do "$c" --version >/dev/null 2>&1 || bad="$bad $c"; done
if [ -n "$KVER" ]; then
    d=$(mktemp -d 2>/dev/null) || d=
    if [ -n "$d" ]; then
        printf "#include <linux/module.h>\nMODULE_LICENSE(\"GPL\");\n" > "$d/probe.c"
        echo "obj-m := probe.o" > "$d/Makefile"
        out=$(make -C "/usr/lib/modules/$KVER/build" M="$d" modules 2>&1) \
            || { bad="$bad kernel-module"; printf "%s\n" "$out" | tail -n 5 >&2; }
        rm -rf "$d"
    else
        bad="$bad kernel-module"
    fi
fi
echo $bad'
# Direct dependency names of the installed packages $1, without version
# constraints (pacman -Q resolves provides).
toolchain_deps() {
    [[ -n ${1// /} ]] || return 0
    in_chroot "LC_ALL=C pacman --config $PACCONF -Qi $1 2>/dev/null; true" \
        | awk '/^Depends On/ { sub(/^[^:]*: */, ""); if ($0 == "None") next
            n = split($0, d, " +"); for (i = 1; i <= n; i++) { sub(/[<>=].*/, "", d[i]); printf " %s", d[i] } }'
}
# check_build_toolchain TARGETS [DEPS_OF] [COMMANDS] [KVER]
# Makes sure the build toolchain really runs: gcc must compile, make, as, ld,
# strip, awk and COMMANDS must run and, with KVER, a test kernel module must
# build against the installed headers. The caller installs what it always
# installed; TARGETS that are not installed at all are added here, and no
# installed package changes version unless it has to be repaired.
# Packages can be listed in the build root's pacman database while files are
# missing: --needed then skips them as "up to date", and the build fails later
# with exit status 127. SteamOS also deletes files such as /usr/include after
# installing packages, so pacman -Qk reports most healthy packages too. Hence
# the probe decides. When a command fails, TARGETS and the direct dependencies
# of TARGETS and DEPS_OF are checked with pacman -Qk; when only the test module
# fails, only the direct dependencies of DEPS_OF (the headers' libelf, pahole,
# ...). Packages that miss runtime files (under /usr/bin, /usr/lib, ...) are
# reinstalled one by one without --needed. A failed reinstall is a warning;
# the second probe decides. Deeper dependencies are not checked: the next
# level reaches base packages such as filesystem, whose reinstall is not
# safe here, and a broken one still makes the probe name what cannot run.
# DEPS_OF themselves (the exact-match kernel headers) are never reinstalled
# from the repositories. Needs in_chroot, log, warn, PACCONF and PACOPTS from
# the caller, and optionally PACMAN_HINT, appended to pacman failure messages.
check_build_toolchain() {
    local targets=$1 deps_of="$1 ${2:-}" kver=${4:-} missing check deps damaged= pkg failed= before after broken note=
    local probe="COMMANDS='make as ld strip awk ${3:-}' KVER='${4:-}'
$TOOLCHAIN_PROBE"
    missing=$(in_chroot "pacman --config $PACCONF -T $targets; true") \
        || die "Could not query the build root's package database"
    if [[ -n $missing ]]; then
        in_chroot "pacman --config $PACCONF -S $PACOPTS $(echo $missing)" \
            || die "Installing $(echo $missing) failed (see the pacman output above${PACMAN_HINT:-})"
    fi
    broken=$(in_chroot "$probe") || die "Could not check the build toolchain"
    if [[ -n $broken ]]; then
        log "Build toolchain incomplete (cannot run: $broken); checking its packages for missing files"
        check=$targets
        if [[ $broken == kernel-module ]]; then
            check= deps_of=${2:-}
        fi
        deps=$(toolchain_deps "$deps_of") || die "Could not query the build root's package database"
        if [[ -n ${check// /}$deps ]]; then
            damaged=$(in_chroot "pacman --config $PACCONF -Qkq $check $deps 2>/dev/null; true" \
                | awk '$2 ~ /^\/usr\/(s?bin|lib|lib32|libexec)\// && !seen[$1]++ { printf "%s%s", sep, $1; sep = " " }') \
                || die "Could not query the build root's package database"
        fi
        if [[ -n $damaged ]]; then
            log "Runtime files are missing from: $damaged. Reinstalling them"
            before=$(in_chroot "pacman --config $PACCONF -Q $damaged 2>/dev/null; true")
            # One by one: a package missing from the repositories must not
            # stop the others from being repaired.
            for pkg in $damaged; do
                in_chroot "pacman --config $PACCONF -S --noconfirm --overwrite='*' $pkg" || failed="$failed $pkg"
            done
            after=$(in_chroot "pacman --config $PACCONF -Q $damaged 2>/dev/null; true")
            note=" (even after reinstalling $damaged)"
            if [[ -n $failed ]]; then
                note=" (reinstalling${failed} failed)"
                warn "Reinstalling${failed} failed (see the pacman output above${PACMAN_HINT:-})"
            fi
            # The build snapshot is taken later, so a changed version would be
            # invisible to the payload diff: make it visible here.
            [[ $before == "$after" ]] || warn "Reinstalling changed package versions in the build root:" \
                "$(echo $before) -> $(echo $after)"
        fi
        broken=$(in_chroot "$probe") || die "Could not check the build toolchain"
    fi
    if [[ " $broken " == *" kernel-module "* ]]; then
        warn "A test kernel module does not build for $kver (see above); DKMS will likely fail too"
        broken=$(echo ${broken/kernel-module/})
    fi
    [[ -z $broken ]] || die "Build toolchain unusable, cannot run: $broken$note"
    log "Build toolchain verified"
}
# install_kernel_headers PKGNAME FILE
# Installs the exact-match kernel headers package FILE with $PACOPTS. Its
# --needed skips an installed package of the same version, which also keeps
# the DKMS hooks from rebuilding every registered module. Only when the
# installed PKGNAME misses files under /usr/lib/modules is it reinstalled.
install_kernel_headers() {
    local opts=$PACOPTS lost
    lost=$(in_chroot "pacman --config $PACCONF -Qkq $1 2>/dev/null; true" \
        | awk '$2 ~ /^\/usr\/lib\/modules\// { n++ } END { print n + 0 }') \
        || die "Could not query the build root's package database"
    if [[ $lost != 0 ]]; then
        log "$1 is installed but $lost of its files are missing; reinstalling it"
        opts="--noconfirm --overwrite='*'"
    fi
    in_chroot "pacman --config $PACCONF -U $opts $2" \
        || die "Installing the kernel headers failed (see the pacman output above${PACMAN_HINT:-})"
}
