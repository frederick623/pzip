#!/usr/bin/env python3
"""
PZIP Printable ZIP
====================
Compress files into a block of printable ASCII you can copy/paste
through any terminal or chat window. no file I/O required.

  Compression : zlib level 9 (DEFLATE)
  Encoding    : Base64
  Integrity   : CRC-32 per file
  Multi-file  : yes, like a real zip archive

USAGE
-----
  python pzip.py pack   file1.txt file2.py    # compress → stdout
  python pzip.py pack   --text "Hello!"       # compress a string
  python pzip.py pack   --git                 # new/changed files in the git repo
  python pzip.py pack   --git src/            # ...limited to src/
  echo "hi" | python pzip.py pack -           # compress from stdin pipe
  python pzip.py unpack                       # paste block, then Ctrl+D
  python pzip.py unpack -o ./out_dir          # extract to a directory
  python pzip.py unpack input.txt             # read PZIP block from a file
  python pzip.py info                         # list contents without extracting

BINARY PAYLOAD (before base64 encoding)
----------------------------------------
  Offset  Size  Field
  ------  ----  -----
  0       4     Magic bytes: b'PZIP'
  4       1     Version (uint8)
  5       1     Compression codec (0=zlib, 1=bz2, 2=lzma)
  6       M     Compressed archive data

  The archive data starts with the number of files (uint32 BE), followed by:
  +0      4     Original size (uint32 BE)
  +4      4     CRC-32 of original data (uint32 BE)
  +8      2     Filename length in bytes (uint16 BE)
  +10     N     Filename (UTF-8)
  +10+N   M     Original data
"""

import base64
import bz2
import lzma
import re
import struct
import subprocess
import sys
import argparse
import textwrap
import zlib
from pathlib import Path
from typing import List, Tuple

MAGIC        = b'PZIP'
VERSION      = 2
LINE_WIDTH   = 76                          # chars per line (PEM uses 64, we use 76)
BEGIN_MARKER = '--- BEGIN PZIP ARCHIVE ---'
END_MARKER   = '--- END PZIP ARCHIVE ---'
CODECS = {
    0: ('zlib', lambda data: zlib.compress(data, level=9), zlib.decompress),
    1: ('bz2', lambda data: bz2.compress(data, compresslevel=9), bz2.decompress),
    2: (
        'lzma',
        lambda data: lzma.compress(data, preset=9 | lzma.PRESET_EXTREME),
        lzma.decompress,
    ),
}


def pack_files(files: List[Tuple[str, bytes]]) -> str:
    """
    Compress a list of (filename, raw_bytes) pairs into a PZIP string.

    Returns a printable ASCII block ready to copy/paste anywhere.
    """
    parts = [struct.pack('>I', len(files))]

    for name, data in files:
        name_b     = name.encode('utf-8')
        crc        = zlib.crc32(data) & 0xFFFFFFFF

        parts.append(struct.pack('>IIH', len(data), crc, len(name_b)))
        parts.append(name_b)
        parts.append(data)

    archive = b''.join(parts)
    codec_id, compressed = min(
        ((codec_id, codec[1](archive)) for codec_id, codec in CODECS.items()),
        key=lambda item: len(item[1]),
    )
    payload = MAGIC + struct.pack('>BB', VERSION, codec_id) + compressed
    encoded = base64.b64encode(payload).decode('ascii')

    # Wrap at LINE_WIDTH for readable terminal output
    lines = [encoded[i:i + LINE_WIDTH] for i in range(0, len(encoded), LINE_WIDTH)]

    return f'{BEGIN_MARKER}\n' + '\n'.join(lines) + f'\n{END_MARKER}'


