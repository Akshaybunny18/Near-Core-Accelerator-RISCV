#!/usr/bin/env python3
"""
simrun.py -- run programs on the Fife+ATX Bluesim model (run inside WSL/Linux).

  python3 scripts/simrun.py tests          # run functional tests (build/tests/tests.json)
  python3 scripts/simrun.py one X.memhex32 [VAR=val ...]
"""
import json
import os
import re
import subprocess
import sys

PROJ = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
BUILD = os.path.join(PROJ, 'fife_atx', 'Build', 'Fife')
EXE = os.path.join(BUILD, 'exe_Fife_RV32_bsim')


def run(hexpath, env=None, timeout=600, extra_args=()):
    e = dict(os.environ)
    bsc_bin = os.path.expanduser('~/tools/bsc-2026.07.1-ubuntu-24.04/bin')
    e['PATH'] = bsc_bin + ':' + e.get('PATH', '')
    e['MEMHEX32'] = os.path.abspath(hexpath)
    for k, v in (env or {}).items():
        e[k] = str(v)
    try:
        p = subprocess.run([EXE] + list(extra_args), cwd=BUILD, env=e, timeout=timeout,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        out, rc = p.stdout, p.returncode
    except subprocess.TimeoutExpired as te:
        out = te.stdout.decode() if isinstance(te.stdout, bytes) else (te.stdout or '')
        rc = 'TIMEOUT'
    results = {}
    for m in re.finditer(r'^RESULT (\d+) (\d+)$', out, re.M):
        results[int(m.group(1))] = int(m.group(2))
    status = 'PASS' if 'GPIO tohost PASS' in out else (
        'FAIL(%s)' % re.search(r'FAIL on testnum (\d+)', out).group(1)
        if 'FAIL on testnum' in out else 'NO-RESULT(rc=%s)' % rc)
    return {'status': status, 'results': results, 'out': out}


def run_tests():
    man = json.load(open(os.path.join(PROJ, 'build', 'tests', 'tests.json')))
    allok = True
    lines = []
    for t in man:
        r = run(os.path.join(PROJ, t['hex']), t['env'])
        bad = []
        for k, v in t['expect'].items():
            got = r['results'].get(int(k))
            if got != v:
                bad.append('tag %s: expected %s got %s' % (k, v, got))
        ok = (r['status'] == 'PASS') and not bad
        allok &= ok
        res = ' '.join('%d=%d' % kv for kv in sorted(r['results'].items()))
        line = '%-22s %-6s %-14s env=%s  results: %s' % (
            t['name'], 'OK' if ok else 'FAILED', r['status'], t['env'], res)
        print(line)
        lines.append(line)
        for b in bad:
            print('      ' + b)
            lines.append('      ' + b)
        if not ok and r['status'] != 'PASS':
            print('\n'.join(r['out'].splitlines()[-15:]))
    os.makedirs(os.path.join(PROJ, 'results'), exist_ok=True)
    open(os.path.join(PROJ, 'results', 'functional_tests.txt'), 'w').write('\n'.join(lines) + '\n')
    print('ALL TESTS PASSED' if allok else 'SOME TESTS FAILED')
    return allok


if __name__ == '__main__':
    if sys.argv[1] == 'tests':
        sys.exit(0 if run_tests() else 1)
    elif sys.argv[1] == 'one':
        env = dict(a.split('=', 1) for a in sys.argv[3:] if '=' in a)
        args = [a for a in sys.argv[3:] if a.startswith('+')]
        r = run(sys.argv[2], env, extra_args=args)
        print(r['out'])
        print(r['status'], r['results'])
