#!/usr/bin/env python3
"""Put a signed kernel and its modules into an official EROFS-based LineageOS for PCs ISO.

  remaster_iso_erofs.py OFFICIAL.iso OUT.iso --kernel BZIMAGE --modules MODULES_DIR
      [--key DER] [--work DIR] [--erofs-uuid UUID] [--erofs-timestamp SECONDS]

The system image in current official ISOs is EROFS, not ext4. Extract it with
fsck.erofs --xattrs, replace /system/vendor/lib/modules with the supplied flat
modules and their indexes, rebuild it with mkfs.erofs, fsck the result and let
xorriso put it back into the ISO unchanged otherwise. The kernel, key note and
boot records are handled exactly like the legacy ext4 remaster script.
"""
import argparse
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

FOLDER = 'lineage'
MODULES = '/system/vendor/lib/modules'
ANDROID_MODULES = '/vendor/lib/modules'
INDEXES = ('modules.dep', 'modules.alias', 'modules.softdep', 'modules.load')
VENDOR_FILE = 'u:object_r:vendor_file:s0'
EROFS_UUID = '2778753c-2044-4c78-9407-9718d60fda5c'
EROFS_TIMESTAMP = 1797128967
KERNEL_KEY = 'ENROLL_THIS_KEY_TOO_kernel.der'
UPSTREAM_KEY = 'ENROLL_THIS_KEY_IN_MOKMANAGER.der'
KEY_NOTE = f'''
This ISO's kernel
Its kernel is signed with another key. Enroll {KERNEL_KEY} the same way, as well as
{UPSTREAM_KEY} (GRUB's): with only that one, GRUB starts and the kernel is refused.
'''


def run(args, stderr=subprocess.PIPE):
    done = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=stderr)
    if done.returncode:
        raise SystemExit(f'{" ".join(str(a) for a in args[:4])}...: exit {done.returncode}\n{done.stderr or ""}')
    return done.stdout


# ---- modules ---------------------------------------------------------------------------------------------

def flat_modules(modules_dir):
    found = {}
    for path in sorted(Path(modules_dir).rglob('*.ko')):
        if path.name in found:
            raise SystemExit(f'two modules named {path.name}: {found[path.name]} and {path}')
        found[path.name] = path
    if not found:
        raise SystemExit(f'no modules in {modules_dir}')
    return found


def absolute_dep(text):
    return re.sub(r'(?<![\w/])vendor/lib/modules/', ANDROID_MODULES + '/', text)


def load_order(names, official_order):
    names = set(names)
    kept = [name for name in official_order if name in names]
    return kept + sorted(names - set(kept))


def make_indexes(modules, official_load, work):
    root = work / 'depmod'
    stage = root / 'lib/modules/0.0/vendor/lib/modules'
    stage.mkdir(parents=True)
    for name, path in modules.items():
        try:
            os.link(path, stage / name)
        except OSError:
            shutil.copy(path, stage / name)
    run(['depmod', '-b', str(root), '0.0'])
    out = work / 'indexes'
    out.mkdir()
    built = root / 'lib/modules/0.0'
    (out / 'modules.dep').write_text(absolute_dep((built / 'modules.dep').read_text()))
    for name in ('modules.alias', 'modules.softdep'):
        shutil.copy(built / name, out / name)
    (out / 'modules.load').write_text(''.join(f'{n}\n' for n in load_order(modules, official_load)))
    return {name: out / name for name in INDEXES}


# ---- EROFS system.img -------------------------------------------------------------------------------------

def extract_system(image, dest):
    # --xattrs restores security.selinux, which mkfs.erofs would otherwise omit.
    # fsck.erofs checks every inode while extracting, so a corrupt source stops us here.
    # fsck.erofs --extract=DIR requires DIR to exist already.
    dest.mkdir(parents=True, exist_ok=True)
    # --path=/ checks/extracts the whole tree from the root but skips the
    # internal packed_inode check. Without it, fsck tries to write that inode
    # to DIR itself and fails with "File exists" on images using fragments.
    run(['fsck.erofs', '--extract=' + str(dest), '--xattrs', '--path=/', str(image)])


def label_module_files(target, modules, indexes):
    for name, src in sorted({**modules, **indexes}.items()):
        dst = target / name
        shutil.copy(src, dst)
        os.chmod(dst, 0o644)
        # The whole remaster runs as root so this succeeds and mkfs keeps the label.
        os.setxattr(dst, 'security.selinux', VENDOR_FILE.encode() + b'\0')