def unpack_string(pzip_str: str) -> List[Tuple[str, bytes]]:
    """
    Decompress a PZIP string back to a list of (filename, raw_bytes) pairs.

    Tolerant of surrounding text — only the block between markers is parsed.

    Raises ValueError on format errors or data corruption.
    """
    lines = pzip_str.splitlines()

    # Locate markers (ignore surrounding noise)
    start = end = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == BEGIN_MARKER:
            start = i
        elif stripped == END_MARKER and start is not None:
            end = i
            break

    if start is None or end is None:
        raise ValueError(
            'PZIP markers not found.\n'
            f'Expected: "{BEGIN_MARKER}" ... "{END_MARKER}"'
        )

    # Decode base64 payload
    encoded = ''.join(
        line.strip()                        
        for line in lines[start + 1 : end]
        if line.strip()                     
    )

    try:
        payload = base64.b64decode(encoded, validate=True)
    except Exception as e:
        raise ValueError(f'Base64 decode failed: {e}') from e

    # Validate magic + version
    if len(payload) < 5:
        raise ValueError('Payload too short — truncated data?')
    if payload[:4] != MAGIC:
        raise ValueError(f'Bad magic bytes: {payload[:4]!r} (expected {MAGIC!r})')

    version = payload[4]
    if version == 1:
        if len(payload) < 9:
            raise ValueError('Payload too short — truncated data?')
        num_files = struct.unpack('>I', payload[5:9])[0]
        return _unpack_v1_entries(payload, 9, num_files)
    if version != VERSION:
        raise ValueError(f'Unsupported PZIP version: {version} (this tool supports v1 and v{VERSION})')
    if len(payload) < 6:
        raise ValueError('Payload too short — truncated data?')

    codec = CODECS.get(payload[5])
    if codec is None:
        raise ValueError(f'Unsupported compression codec: {payload[5]}')
    try:
        archive = codec[2](payload[6:])
    except (OSError, EOFError, lzma.LZMAError, zlib.error) as e:
        raise ValueError(f'{codec[0]} decompress failed: {e}') from e
    if len(archive) < 4:
        raise ValueError('Archive data too short — truncated data?')

    num_files = struct.unpack('>I', archive[:4])[0]
    return _unpack_v2_entries(archive, 4, num_files)


def _unpack_v1_entries(payload: bytes, pos: int, num_files: int) -> List[Tuple[str, bytes]]:
    """Parse entries from a version 1 archive."""
    files = []

    for idx in range(num_files):
        if pos + 10 > len(payload):
            raise ValueError(f'Truncated header at file #{idx + 1}')

        orig_size, crc, name_len = struct.unpack('>IIH', payload[pos:pos + 10])
        pos += 10

        if pos + name_len + 4 > len(payload):
            raise ValueError(f'Truncated filename or data header at file #{idx + 1}')
        name  = payload[pos:pos + name_len].decode('utf-8')
        pos  += name_len

        comp_size = struct.unpack('>I', payload[pos:pos + 4])[0]
        pos += 4
        if pos + comp_size > len(payload):
            raise ValueError(f'Truncated compressed data at file #{idx + 1}')

        try:
            data = zlib.decompress(payload[pos:pos + comp_size])
        except zlib.error as e:
            raise ValueError(f'[{name}] zlib decompress failed: {e}') from e
        pos += comp_size

        # Integrity checks
        if len(data) != orig_size:
            raise ValueError(
                f'[{name}] Size mismatch: expected {orig_size:,} B, got {len(data):,} B'
            )
        actual_crc = zlib.crc32(data) & 0xFFFFFFFF
        if actual_crc != crc:
            raise ValueError(
                f'[{name}] CRC-32 mismatch (expected {crc:#010x}, got {actual_crc:#010x})'
                ' — data was corrupted during copy/paste'
            )

        files.append((name, data))

    return files


def _unpack_v2_entries(archive: bytes, pos: int, num_files: int) -> List[Tuple[str, bytes]]:
    """Parse entries from a version 2 archive."""
    files = []

    for idx in range(num_files):
        if pos + 10 > len(archive):
            raise ValueError(f'Truncated header at file #{idx + 1}')

        orig_size, crc, name_len = struct.unpack('>IIH', archive[pos:pos + 10])
        pos += 10
        if pos + name_len + orig_size > len(archive):
            raise ValueError(f'Truncated filename or data at file #{idx + 1}')

        name = archive[pos:pos + name_len].decode('utf-8')
        pos += name_len
        data = archive[pos:pos + orig_size]
        pos += orig_size

        actual_crc = zlib.crc32(data) & 0xFFFFFFFF
        if actual_crc != crc:
            raise ValueError(
                f'[{name}] CRC-32 mismatch (expected {crc:#010x}, got {actual_crc:#010x})'
                ' — data was corrupted during copy/paste'
            )

        files.append((name, data))

    return files


