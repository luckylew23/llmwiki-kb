#!/usr/bin/env python3
"""质量门禁 hook：安装、保护已有 hook、ERROR 拦截与 post-commit 增量刷新。"""
import os, shutil, subprocess, sys, tempfile
from argparse import Namespace
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kb

root = tempfile.mkdtemp(prefix='kb_hook_')
idx = os.path.join(root, 'idx')
try:
    subprocess.run(['git', 'init', '-q', root], check=True)
    subprocess.run(['git', '-C', root, 'config', 'user.name', 'Test'], check=True)
    subprocess.run(['git', '-C', root, 'config', 'user.email', 'test@example.com'], check=True)
    doc = os.path.join(root, 'note.md')
    with open(doc, 'w', encoding='utf-8') as f:
        f.write('---\ntitle: Test\nstatus: active\ntype: stable\nupdated: 2027-01-01\n---\n正文\n')
    kb.do_build(root, '.md', 'hash', reindex=True, explicit=idx, quiet=True)
    args = Namespace(root=root, index_dir=idx, force=False)
    kb.cmd_hook(args)
    for hook in ('pre-commit', 'post-commit'):
        assert os.access(os.path.join(root, '.git/hooks', hook), os.X_OK)
    subprocess.run(['git', '-C', root, 'add', 'note.md'], check=True)
    subprocess.run(['git', '-C', root, 'commit', '-qm', 'valid'], check=True,
                   env={**os.environ, 'PATH': os.path.dirname(sys.executable)+':'+os.environ['PATH']})
    assert kb.load_index(root, idx)
    # Invalid type is an ERROR and pre-commit must stop the commit.
    with open(doc, 'w', encoding='utf-8') as f:
        f.write('---\ntitle: Test\nstatus: active\ntype: unknown\nupdated: 2027-01-01\n---\n正文\n')
    subprocess.run(['git', '-C', root, 'add', 'note.md'], check=True)
    p = subprocess.run(['git', '-C', root, 'commit', '-qm', 'invalid'], capture_output=True,
                       env={**os.environ, 'PATH': os.path.dirname(sys.executable)+':'+os.environ['PATH']})
    assert p.returncode != 0, p.stdout.decode()
    # Existing hooks are preserved unless explicitly forced.
    with open(os.path.join(root, '.git/hooks/pre-commit'), 'a', encoding='utf-8') as f:
        f.write('# user extension\n')
    kb.cmd_hook(args)
    with open(os.path.join(root, '.git/hooks/pre-commit'), encoding='utf-8') as f:
        assert '# user extension' in f.read()
    print('结论：通过 ✓')
finally:
    shutil.rmtree(root, ignore_errors=True)
