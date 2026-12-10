"""Bash argv regressions for the staging workers.

The build_payload calls in stage.sh and repair.sh are evaluated with a stub
build_payload that only records its arguments, then the recorded argv is given
to the real payload.sh. The worker parses its options before any preflight
check, so reaching "[1/8] Preflight checks" proves the argv was accepted. No
slot, mount or network operation is performed.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
STANDALONE = Path(os.environ.get('DECKY_STANDALONE_DIR', ROOT / 'bin/standalone')).resolve()
BASH = shutil.which('bash')
WORK = '/home/.decky-nvidia-update/prepare-test'
REPAIR_WORK = '/home/.decky-nvidia-repair.test'
KERNEL = '6.11.11-valve24-1-neptune-611'
DRIVER = '580.105.08-4'
HARNESS = r'''
build_payload() { printf '%s\n' "$@"; }
HERE=$1 WORK=$2 KERNEL=$3 DRIVER=$4 PINS=$5 ROOT=$6
kernels=("$3")
eval "$7"
'''


def strip_ansi(text):
    return re.sub(r'\x1b\[[0-9;]*m', '', text)


def call_line(script):
    lines = [line.strip() for line in (STANDALONE / script).read_text().splitlines()
             if line.strip().startswith('build_payload "$HERE/payload.sh"')]
    assert len(lines) == 1, f'{script} must call build_payload exactly once'
    return lines[0]


@unittest.skipUnless(BASH, 'bash is required')
class WorkerArgv(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.here = STANDALONE.as_posix()
        self.payload = self.here + '/payload.sh'

    def worker_argv(self, script, work, pins='', root=''):
        result = subprocess.run([BASH, '-euo', 'pipefail', '-c', HARNESS, '_', self.here, work, KERNEL,
                                 DRIVER, pins, root, call_line(script)],
                                capture_output=True, text=True, cwd=self.temp.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def run_payload(self, options, workdir=WORK + '/build'):
        # build_payload runs: payload.sh --workdir <work> <options>
        env = {k: v for k, v in os.environ.items() if k != 'DECKY_NVIDIA_BUILD_NS'}
        result = subprocess.run([BASH, self.payload, '--workdir', workdir, *options],
                                capture_output=True, text=True, cwd=self.temp.name, env=env)
        return result.returncode, strip_ansi(result.stdout), strip_ansi(result.stderr)

    def assert_reaches_preflight(self, options):
        rc, out, err = self.run_payload(options)
        self.assertIn('[1/8] Preflight checks', out, err)
        self.assertNotIn('parameter null or not set', err)
        self.assertNotIn('Unknown option', err)
        # Without root and a private PID namespace the worker stops right after.
        self.assertNotEqual(rc, 0)
        self.assertNotIn('[2/8]', out)

    def assert_rejected(self, options, message):
        rc, out, err = self.run_payload(options)
        self.assertNotEqual(rc, 0)
        self.assertNotIn('Preflight checks', out)
        self.assertIn(message, err)

    def test_arch_install_omits_pins(self):
        argv = self.worker_argv('stage.sh', WORK, pins='')
        # A driver change builds with the running system's pacman settings, in the build overlay only.
        self.assertEqual(argv, [self.payload, WORK + '/build', '--target', WORK + '/root', '--build-etc', '/etc',
                                '--kernel', KERNEL, '--driver', DRIVER, '--force', '-y'])
        self.assert_reaches_preflight(argv[2:])

    def test_custom_build_passes_pin_file(self):
        pins = WORK + '/custom-pins.json'
        argv = self.worker_argv('stage.sh', WORK, pins=pins)
        self.assertEqual(argv, [self.payload, WORK + '/build', '--target', WORK + '/root', '--build-etc', '/etc',
                                '--kernel', KERNEL, '--driver', DRIVER, '--pins', pins, '--force', '-y'])
        self.assert_reaches_preflight(argv[2:])

    def test_pin_file_with_spaces_stays_one_argument(self):
        pins = '/home/.decky-nvidia-update/prepare one/custom-pins.json'
        argv = self.worker_argv('stage.sh', WORK, pins=pins)
        self.assertEqual(argv[argv.index('--pins') + 1], pins)

    def test_repair_passes_saved_pins(self):
        root = REPAIR_WORK + '/root'
        argv = self.worker_argv('repair.sh', REPAIR_WORK, root=root)
        self.assertEqual(argv, [self.payload, REPAIR_WORK + '/build', '--target', root,
                                '--kernel', KERNEL, '--driver', DRIVER,
                                '--pins', self.here + '/installed.json', '--force', '-y'])
        self.assert_reaches_preflight(argv[2:])

    def test_empty_pins_value_is_rejected(self):
        self.assert_rejected(['--target', WORK + '/root', '--kernel', KERNEL, '--driver', DRIVER,
                              '--pins', '', '--force', '-y'], '--pins needs an argument')

    def test_missing_pins_value_is_rejected(self):
        self.assert_rejected(['--target', WORK + '/root', '--kernel', KERNEL, '--driver', DRIVER,
                              '--pins'], '--pins needs an argument')

    def test_unknown_option_is_rejected(self):
        self.assert_rejected(['--target', WORK + '/root', '--kernel', KERNEL, '--driver', DRIVER,
                              '--pins=/tmp/custom-pins.json'], 'Unknown option')


# Fake build chroot for check_build_toolchain and install_kernel_headers.
# Every tool fails while its package is marked damaged (runtime files missing)
# or the tool is marked hidden (broken without pacman noticing). Packages
# marked stripped only miss /usr/include files, like on SteamOS, and work.
# The pacman stub follows real pacman: -Qkq and -Qi exit 1 on a missing file
# or an unknown package, -T prints unsatisfied names and exits 127, and an
# -S or -U with --needed skips an installed package, while without it the
# package is reinstalled (repaired) at the repository version.
TOOL_PACKAGES = {
    'make': 'make', 'as': 'binutils', 'ld': 'binutils', 'strip': 'binutils', 'awk': 'gawk',
    'dkms': 'dkms', 'modinfo': 'kmod', 'fakeroot': 'fakeroot', 'git': 'git',
    'makepkg': 'pacman', 'updpkgsums': 'pacman-contrib',
}
TOOL_STUB = r'''#!{bash}
[[ ! -e "$STATE/damaged/{pkg}" && ! -e "$STATE/hidden/{tool}" ]] || exit 1
# The test kernel module also needs objtool, which loads libelf.
if [[ {tool} == make && " $* " == *" modules "* ]]; then
    echo "$*" >> "$STATE/module-builds"
    [[ ! -e "$STATE/damaged/libelf" && ! -e "$STATE/hidden/kernel-module" ]] || exit 1
fi
'''
# gcc runs cc1 (needs libisl) and as (binutils) to compile.
GCC_STUB = r'''#!{bash}
for p in gcc libisl binutils; do [[ ! -e "$STATE/damaged/$p" ]] || exit 1; done
[[ ! -e "$STATE/hidden/gcc" ]]
'''
MKTEMP_STUB = r'''#!{bash}
[[ -z ${FAIL_MKTEMP:-} ]] || exit 1
exec /usr/bin/mktemp "$@"
'''
PACMAN_STUB = r'''#!{bash}
echo "pacman $*" >> "$STATE/calls"
[[ $1 == --config ]] && shift 2
op=$1; shift
needed=0 pkgs= rc=0
for a; do case $a in --needed) needed=1 ;; -*) ;; *) pkgs="$pkgs $a" ;; esac; done
installed() { [[ " ${MISSING:-} " != *" $1 "* ]]; }
case $op in
    -S|-U)
        [[ $needed == 1 ]] && exit "${FAIL_INSTALL:-0}"
        for p in $pkgs; do
            [[ $op == -U ]] && p=headers
            [[ ${FAIL_REPAIR:-} != 1 && " ${FAIL_REPAIR:-} " != *" $p "* ]] || { rc=1; continue; }
            [[ " ${STILL_BROKEN:-} " == *" $p "* ]] || rm -f "$STATE/damaged/$p"
            [[ " ${DRIFT:-} " != *" $p "* ]] || touch "$STATE/drift-$p"
        done
        exit $rc ;;
    -T) for p in $pkgs; do installed "$p" || { echo "$p"; rc=127; }; done
        exit $rc ;;
    -Q) for p in $pkgs; do
            if [[ -e "$STATE/drift-$p" ]]; then echo "$p 2.0"; else echo "$p 1.0"; fi
        done ;;
    -Qi) for p in $pkgs; do
            case $p in
                dkms) d='bash  gawk  foo>=1:2.0  gcc  kmod  make  patch' ;;
                gcc) d='binutils>=2.28  glibc>=2.27  libisl.so=23-64' ;;
                *-headers) d='libelf  glibc' ;;
                base-devel) d='fakeroot  gcc  make  pacman' ;;
                make|git|pacman-contrib) d=None ;;
                *) echo "error: package '$p' was not found" >&2; rc=1; continue ;;
            esac
            printf 'Name            : %s\nDepends On      : %s\n' "$p" "$d"
        done
        exit $rc ;;
    -Qkq) for p in $pkgs; do
            [[ $p == libisl.so ]] && p=libisl
            [[ $p == *-headers ]] && p=headers
            [[ " ${STRIPPED:-} " != *" $p "* ]] || { echo "$p /usr/include/$p.h"; rc=1; }
            [[ -e "$STATE/damaged/$p" ]] || continue
            case $p in
                kmod) echo "$p /usr/sbin/modinfo" ;;
                headers) echo "$p /usr/lib/modules/6.11/build/Makefile" ;;
                *) echo "$p /usr/lib/lib$p.so" ;;
            esac
            rc=1
        done
        exit $rc ;;
esac
'''
TOOLCHAIN_HARNESS = r'''
set -u
source "$1/common.sh"
shift
log() { echo "log: $*"; }
warn() { echo "[warn] $*" >&2; }
in_chroot() {
    [[ -z ${FAIL_CHROOT:-} || $* != *"$FAIL_CHROOT"* ]] || return 1
    PATH="$STATE/bin:/usr/bin:/bin" "$BASH" -c "$*"
}
PACCONF=/etc/pacman.conf PACOPTS="--noconfirm --needed --overwrite='*'"
"$@"
'''
PAYLOAD_ARGS = ('check_build_toolchain', 'dkms make gcc', 'linux-neptune-611-headers', 'dkms modinfo', KERNEL)
CUSTOM_ARGS = ('check_build_toolchain', 'base-devel git pacman-contrib', 'gcc', 'fakeroot git makepkg updpkgsums')
HEADERS_ARGS = ('install_kernel_headers', 'linux-neptune-611-headers', '/tmp/headers.pkg.tar.zst')
HINT = '; a signature/keyring error can be worked around with --skip-sigcheck'


@unittest.skipUnless(BASH, 'bash is required')
class BuildToolchain(unittest.TestCase):
    def run_step(self, args=PAYLOAD_ARGS, damaged=(), hidden=(), **env):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            for name in ('bin', 'damaged', 'hidden', 'tmp'):
                (state / name).mkdir()
            stubs = {tool: TOOL_STUB.replace('{pkg}', pkg).replace('{tool}', tool)
                     for tool, pkg in TOOL_PACKAGES.items()}
            stubs.update(gcc=GCC_STUB, pacman=PACMAN_STUB, mktemp=MKTEMP_STUB)
            for tool, text in stubs.items():
                (state / 'bin' / tool).write_text(text.replace('{bash}', BASH))
                (state / 'bin' / tool).chmod(0o755)
            for pkg in damaged:
                (state / 'damaged' / pkg).touch()
            for tool in hidden:
                (state / 'hidden' / tool).touch()
            (state / 'calls').touch()
            proc = subprocess.run(
                [BASH, '-c', TOOLCHAIN_HARNESS, 'bash', str(STANDALONE), *args], capture_output=True, text=True,
                env={**os.environ, 'STATE': tmp, 'TMPDIR': str(state / 'tmp'), 'LC_ALL': 'C', **env})
            # The test module's directory is always removed.
            self.assertEqual(list((state / 'tmp').iterdir()), [])
            self.module_builds = (state / 'module-builds').read_text() if (state / 'module-builds').exists() else ''
            return proc, (state / 'calls').read_text().splitlines()

    @staticmethod
    def repairs(calls):
        return [c.split('--overwrite=* ')[1] for c in calls if ' -S ' in c and '--needed' not in c]

    @staticmethod
    def checked(calls):
        return [set(c.split(' -Qkq ')[1].split()) for c in calls if ' -Qkq ' in c]

    def test_healthy_toolchain_is_left_as_is(self):
        proc, calls = self.run_step()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # Nothing is installed, upgraded or downgraded: only the -T query runs.
        self.assertEqual(calls, ['pacman --config /etc/pacman.conf -T dkms make gcc'])
        self.assertIn('log: Build toolchain verified', proc.stdout)
        self.assertEqual(proc.stderr, '')
        self.assertIn(f'-C /usr/lib/modules/{KERNEL}/build M=', self.module_builds)

    def test_only_targets_that_are_not_installed_are_installed(self):
        proc, calls = self.run_step(MISSING='make')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([c for c in calls if ' -S ' in c],
                         ['pacman --config /etc/pacman.conf -S --noconfirm --needed --overwrite=* make'])
        proc, _ = self.run_step(MISSING='make gcc', FAIL_INSTALL='1', PACMAN_HINT=HINT)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('Installing make gcc failed (see the pacman output above; a signature', proc.stderr)

    def test_stripped_image_is_not_reinstalled(self):
        # SteamOS deletes /usr/include after install: pacman -Qk reports it.
        proc, calls = self.run_step(STRIPPED='make gcc glibc binutils libelf dkms')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.repairs(calls), [])

    def test_only_runtime_damage_is_reinstalled(self):
        proc, calls = self.run_step(damaged=('make',), STRIPPED='make gcc glibc binutils libelf')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.repairs(calls), ['make'])

    def test_targets_and_dependencies_are_checked_but_not_the_headers(self):
        _, calls = self.run_step(damaged=('make',))
        [checked] = self.checked(calls)
        # Constraints and epochs are dropped; libisl.so is a provide pacman resolves.
        self.assertTrue({'dkms', 'make', 'gcc', 'binutils', 'glibc', 'libisl.so', 'foo', 'kmod',
                         'patch', 'libelf'} <= checked, checked)
        self.assertNotIn('linux-neptune-611-headers', checked)

    def test_damaged_packages_are_reinstalled_one_by_one_without_needed(self):
        proc, calls = self.run_step(damaged=('make', 'binutils', 'libisl', 'libelf', 'kmod'))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # kmod's damage is under /usr/sbin.
        self.assertEqual(sorted(self.repairs(calls)), ['binutils', 'kmod', 'libelf', 'libisl', 'make'])
        self.assertIn('Runtime files are missing from:', proc.stdout)
        self.assertNotIn('[warn]', proc.stderr)

    def test_package_missing_from_the_repositories_does_not_block_the_others(self):
        proc, calls = self.run_step(damaged=('make', 'libisl'), FAIL_REPAIR='libisl')
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(sorted(self.repairs(calls)), ['libisl', 'make'])
        self.assertIn('[warn] Reinstalling libisl failed', proc.stderr)
        self.assertIn('cannot run: gcc (reinstalling libisl failed)\n', proc.stderr)

    def test_damaged_compiler_library_alone_is_repaired(self):
        # The make and gcc binaries are fine; only a library cc1 loads is missing.
        proc, calls = self.run_step(damaged=('libisl',))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.repairs(calls), ['libisl'])

    def test_failing_test_module_checks_only_the_headers_dependencies(self):
        proc, calls = self.run_step(damaged=('libelf',), STRIPPED='glibc make gcc')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.checked(calls), [{'libelf', 'glibc'}])
        self.assertEqual(self.repairs(calls), ['libelf'])
        self.assertNotIn('[warn]', proc.stderr)

    def test_benign_test_module_failure_reinstalls_nothing(self):
        proc, calls = self.run_step(hidden=('kernel-module',), STRIPPED='glibc libelf make gcc')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.repairs(calls), [])
        self.assertIn(f'A test kernel module does not build for {KERNEL}', proc.stderr)

    def test_nothing_to_check_queries_nothing(self):
        # Without packages, pacman -Qkq would check every installed package.
        proc, calls = self.run_step(('check_build_toolchain', 'dkms make gcc', '', 'dkms modinfo', KERNEL),
                                    hidden=('kernel-module',))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([c for c in calls if ' -Q' in c], [])

    def test_test_module_is_skipped_without_a_temporary_directory(self):
        proc, _ = self.run_step(FAIL_MKTEMP='1')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.module_builds, '')
        self.assertIn('A test kernel module does not build', proc.stderr)

    def test_each_required_command_is_probed(self):
        for tool in ('gcc', 'make', 'as', 'ld', 'strip', 'awk', 'dkms', 'modinfo'):
            with self.subTest(tool=tool):
                proc, _ = self.run_step(hidden=(tool,))
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(f'Build toolchain unusable, cannot run: {tool}\n', proc.stderr)

    def test_failed_reinstall_is_fatal_only_if_the_probe_still_fails(self):
        proc, _ = self.run_step(damaged=('make', 'binutils'), FAIL_REPAIR='1', PACMAN_HINT=HINT)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('[warn] Reinstalling make binutils failed (see the pacman output above; a signature',
                      proc.stderr)
        self.assertIn('cannot run: gcc make as ld strip (reinstalling make binutils failed)\n', proc.stderr)
        # Only the test module fails: a warning, not a failure.
        proc, _ = self.run_step(damaged=('libelf',), FAIL_REPAIR='1')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('[warn] Reinstalling libelf failed', proc.stderr)
        self.assertIn('log: Build toolchain verified', proc.stdout)

    def test_still_broken_after_reinstall_dies_naming_it(self):
        proc, _ = self.run_step(damaged=('make',), STILL_BROKEN='make')
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('Build toolchain unusable, cannot run: make (even after reinstalling make)\n',
                      proc.stderr)

    def test_version_change_by_the_reinstall_is_reported(self):
        proc, _ = self.run_step(damaged=('make', 'libisl'), DRIFT='libisl')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('[warn] Reinstalling changed package versions in the build root: '
                      'make 1.0 libisl 1.0 -> make 1.0 libisl 2.0', proc.stderr)

    def test_database_query_failure_is_reported(self):
        for command in (' -T ', ' -Qi ', ' -Qkq '):
            with self.subTest(command=command):
                proc, _ = self.run_step(damaged=('make',), FAIL_CHROOT=command)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("Could not query the build root's package database", proc.stderr)
        proc, _ = self.run_step(FAIL_CHROOT='COMMANDS=')
        self.assertIn('Could not check the build toolchain', proc.stderr)

    def test_custom_build_toolchain(self):
        # The stripped live root lists pacman with missing headers: it stays as is.
        proc, calls = self.run_step(CUSTOM_ARGS, damaged=('fakeroot', 'libisl'), STRIPPED='pacman glibc gcc')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('pacman', self.checked(calls)[0])
        self.assertEqual(sorted(self.repairs(calls)), ['fakeroot', 'libisl'])
        self.assertEqual(self.module_builds, '')
        for tool in ('fakeroot', 'git', 'makepkg', 'updpkgsums'):
            with self.subTest(tool=tool):
                proc, _ = self.run_step(CUSTOM_ARGS, hidden=(tool,))
                self.assertIn(f'cannot run: {tool}\n', proc.stderr)

    def test_headers_keep_needed_unless_their_files_are_missing(self):
        # Same version installed and intact: --needed skips it, so the DKMS
        # hooks do not rebuild every registered module.
        proc, calls = self.run_step(HEADERS_ARGS, STRIPPED='headers')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls[-1], 'pacman --config /etc/pacman.conf -U --noconfirm --needed --overwrite=* '
                                    '/tmp/headers.pkg.tar.zst')
        proc, calls = self.run_step(HEADERS_ARGS, damaged=('headers',))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls[-1], 'pacman --config /etc/pacman.conf -U --noconfirm --overwrite=* '
                                    '/tmp/headers.pkg.tar.zst')
        self.assertIn('linux-neptune-611-headers is installed but 1 of its files are missing', proc.stdout)
        proc, _ = self.run_step(HEADERS_ARGS, FAIL_INSTALL='1', PACMAN_HINT=HINT)
        self.assertIn('Installing the kernel headers failed (see the pacman output above; a signature', proc.stderr)
        proc, _ = self.run_step(HEADERS_ARGS, FAIL_CHROOT=' -Qkq ')
        self.assertIn("Could not query the build root's package database", proc.stderr)

    def test_install_steps_keep_their_previous_behaviour(self):
        # Only dkms (payload) and base-devel git pacman-contrib (custom build)
        # are installed with --needed, as before; make and gcc are not named,
        # so an installed toolchain is never upgraded or downgraded.
        payload = (STANDALONE / 'payload.sh').read_text()
        custom = (STANDALONE / 'custom-build.sh').read_text()
        self.assertEqual(re.findall(r'-S \$PACOPTS[^"]*"', payload), ['-S $PACOPTS dkms"'])
        self.assertEqual(re.findall(r'-S \$PACOPTS[^"]*"', custom), ['-S $PACOPTS base-devel git pacman-contrib"'])
        # custom-build.sh has no --skip-sigcheck option to suggest.
        self.assertNotIn('PACMAN_HINT', custom)
        self.assertNotIn('skip-sigcheck', custom.split('pacman-contrib"', 1)[1].split('\n', 2)[1])

    def assert_in_order(self, text, *parts):
        positions = [text.index(part) for part in parts]
        for part in parts:
            self.assertEqual(text.count(part), 1, part)
        self.assertEqual(positions, sorted(positions), parts)

    def test_payload_order(self):
        text = (STANDALONE / 'payload.sh').read_text()
        self.assert_in_order(
            text, 'pacman --config $PACCONF -Sy"', 'PACMAN_HINT=',
            'install_kernel_headers "$KPKG_NAME-headers" /tmp/headers.pkg.tar.zst',
            'in_chroot "pacman --config $PACCONF -S $PACOPTS dkms"', 'check_build_toolchain "dkms make gcc" "$KPKG_NAME-headers" "dkms modinfo" "$KVER"',
            '> "$WORKDIR/before.txt"', 'touch "$WORKDIR/driver-install.mark"',
            '-U $PACOPTS /tmp/nvpkgs/', 'if ! built_now; then', 'dkms install --force', '  built_now \\')
        # Only a module built after the mark proves the build; an earlier one
        # (from a DKMS hook of the headers) must not.
        self.assertIn('-newer "$WORKDIR/driver-install.mark"', text)
        self.assertNotIn('compgen -G "$UPPER/usr/lib/modules/$KVER/updates/dkms/nvidia.ko*"', text)
        build_only = re.search(r"^BUILD_ONLY_RE='\^\((.*)\)\$'$", text, re.M).group(1).split('|')
        self.assertTrue({'dkms', 'make', 'gcc'} <= set(build_only))

    def test_custom_build_order(self):
        text = (STANDALONE / 'custom-build.sh').read_text()
        self.assert_in_order(
            text, '/common.sh"', 'die()  {', 'pacman --config $PACCONF -Sy"',
            'in_chroot "pacman --config $PACCONF -S $PACOPTS base-devel git pacman-contrib"',
            'check_build_toolchain "base-devel git pacman-contrib" gcc "fakeroot git makepkg updpkgsums"',
            'makepkg -s --noconfirm')


@unittest.skipUnless(BASH, 'bash is required')
class RealToolchainProbe(unittest.TestCase):
    """Runs the probe's real command lines against the host toolchain."""

    def probe(self, commands, kver=''):
        script = 'source "$1/common.sh"; COMMANDS=$2 KVER=$3; eval "$TOOLCHAIN_PROBE"'
        return subprocess.run([BASH, '-c', script, 'bash', str(STANDALONE), commands, kver],
                              capture_output=True, text=True)

    def test_probe_is_valid_bash(self):
        script = 'source "$1/common.sh"; bash -n -c "$TOOLCHAIN_PROBE"'
        proc = subprocess.run([BASH, '-c', script, 'bash', str(STANDALONE)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    @unittest.skipUnless(sys.platform.startswith('linux') and all(
        shutil.which(t) for t in ('gcc', 'make', 'as', 'ld', 'strip', 'awk')), 'needs a GNU toolchain on Linux')
    def test_probe_passes_on_a_working_toolchain(self):
        proc = self.probe('make as ld strip awk')
        self.assertEqual((proc.returncode, proc.stdout), (0, '\n'), proc.stderr)
        proc = self.probe('make no-such-command')
        self.assertEqual(proc.stdout, 'no-such-command\n')

    @unittest.skipUnless(os.path.isdir(f'/usr/lib/modules/{os.uname().release}/build')
                         and shutil.which('gcc') and shutil.which('make'), 'needs kernel headers')
    def test_probe_builds_a_kernel_module(self):
        proc = self.probe('make', os.uname().release)
        self.assertEqual((proc.returncode, proc.stdout), (0, '\n'), proc.stderr)


if __name__ == '__main__':
    unittest.main()