def compress_text(text: str, name: str = 'text.txt') -> str:
    return pack_files([(name, text.encode('utf-8'))])


def decompress_text(pzip_str: str) -> str:
    files = unpack_string(pzip_str)
    if not files:
        raise ValueError('Archive is empty')
    return files[0][1].decode('utf-8')


def archive_info(pzip_str: str) -> str:
    """Return a human-readable table of archive contents."""
    files = unpack_string(pzip_str)
    col   = 42
    sep   = '  ' + '-' * (col + 16)
    rows  = [
        f'PZIP Archive — {len(files)} file(s)',
        '',
        f'  {"Filename":<{col}} {"Orig Size":>12}',
        sep,
    ]
    total = 0
    for name, data in files:
        rows.append(f'  {name:<{col}} {len(data):>10,} B')
        total += len(data)
    rows += [sep, f'  {"TOTAL":<{col}} {total:>10,} B', '']
    return '\n'.join(rows)

def _glob_to_regex(pattern: str) -> str:
    """Translate a .gitignore glob pattern into a regex fragment."""
    out, i, n = [], 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == '*':
            if pattern.startswith('**/', i):
                out.append('(?:.*/)?')
                i += 3
                continue
            if pattern.startswith('**', i):
                out.append('.*')
                i += 2
                continue
            out.append('[^/]*')
        elif c == '?':
            out.append('[^/]')
        elif c == '[':
            j = i + 1
            if j < n and pattern[j] in '!^':
                j += 1
            if j < n and pattern[j] == ']':
                j += 1
            while j < n and pattern[j] != ']':
                j += 1
            if j >= n:
                out.append(re.escape(c))
            else:
                body = pattern[i + 1:j].replace('\\', '\\\\')
                if body[0] in '!^':
                    body = '^' + body[1:]
                out.append(f'[{body}]')
                i = j
        elif c == '\\' and i + 1 < n:
            i += 1
            out.append(re.escape(pattern[i]))
        else:
            out.append(re.escape(c))
        i += 1
    return ''.join(out)


def _load_gitignore(directory: Path) -> list:
    """Parse <directory>/.gitignore into (base_dir, regex, negate, dir_only) rules."""
    gitignore = directory / '.gitignore'
    if not gitignore.is_file():
        return []

    rules = []
    for line in gitignore.read_text(encoding='utf-8', errors='replace').splitlines():
        line = line.rstrip()
        if not line or line.startswith('#'):
            continue
        negate = line.startswith('!')
        if negate:
            line = line[1:]
        dir_only = line.endswith('/')
        line = line.rstrip('/')
        if not line:
            continue
        anchored = '/' in line           # patterns containing '/' are relative to the .gitignore dir
        line = line.lstrip('/')
        prefix = '' if anchored else '(?:.*/)?'
        regex = re.compile(prefix + _glob_to_regex(line))
        rules.append((directory, regex, negate, dir_only))
    return rules


def _is_ignored(entry: Path, is_dir: bool, rules: list) -> bool:
    """Apply gitignore rules in order; the last matching rule wins."""
    ignored = False
    for base_dir, regex, negate, dir_only in rules:
        if dir_only and not is_dir:
            continue
        if regex.fullmatch(entry.relative_to(base_dir).as_posix()):
            ignored = not negate
    return ignored


def collect_files(path: Path, base: Path = None) -> List[Tuple[str, bytes]]:
    """
    Recursively collect all files under a directory.
    Filenames are stored as relative paths (e.g. 'src/main.py')
    so the directory structure is preserved on unpack.

    Skips files and folders whose name starts with '.', as well as
    anything matched by .gitignore files found along the way.
    """

    if base is None:
        base = path.parent  # store paths relative to the folder's parent

    file_list = []

    def walk(directory: Path, rules: list):
        rules = rules + _load_gitignore(directory)
        for entry in sorted(directory.iterdir()):  # sorted for deterministic order
            if entry.name.startswith('.'):
                continue
            is_dir = entry.is_dir()
            if _is_ignored(entry, is_dir, rules):
                continue
            if is_dir:
                walk(entry, rules)
            elif entry.is_file():
                rel_name = entry.relative_to(base).as_posix()  # forward slashes always
                file_list.append((rel_name, entry.read_bytes()))

    walk(path, [])
    return file_list