def find_modules_dir(extracted):
    # LineageOS-for-PCs images are system-as-root; some builds put modules under /vendor instead.
    for rel in ('system/vendor/lib/modules', 'vendor/lib/modules'):
        path = extracted / rel
        if path.is_dir():
            return path
    roots = sorted(str(p.relative_to(extracted)) for p in extracted.rglob('*') if p.is_dir())
    raise SystemExit(f'no modules directory in extracted system.img; sample dirs: {roots[:40]}')


def edit_system(image, modules, work, uuid, timestamp):
    extracted = work / 'system-root'
    extract_system(image, extracted)
    target = find_modules_dir(extracted)
    official_load_path = target / 'modules.load'
    official_load = official_load_path.read_text().split() if official_load_path.exists() else []
    indexes = make_indexes(modules, official_load, work)
    old = {p.name for p in target.iterdir() if p.is_file()}
    for name in old:
        (target / name).unlink()
    label_module_files(target, modules, indexes)
    rebuilt = work / 'system.rebuilt.img'
    # Root extraction restored every security.selinux xattr on the source tree, so mkfs
    # reproduces the labels without --file-contexts (which would need a full policy file).
    run([
        'mkfs.erofs', '-b4096', '-zlz4', '-C16384', '-Efragments',
        '-U', uuid, '-T', str(timestamp), '--mkfs-time',
        str(rebuilt), str(extracted),
    ])
    run(['fsck.erofs', str(rebuilt)])
    shutil.copy(rebuilt, image)
    print(f'system.img rebuilt: {rebuilt.stat().st_size} bytes')
    print(run(['dump.erofs', '-s', str(rebuilt)]).strip())
    return len([n for n in old if n.endswith('.ko')]), len(modules)


# ---- the ISO ----------------------------------------------------------------------------------------------

def boot_options(iso):
    report = run(['xorriso', '-indev', str(iso), '-report_el_torito', 'as_mkisofs'], stderr=subprocess.DEVNULL)
    options = shlex.split(report)
    if '--modification-date' not in ' '.join(options) or '-e' not in options:
        raise SystemExit(f'{iso}: no UEFI boot image or date in it; is it a LineageOS for PCs ISO?')
    return options


def add_kernel_key(tree, der):
    efi = tree / 'efi.img'
    note = tree / FOLDER / 'SECURE_BOOT.txt'
    text = note.read_text() if note.exists() else ''
    if KEY_NOTE not in text:
        note.write_text(text.rstrip('\n') + '\n' + KEY_NOTE)
    shutil.copy(der, tree / FOLDER / KERNEL_KEY)
    run(['mcopy', '-o', '-i', str(efi), str(der), '::/' + KERNEL_KEY])
    run(['mcopy', '-o', '-i', str(efi), str(note), '::/SECURE_BOOT.txt'])


def make_iso(iso, tree, out):
    run(['xorriso', '-as', 'mkisofs', *boot_options(iso), '-r', '-iso-level', '3', '-o', str(out), str(tree)])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('iso', type=Path)
    ap.add_argument('out', type=Path)
    ap.add_argument('--kernel', type=Path, required=True)
    ap.add_argument('--modules', type=Path, required=True)
    ap.add_argument('--key', type=Path)
    ap.add_argument('--work', type=Path)
    ap.add_argument('--erofs-uuid', default=EROFS_UUID)
    ap.add_argument('--erofs-timestamp', type=int, default=EROFS_TIMESTAMP,
                    help='build timestamp only; extracted file mtimes are preserved')
    a = ap.parse_args()
    for tool in ('xorriso', 'fsck.erofs', 'mkfs.erofs', 'dump.erofs', 'depmod') + (('mcopy',) if a.key else ()):
        if not shutil.which(tool):
            raise SystemExit(f'{tool} is missing')
    modules = flat_modules(a.modules)
    work = Path(tempfile.mkdtemp(prefix='pc-erofs-remaster-', dir=a.work or a.out.parent))
    try:
        tree = work / 'iso'
        run(['xorriso', '-osirrox', 'on', '-indev', str(a.iso), '-extract', '/', str(tree)], stderr=subprocess.STDOUT)
        for path in [tree, *tree.rglob('*')]:
            path.chmod(path.stat().st_mode | 0o200)
        (tree / 'boot.catalog').unlink(missing_ok=True)
        old, new = edit_system(tree / FOLDER / 'system.img', modules, work, a.erofs_uuid, a.erofs_timestamp)
        shutil.copy(a.kernel, tree / FOLDER / 'kernel')
        if a.key:
            add_kernel_key(tree, a.key)
        make_iso(a.iso, tree, a.out)
    finally:
        shutil.rmtree(work)
    print(f'{a.out}: {a.out.stat().st_size >> 20} MiB, {old} official modules replaced by {new}')


if __name__ == '__main__':
    main()
