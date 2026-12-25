#!/usr/bin/env python3
"""Tier 2 of the PR clone rule: a partial, shallow, sparse clone that only holds what the change touches.

  sparse_clone.py OWNER/REPO experiments/<name> [PATH ...] [--branch B] [--max-kb N]

  No PATH  = text-complete (THE default, Tiger 2026-11-28: every PR worker clones this way, no scope judgment needed): every text file, minus binary assets (png, gif, video, fonts, archives...)
             and minus any file larger than --max-kb (default 256). The agent sees the whole code base, so
             tools/scope_check.py can grep every reference. What was left out is listed in
             .git/pilot-excluded.json and in the printed report: nothing is dropped silently.
  PATH ...  = only those paths (huge repos whose text part is still too large; scope is then NOT complete).

What text-complete leaves out can be fetched later, on demand, with a stated reason (empty reason = refused,
every call appends one line to state/clone_log.jsonl):
  sparse_clone.py fetch-history --dir D --reason WHY (--depth N | --unshallow) [--paths P ...] [--branch B]
        deepen the history (commits and trees only, blobs stay lazy); never done by default.
  sparse_clone.py fetch-path --dir D --reason WHY PATH [PATH ...]
        add exactly these files or directories (a screenshot, a fixture, a file over --max-kb) to the checkout.

What it does (all built-in git, no extra tool):
  git clone --filter=blob:none --depth 1 --no-tags --single-branch --sparse --no-checkout URL DIR
  git sparse-checkout set --no-cone /PATH...       (anchored at repo root; directories need a trailing slash, e.g. docs/)
  git checkout                                     (downloads only the blobs for those paths)
  git config core.hooksPath .git/hooks             (global ai-sync hooks must not run in other people's clones)

Binary assets (png, gif, fixtures) outside PATH are never downloaded. Later `git sparse-checkout add`
brings in more paths; git fetches the missing blobs on demand. DIR must be inside experiments/ so
`prune_experiments.py --finish DIR` can clean it up. Prints a one-line JSON report.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent

# This Mac's global git config declares the git-lfs filters (process/smudge, required=true) but git-lfs is not installed,
# so any checkout of a repo with LFS-tracked paths fails: slot A 2026-12-08 10:34 could not check out current
# BoundaryML/baml ("git-lfs filter-process: git-lfs: command not found") and tried to defer a patched candidate.
# A text-complete copy never needs LFS content: without git-lfs, keep the pointer files. Every git call below inherits this.
if __import__('shutil').which('git-lfs') is None:
    _n = int(os.environ.get('GIT_CONFIG_COUNT', '0') or 0)
    for _k, _v in (('filter.lfs.process', ''), ('filter.lfs.smudge', 'cat'), ('filter.lfs.clean', 'cat'), ('filter.lfs.required', 'false')):
        os.environ['GIT_CONFIG_KEY_%d' % _n] = _k
        os.environ['GIT_CONFIG_VALUE_%d' % _n] = _v
        _n += 1
    os.environ['GIT_CONFIG_COUNT'] = str(_n)


def git(*args, cwd=None):
    p = subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError('git %s failed: %s' % (' '.join(args[:2]), (p.stderr or p.stdout).strip()[:400]))
    return p.stdout


def anchor(paths):
    """No-cone patterns are gitignore-style: 'README.md' matches at ANY depth. Anchor to the repo root.
    A directory needs a trailing slash ('examples/foo/'); a file does not."""
    return [p if p.startswith('/') else '/' + p.lstrip('./') if p.startswith('./') else '/' + p for p in paths]


BINARY_EXT = {
    'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'ico', 'tif', 'tiff', 'psd', 'heic', 'avif',
    'mp4', 'mov', 'avi', 'mkv', 'webm', 'mp3', 'wav', 'ogg', 'flac', 'm4a',
    'pdf', 'zip', 'gz', 'tgz', 'bz2', 'xz', '7z', 'rar', 'jar', 'war', 'whl', 'egg',
    'woff', 'woff2', 'ttf', 'otf', 'eot', 'exe', 'dll', 'so', 'dylib', 'a', 'o', 'class', 'pyc',
    'bin', 'dat', 'db', 'sqlite', 'sqlite3', 'onnx', 'pt', 'pth', 'ckpt', 'safetensors', 'parquet', 'npy', 'npz',
    'glb', 'gltf', 'fbx', 'obj', 'blend', 'wasm',
}
MAX_SPECIFIC = 3000   # explicit per-file exclusions beyond this are not written (the report says so)


def ext_of(path):
    name = path.rsplit('/', 1)[-1]
    return name.rsplit('.', 1)[-1].lower() if '.' in name else ''


def tree_sizes(repo, branch=None):
    """{path: size} from the GitHub tree API (no blob download). None when unavailable or truncated."""
    if '/' not in repo or '://' in repo or repo.startswith('git@'):
        return None
    p = subprocess.run(['gh', 'api', 'repos/%s/git/trees/%s?recursive=1' % (repo, branch or 'HEAD')],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return None
    try:
        d = json.loads(p.stdout)
    except ValueError:
        return None
    if d.get('truncated'):
        return None
    return {e['path']: e.get('size', 0) for e in d['tree'] if e['type'] == 'blob'}


def glob_escape(path):
    return re.sub(r'([\\*?\[\]!#])', r'\\\1', path)


def plan_text_complete(paths, sizes, max_kb):
    """Return (patterns, excluded) where excluded = list of {path, why, size}.
    paths: every file name in the tree (from `git ls-tree -r --name-only`, no blobs needed);
    sizes: {path: size} or None (then only extension rules apply and big files cannot be told apart)."""
    excluded, specific = [], []
    for path in paths:
        sz = (sizes or {}).get(path)
        if ext_of(path) in BINARY_EXT:
            excluded.append({'path': path, 'why': 'binary', 'size': sz})
        elif sz is not None and sz > max_kb * 1024:
            excluded.append({'path': path, 'why': 'big', 'size': sz})
            specific.append(path)
    patterns = ['/*']
    patterns += ['!*.%s' % e for e in sorted(BINARY_EXT)]
    patterns += ['!/' + glob_escape(p) for p in specific[:MAX_SPECIFIC]]
    return patterns, excluded


def du_kb(path):
    p = subprocess.run(['du', '-sk', path], capture_output=True, text=True)
    return int(p.stdout.split()[0]) if p.returncode == 0 else -1


def main(argv=None):
    first = (sys.argv[1:] if argv is None else argv)[:1]
    if first and first[0] in ('fetch-history', 'fetch-path'):
        return fetch_main(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('repo', help='OWNER/NAME or a full clone URL')
    ap.add_argument('dest')
    ap.add_argument('paths', nargs='*', help='only these paths (relative to repo root); none = text-complete')
    ap.add_argument('--max-kb', type=int, default=256, help='text-complete: leave out files larger than this')
    ap.add_argument('--branch')
    ap.add_argument('--root', default=str(HERE / 'experiments'))
    a = ap.parse_args(argv)

    root = os.path.realpath(a.root)
    dest = os.path.realpath(a.dest)
    if not dest.startswith(root + os.sep):
        print('error: dest must be inside %s' % root, file=sys.stderr)
        return 2
    if os.path.exists(dest):
        print('error: %s already exists' % dest, file=sys.stderr)
        return 2
    url = a.repo if '://' in a.repo or a.repo.startswith('git@') else 'https://github.com/%s.git' % a.repo
    try:
        cmd = ['clone', '--filter=blob:none', '--depth', '1', '--no-tags', '--single-branch',
               '--sparse', '--no-checkout']
        if a.branch:
            cmd += ['--branch', a.branch]
        git(*cmd, url, dest)
        excluded, sizes_known = [], None
        if a.paths:
            git('sparse-checkout', 'set', '--no-cone', *anchor(a.paths), cwd=dest)
        else:
            names = [n for n in git('ls-tree', '-r', '--name-only', 'HEAD', cwd=dest).splitlines() if n]
            sizes = tree_sizes(a.repo, a.branch)
            sizes_known = sizes is not None
            patterns, excluded = plan_text_complete(names, sizes, a.max_kb)
            # patterns go through stdin: thousands of per-file exclusions do not fit on a command line
            p_ = subprocess.run(['git', 'sparse-checkout', 'set', '--no-cone', '--stdin'], cwd=dest,
                                input='\n'.join(patterns) + '\n', capture_output=True, text=True)
            if p_.returncode != 0:
                raise RuntimeError('git sparse-checkout set failed: %s' % p_.stderr.strip()[:300])
        git('checkout', cwd=dest)
        with open(os.path.join(dest, '.git', 'pilot-excluded.json'), 'w') as f:
            json.dump({'mode': 'paths' if a.paths else 'text-complete', 'max_kb': a.max_kb,
                       'paths': a.paths, 'sizes_known': sizes_known, 'excluded': excluded[:20000]}, f)
        # --single-branch maps only the cloned branch, so a pushed branch would leave no origin/<branch> ref and
        # prune_experiments.py --finish would call it 'unpushed commits' forever. Widen the mapping (downloads nothing).
        git('config', 'remote.origin.fetch', '+refs/heads/*:refs/remotes/origin/*', cwd=dest)
        git('config', 'core.hooksPath', os.path.join(dest, '.git', 'hooks'), cwd=dest)
        files = [f for f in git('ls-files', cwd=dest).splitlines() if f]
        on_disk = sum(1 for _ in (p for p in Path(dest).rglob('*') if p.is_file() and '.git' not in p.parts))
        out = {'dest': dest, 'files_in_index': len(files), 'files_on_disk': on_disk,
               'size_kb': du_kb(dest), 'git_dir_kb': du_kb(os.path.join(dest, '.git')),
               'status_clean': git('status', '--porcelain', cwd=dest).strip() == '',
               'mode': 'paths' if a.paths else 'text-complete',
               'complete_scope': not a.paths,
               'excluded_files': len(excluded),
               'excluded_binary': sum(1 for e in excluded if e['why'] == 'binary'),
               'excluded_big_text': sum(1 for e in excluded if e['why'] == 'big'),
               'excluded_bytes_known': sum(e['size'] or 0 for e in excluded),
               'sizes_known': sizes_known}
        print(json.dumps(out))
        _log_clone(out, a)
        return 0
    except RuntimeError as e:
        print('error: %s' % e, file=sys.stderr)
        return 3


def _log_home():
    """The checkout whose state/ postflight reads: the main one. A clone made from a worktree used to write to
    that worktree's own state/ and was never counted (T-20261208-92); the git common dir leads back to the main
    checkout. Not a git checkout, or any failure: HERE."""
    try:
        out = subprocess.run(['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'], cwd=str(HERE),
                             capture_output=True, text=True, timeout=10)
        common = Path(out.stdout.strip())
        if out.returncode == 0 and common.name == '.git' and common.parent.is_dir():
            return common.parent
    except (OSError, subprocess.SubprocessError):
        pass
    return HERE


def _append_log(line):
    """One line in state/clone_log.jsonl (postflight reads it: watches pr-worker-*.toml). A log failure never
    fails the clone or the fetch."""
    try:
        import datetime as dt
        d = _log_home() / 'state'
        d.mkdir(exist_ok=True)
        line = dict({'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')}, **line)
        with open(d / 'clone_log.jsonl', 'a') as f:
            f.write(json.dumps(line, ensure_ascii=False) + '\n')
    except OSError as e:
        # still never fails the clone, but says so: a silent drop hid the broken state/ link for days (T-20261204-100)
        print('warning: clone log not written (%s): %s' % (_log_home() / 'state', e), file=sys.stderr)


def _log_clone(out, a):
    _append_log({'kind': 'clone', 'repo': a.repo, 'dest': os.path.basename(out['dest']), 'mode': out['mode'],
                 'complete_scope': out['complete_scope'], 'size_kb': out['size_kb'],
                 'excluded_files': out['excluded_files'], 'status_clean': out['status_clean']})


# ---------- on demand: what text-complete leaves out ----------
MIN_REASON = 5


def _need_reason(reason):
    if len((reason or '').strip()) < MIN_REASON:
        raise ValueError('--reason is required (at least %d characters): say why this is fetched' % MIN_REASON)
    return reason.strip()


def _clone_meta(d):
    """The record sparse_clone.py wrote at clone time; its absence means this is not one of our clones."""
    try:
        with open(os.path.join(d, '.git', 'pilot-excluded.json')) as f:
            return json.load(f)
    except (OSError, ValueError):
        raise ValueError('%s was not made by sparse_clone.py (no .git/pilot-excluded.json)' % d)


def _files_on_disk(d):
    out = set()
    for root, dirs, files in os.walk(d):
        dirs[:] = [x for x in dirs if x != '.git']
        for f in files:
            out.add(os.path.relpath(os.path.join(root, f), d))
    return out


def _base_branch(d):
    r = subprocess.run(['git', '-C', d, 'symbolic-ref', '--short', 'refs/remotes/origin/HEAD'],
                       capture_output=True, text=True)
    name = r.stdout.strip()
    return name[len('origin/'):] if name.startswith('origin/') else 'main'


def _clone_facts(d, meta):
    url = subprocess.run(['git', '-C', d, 'config', 'remote.origin.url'], capture_output=True, text=True).stdout.strip()
    return {'repo': url, 'dir': os.path.basename(d), 'mode': meta.get('mode'),
            'complete_scope': meta.get('mode') == 'text-complete'}


def fetch_history(a):
    reason = _need_reason(a.reason)
    d = os.path.realpath(a.dir)
    meta = _clone_meta(d)
    if not a.unshallow and (a.depth is None or a.depth < 1):
        raise ValueError('--depth must be 1 or more (or --unshallow); the default is never to deepen')
    shallow_before = git('rev-parse', '--is-shallow-repository', cwd=d).strip() == 'true'
    n0 = int(git('rev-list', '--count', 'HEAD', cwd=d).strip())
    kb0 = du_kb(os.path.join(d, '.git'))
    branch = a.branch or _base_branch(d)
    spec = '+refs/heads/%s:refs/remotes/origin/%s' % (branch, branch)   # one branch only: the refspec is wide
    if a.unshallow:
        git('fetch', '--unshallow', 'origin', spec, cwd=d)
    else:
        git('fetch', '--deepen=%d' % a.depth, 'origin', spec, cwd=d)
    n1 = int(git('rev-list', '--count', 'HEAD', cwd=d).strip())
    per_path = {p: len([x for x in git('log', '--oneline', '-n', '20', '--', p, cwd=d).splitlines() if x])
                for p in a.paths}
    out = {'kind': 'history', 'branch': branch, 'depth': 'full' if a.unshallow else a.depth,
           'shallow_before': shallow_before,
           'shallow_after': git('rev-parse', '--is-shallow-repository', cwd=d).strip() == 'true',
           'commits_before': n0, 'commits_after': n1, 'commits_added': n1 - n0,
           'git_dir_kb_before': kb0, 'git_dir_kb_after': du_kb(os.path.join(d, '.git')),
           'log_commits_per_path': per_path,
           'status_clean': git('status', '--porcelain', cwd=d).strip() == '', 'reason': reason, 'paths': a.paths}
    _append_log(dict(_clone_facts(d, meta), **out))
    return out


def fetch_path(a):
    reason = _need_reason(a.reason)
    d = os.path.realpath(a.dir)
    meta = _clone_meta(d)
    before = _files_on_disk(d)
    p = subprocess.run(['git', 'sparse-checkout', 'add', '--stdin'], cwd=d, input='\n'.join(anchor(a.paths)) + '\n',
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError('git sparse-checkout add failed: %s' % p.stderr.strip()[:300])
    new = sorted(_files_on_disk(d) - before)
    size = sum(os.path.getsize(os.path.join(d, f)) for f in new)
    out = {'kind': 'path', 'paths': a.paths, 'files_added': len(new), 'bytes_added': size, 'new_files': new[:50],
           'status_clean': git('status', '--porcelain', cwd=d).strip() == '', 'reason': reason, 'ok': bool(new)}
    if new:
        meta.setdefault('fetched', []).append({'paths': a.paths, 'reason': reason, 'files': len(new)})
        with open(os.path.join(d, '.git', 'pilot-excluded.json'), 'w') as f:
            json.dump(meta, f)
    _append_log(dict(_clone_facts(d, meta), **{k: v for k, v in out.items() if k != 'new_files'}))
    if not new:
        raise RuntimeError('nothing fetched: the path is not in the tree, or it is already on disk')
    return out


def fetch_main(argv):
    ap = argparse.ArgumentParser(prog='sparse_clone.py')
    sub = ap.add_subparsers(dest='cmd', required=True)
    h = sub.add_parser('fetch-history', help='deepen the history of a text-complete clone')
    h.add_argument('--dir', required=True)
    g = h.add_mutually_exclusive_group(required=True)
    g.add_argument('--depth', type=int)
    g.add_argument('--unshallow', action='store_true')
    h.add_argument('--paths', nargs='*', default=[], help='report the log length of these files afterwards')
    h.add_argument('--branch')
    h.add_argument('--reason', default='')
    f = sub.add_parser('fetch-path', help='add exact files or directories to the checkout')
    f.add_argument('--dir', required=True)
    f.add_argument('--reason', default='')
    f.add_argument('paths', nargs='+')
    a = ap.parse_args(argv)
    try:
        out = fetch_history(a) if a.cmd == 'fetch-history' else fetch_path(a)
        print(json.dumps(out, ensure_ascii=False))
        return 0
    except ValueError as e:
        print('error: %s' % e, file=sys.stderr)
        return 2
    except RuntimeError as e:
        print('error: %s' % e, file=sys.stderr)
        return 3


if __name__ == '__main__':
    sys.exit(main())