def _git(*args: str, cwd: Path = None) -> str:
    try:
        result = subprocess.run(
            ['git', *args], cwd=cwd, capture_output=True, check=True,
        )
    except FileNotFoundError:
        sys.exit('Error: git executable not found')
    except subprocess.CalledProcessError as e:
        sys.exit(f'Error: git {" ".join(args)} failed: '
                 f'{e.stderr.decode("utf-8", errors="replace").strip()}')
    return result.stdout.decode('utf-8', errors='replace')


def collect_git_files(pathspecs: List[str], ref: str) -> List[Tuple[str, bytes]]:
    """
    Collect new (untracked, not ignored) and changed (added/modified/renamed
    vs. ``ref``, staged or not) files from the git repo containing the first
    given path (or the cwd when no path is given).
    Filenames are stored relative to the repo root to preserve folder structure.
    """
    # Resolve pathspecs to absolute paths so git can run from the target
    # folder (the first existing pathspec) rather than the process cwd.
    abs_specs = [Path(p).resolve() for p in pathspecs]
    base = Path.cwd()
    for p in abs_specs:
        if p.exists():
            base = p if p.is_dir() else p.parent
            break
    specs = ['--', *map(str, abs_specs)] if abs_specs else []

    root = Path(_git('rev-parse', '--show-toplevel', cwd=base).strip())

    # Changed files vs ref (paths printed relative to repo root)
    has_ref = subprocess.run(
        ['git', 'rev-parse', '--verify', '--quiet', f'{ref}^{{commit}}'],
        capture_output=True, cwd=base,
    ).returncode == 0
    if has_ref:
        changed = _git('diff', '--name-only', '-z', '--diff-filter=ACMRT', ref, *specs, cwd=base)
    elif ref == 'HEAD':
        # Fresh repo without commits: every tracked (staged) file is new
        changed = _git('ls-files', '--full-name', '-z', *specs, cwd=base)
    else:
        sys.exit(f'Error: unknown git ref: {ref}')

    untracked = _git('ls-files', '--others', '--exclude-standard', '--full-name', '-z', *specs, cwd=base)

    names = sorted({n for n in (changed + untracked).split('\0') if n})
    file_list = []
    for name in names:
        p = root / name
        if p.is_file():  # skip submodules / files deleted in the worktree
            file_list.append((name, p.read_bytes()))
    return file_list


def cmd_pack(args):
    file_list: List[Tuple[str, bytes]] = []

    if args.git:
        pathspecs = [f for f in (args.files or []) if f != '-']
        file_list.extend(collect_git_files(pathspecs, args.git_ref))
        if not file_list:
            sys.exit('Error: no new or changed files found in git repo')
        args.files = ['-'] if '-' in (args.files or []) else []

    for path in (args.files or []):
        if path == '-':
            file_list.append(('stdin', sys.stdin.buffer.read()))
        else:
            p = Path(path)
            if not p.exists():
                sys.exit(f'Error: path not found: {path}')
            if p.is_dir():
                collected = collect_files(p)
                if not collected:
                    sys.exit(f'Error: directory is empty: {path}')
                file_list.extend(collected)
            else:
                file_list.append((p.name, p.read_bytes()))

    if args.text:
        file_list.append(('text.txt', args.text.encode('utf-8')))

    if not file_list:
        sys.exit('Error: no input. Specify files/folders, use - for stdin, or --text "..."')

    result     = pack_files(file_list)
    total_orig = sum(len(d) for _, d in file_list)
    total_enc  = len(result)

    print(result)

    print(
        f'\n[PZIP] {len(file_list)} file(s) packed\n'
        f'       original : {_size_str(total_orig)} ({total_orig:,} bytes)\n'
        f'       encoded  : {_size_str(total_enc)} ({total_enc:,} chars)\n'
        f'       ratio    : {total_enc / max(total_orig, 1):.1%} of original',
        file=sys.stderr,
    )
    print('       files    :', file=sys.stderr)
    for name, data in file_list:
        print(f'         {name}  ({_size_str(len(data))})', file=sys.stderr)


