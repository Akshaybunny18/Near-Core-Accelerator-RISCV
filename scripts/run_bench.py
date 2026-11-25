#!/usr/bin/env python3
"""
run_bench.py -- run all benchmark configurations (build/bench/bench.json)
on the Fife+ATX Bluesim model, in parallel, and write results/bench.csv.
Run inside WSL/Linux after:  python3 sw/gen_bench.py
"""
import csv
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(__file__))
from simrun import run, PROJ   # noqa: E402

JOBS = int(os.environ.get('JOBS', '6'))


def one(r):
    res = run(os.path.join(PROJ, r['hex']), r['env'], timeout=900)
    cyc = res['results'].get(1)
    ck = res['results'].get(2)
    ok = (res['status'] == 'PASS') and (ck == r['checksum'])
    return dict(bench=r['bench'], name=r['name'], **r['params'],
                env=' '.join('%s=%s' % kv for kv in sorted(r['env'].items())),
                cycles=cyc, checksum=ck, expected=r['checksum'],
                status=res['status'], ok=ok)


def main():
    runs = json.load(open(os.path.join(PROJ, 'build', 'bench', 'bench.json')))
    only = sys.argv[1:]
    if only:
        runs = [r for r in runs if r['bench'] in only]
    with ThreadPoolExecutor(JOBS) as ex:
        rows = list(ex.map(one, runs))
    keys = []
    for r in rows:
        for k in r:
            if k not in keys:
                keys.append(k)
    os.makedirs(os.path.join(PROJ, 'results'), exist_ok=True)
    tag = ('_' + '_'.join(only)) if only else ''
    path = os.path.join(PROJ, 'results', 'bench%s.csv' % tag)
    with open(path, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    bad = [r for r in rows if not r['ok']]
    print('%d runs, %d failed -> %s' % (len(rows), len(bad), path))
    for r in bad[:20]:
        print('  FAILED', r['name'], r['env'], r['status'], 'ck', r['checksum'], 'exp', r['expected'])


if __name__ == '__main__':
    main()