def _size_str(n: int) -> str:
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024:
            return f'{n:.1f} {unit}' if unit != 'B' else f'{n} B'
        n /= 1024
    return f'{n:.1f} TB'


def cmd_unpack(args):
    if args.input:
        p = Path(args.input)
        if not p.is_file():
            sys.exit(f'Error: file not found: {args.input}')
        raw = p.read_bytes()
        # PowerShell '>' redirection writes UTF-16 with a BOM
        encoding = 'utf-16' if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else 'utf-8-sig'
        pzip_str = raw.decode(encoding, errors='replace')
    else:
        print('[PZIP] Paste your PZIP block below, then press Ctrl+D (Unix) or Ctrl+Z Enter (Windows):',
              file=sys.stderr)
        pzip_str = sys.stdin.read()

    # Drop blank lines (e.g. extra line breaks from Windows <-> Unix copy/paste)
    pzip_str = '\n'.join(line for line in pzip_str.splitlines() if line.strip())

    try:
        files = unpack_string(pzip_str)
    except ValueError as e:
        sys.exit(f'Error: {e}')

    out_dir = Path(args.output or '.')
    out_dir.mkdir(parents=True, exist_ok=True)

    for name, data in files:
        dest = out_dir / name
        dest.parent.mkdir(parents=True, exist_ok=True) 
        dest.write_bytes(data)
        print(f'  extracted: {dest}  ({_size_str(len(data))})')

    print(f'\n[PZIP] {len(files)} file(s) extracted to {out_dir.resolve()}', file=sys.stderr)


def cmd_info(args):
    print('[PZIP] Paste your PZIP block below, then Ctrl+D / Ctrl+Z Enter:',
          file=sys.stderr)
    try:
        print(archive_info(sys.stdin.read()))
    except ValueError as e:
        sys.exit(f'Error: {e}')


def main():
    parser = argparse.ArgumentParser(
        prog='pzip',
        description='PZIP Printable ZIP: copy-paste friendly compression',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent('''\
            Examples:
              python pzip.py pack script.py config.json
              python pzip.py pack --text "Hello, World!"
              python pzip.py pack --git
              python pzip.py pack --git --git-ref main src/
              echo "some data" | python pzip.py pack -
              python pzip.py unpack
              python pzip.py unpack -o ./restored
              python pzip.py unpack input.txt -o ./restored
              python pzip.py info
        '''),
    )
    sub = parser.add_subparsers(dest='command', required=True)

    # pack
    pk = sub.add_parser('pack', help='Compress files → PZIP string on stdout')
    pk.add_argument('files', nargs='*', metavar='FILE',
                    help='Files to compress (use - for stdin)')
    pk.add_argument('--text', '-t', metavar='TEXT',
                    help='Compress a text string directly')
    pk.add_argument('--git', '-g', action='store_true',
                    help='Pack only new (untracked) and changed files of the current git repo; '
                         'FILE arguments become pathspecs limiting the selection. '
                         'Paths are stored relative to the repo root')
    pk.add_argument('--git-ref', metavar='REF', default='HEAD',
                    help='With --git: compare against this commit/branch (default: HEAD)')
    pk.set_defaults(func=cmd_pack)

    # unpack
    up = sub.add_parser('unpack', help='Decompress PZIP from stdin or a file or files')
    up.add_argument('input', nargs='?', metavar='FILE',
                    help='File containing the PZIP block (default: read from stdin)')
    up.add_argument('-o', '--output', metavar='DIR',
                    help='Output directory (default: current dir)')
    up.set_defaults(func=cmd_unpack)

    # info
    inf = sub.add_parser('info', help='List archive contents without extracting')
    inf.set_defaults(func=cmd_info)

    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()

