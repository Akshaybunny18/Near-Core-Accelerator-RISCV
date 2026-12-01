#!/usr/bin/env python3
"""plot_results.py -- figures for the report from results/*.csv (needs matplotlib)."""
import csv
import os
from collections import defaultdict

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt  # noqa: E402

PROJ = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
FIGS = os.path.join(PROJ, 'report', 'figs')
os.makedirs(FIGS, exist_ok=True)

MODES = ['atx.b', 'atx.ns', 'atx.nb', 'atx.nbd']
LABEL = {'atx.b': 'B (blocking)', 'atx.ns': 'NS (non-spec, decoupled)',
         'atx.nb': 'NB (spec, in-order compl.)', 'atx.nbd': 'NBD (spec, decoupled)',
         'core': 'core-only'}
# validated categorical palette (slots 1-4, light surface)
COLOR = {'atx.b': '#2a78d6', 'atx.ns': '#eb6834', 'atx.nb': '#1baf7a', 'atx.nbd': '#eda100',
         'core': '#52514e'}
MARK = {'atx.b': 'o', 'atx.ns': 's', 'atx.nb': '^', 'atx.nbd': 'D', 'core': 'x'}
LS = {'atx.b': '-', 'atx.ns': '-', 'atx.nb': '--', 'atx.nbd': '--', 'core': ':'}
SURFACE, INK, INK2, GRID = '#fcfcfb', '#0b0b0b', '#52514e', '#e4e3df'

plt.rcParams.update({
    'font.size': 9, 'axes.edgecolor': INK2, 'axes.labelcolor': INK, 'xtick.color': INK2,
    'ytick.color': INK2, 'axes.grid': True, 'grid.color': GRID, 'grid.linewidth': 0.6,
    'axes.spines.top': False, 'axes.spines.right': False, 'figure.facecolor': SURFACE,
    'axes.facecolor': SURFACE, 'legend.frameon': False, 'lines.linewidth': 1.6,
    'lines.markersize': 5.5, 'savefig.dpi': 200,
})


def load(name):
    return list(csv.DictReader(open(os.path.join(PROJ, 'results', name))))


def save(fig, name):
    fig.tight_layout()
    fig.savefig(os.path.join(FIGS, name + '.pdf'))
    fig.savefig(os.path.join(FIGS, name + '.png'))
    plt.close(fig)


def line(ax, xs, ys, m, label=True):
    ax.plot(xs, ys, color=COLOR[m], marker=MARK[m], ls=LS[m], label=LABEL[m] if label else None,
            markeredgecolor=SURFACE, markeredgewidth=0.8)


if os.path.exists(os.path.join(PROJ, 'results', 'bench.csv')):
    _all = load('bench.csv')                    # from: run_bench.py (all benchmarks)
    rows = [r for r in _all if r['bench'] != 'b4']
    b4 = [r for r in _all if r['bench'] == 'b4']
else:
    rows = load('bench_b1_b1L_b2_b3.csv')
    b4 = load('bench_b4.csv')

# ---------------- Fig: B1 overlap (cycles/iteration vs K)
fig, axs = plt.subplots(1, 2, figsize=(7.2, 2.8))
for ax, kind, title in zip(axs, ['indep', 'chain'],
                           ['K independent instructions', 'K-long dependent chain']):
    for m in MODES:
        d = sorted((int(r['K']), int(r['cycles']) / 16) for r in rows
                   if r['bench'] == 'b1' and r['kind'] == kind and r['mode'] == m)
        line(ax, [x for x, _ in d], [y for _, y in d], m, label=(kind == 'indep'))
    ax.axhline(40, color=INK2, lw=0.8, ls=':')
    ax.text(64, 41, 'task latency L = 40', color=INK2, ha='right', va='bottom', fontsize=7.5)
    ax.set_title(title, fontsize=9, color=INK)
    ax.set_xlabel('K (core instructions between issue and use)')
    ax.set_ylim(0, None)
axs[0].set_ylabel('cycles per iteration')
axs[0].legend(fontsize=7.5, loc='upper left')
save(fig, 'b1_overlap')

# ---------------- Fig: B1L latency sweep
fig, ax = plt.subplots(figsize=(3.6, 2.8))
for m in MODES:
    d = sorted((int(r['L']), int(r['cycles']) / 16) for r in rows
               if r['bench'] == 'b1L' and r['mode'] == m)
    line(ax, [x for x, _ in d], [y for _, y in d], m)
ax.set_xscale('log', base=2)
ax.set_xticks([5, 10, 20, 40, 80, 160])
ax.get_xaxis().set_major_formatter(matplotlib.ticker.ScalarFormatter())
ax.set_xlabel('accelerator task latency L (cycles)')
ax.set_ylabel('cycles per iteration (K = 16)')
ax.legend(fontsize=7, loc='upper left')
save(fig, 'b1_latency')

# ---------------- Fig: B2 throughput vs engines (grouped bars)
fig, axs = plt.subplots(1, 2, figsize=(7.2, 2.7), sharey=False)
for ax, lat in zip(axs, ['10', '40']):
    engines = ['1', '2', '4']
    w = 0.2
    for i, m in enumerate(MODES):
        ys = [next(int(r['cycles']) for r in rows if r['bench'] == 'b2' and r['lat'] == lat
                   and r['neng'] == ne and r['mode'] == m) for ne in engines]
        xs = [j + (i - 1.5) * (w + 0.02) for j in range(len(engines))]
        ax.bar(xs, ys, width=w, color=COLOR[m], label=LABEL[m], edgecolor=SURFACE, linewidth=1.0)
    ax.set_xticks(range(len(engines)))
    ax.set_xticklabels(['%s engine%s' % (e, '' if e == '1' else 's') for e in engines])
    ax.set_title('memory latency %s cycles' % lat, fontsize=9, color=INK)
    ax.grid(axis='x', visible=False)
axs[0].set_ylabel('cycles for 32 tasks (16 words each)')
h, l = axs[0].get_legend_handles_labels()
fig.legend(h, l, fontsize=7.5, loc='upper center', ncol=4, bbox_to_anchor=(0.5, 1.0))
fig.tight_layout(rect=(0, 0, 1, 0.9))
fig.savefig(os.path.join(FIGS, 'b2_throughput.pdf'))
fig.savefig(os.path.join(FIGS, 'b2_throughput.png'))
plt.close(fig)

# ---------------- Fig: B3 task-size (cycles per element), lat = 10
fig, axs = plt.subplots(1, 2, figsize=(7.2, 2.8), sharey=True)
for ax, code, title in zip(axs, ['simple', 'pipe'],
                           ['simple loop (issue, then use)', 'software-pipelined (2 tasks in flight)']):
    lat = '10'
    core = next(int(r['cycles']) for r in rows if r['bench'] == 'b3' and r['lat'] == lat
                and r['mode'] == 'core') / 1024
    for m in MODES:
        d = sorted((int(r['n']), int(r['cycles']) / 1024) for r in rows
                   if r['bench'] == 'b3' and r['lat'] == lat and r['code'] == code and r['mode'] == m)
        line(ax, [x for x, _ in d], [y for _, y in d], m, label=(code == 'simple'))
    ax.axhline(core, color=COLOR['core'], ls=':', lw=1.2)
    ax.text(256, core * 1.08, 'core-only loop', color=INK2, ha='right', va='bottom', fontsize=7.5)
    ax.set_xscale('log', base=2)
    ax.set_yscale('log')
    ax.set_xticks([1, 4, 16, 64, 256])
    ax.get_xaxis().set_major_formatter(matplotlib.ticker.ScalarFormatter())
    ax.set_xlabel('task size n (words per ATX instruction)')
    ax.set_title(title, fontsize=9, color=INK)
axs[0].set_ylabel('cycles per element (log)')
axs[0].legend(fontsize=7, loc='lower left')
save(fig, 'b3_tasksize')

# ---------------- Fig: B4 CSR kernel speedup vs core-only
fig, axs = plt.subplots(1, 2, figsize=(7.2, 2.8), sharey=True)
lats = ['0', '5', '10', '20', '40']
core = {r['lat']: int(r['cycles']) for r in b4 if r['mode'] == 'core'}
for ax, code, title in zip(axs, ['simple', 'pipe'], ['simple loop', 'software-pipelined loop']):
    for m in MODES:
        ys = [core[l] / next(int(r['cycles']) for r in b4 if r['lat'] == l and r['code'] == code
                              and r['neng'] == '2' and r['mode'] == m) for l in lats]
        line(ax, [int(l) for l in lats], ys, m, label=(code == 'pipe'))
    ax.axhline(1, color=INK2, lw=0.8, ls=':')
    if code == 'simple':
        ax.text(40, 1.12, 'core-only = 1x', color=INK2, ha='right', va='bottom', fontsize=7.5)
    ax.set_xlabel('memory latency (cycles, core and accelerator)')
    ax.set_title(title + ' (2 engines)', fontsize=9, color=INK)
    ax.set_ylim(0, 8)
axs[0].set_ylabel('speedup over core-only')
axs[1].legend(fontsize=7, loc='lower right')
save(fig, 'b4_csr')


def cyc(rs, **kw):
    for r in rs:
        if all(r.get(k) == v for k, v in kw.items()):
            return int(r['cycles'])
    raise KeyError(kw)


# ---------------- Fig: summary -- speedup of each mode over blocking, per benchmark
cases = [
    ('B1 overlap\n(L=40, K=16 indep.)',   lambda m: cyc(rows, bench='b1', mode=m, K='16', kind='indep')),
    ('B2 throughput\n(4 engines, lat 40)', lambda m: cyc(rows, bench='b2', mode=m, neng='4', lat='40')),
    ('B3 tasks of 4 words\n(pipelined, lat 10)', lambda m: cyc(rows, bench='b3', mode=m, n='4', lat='10', code='pipe')),
    ('B4 CSR kernel\n(pipelined, 2 eng., lat 10)', lambda m: cyc(b4, mode=m, code='pipe', neng='2', lat='10')),
]
fig, ax = plt.subplots(figsize=(7.2, 2.9))
w = 0.2
for i, m in enumerate(MODES):
    ys = [f('atx.b') / f(m) for _, f in cases]
    xs = [j + (i - 1.5) * (w + 0.02) for j in range(len(cases))]
    ax.bar(xs, ys, width=w, color=COLOR[m], label=LABEL[m], edgecolor=SURFACE, linewidth=1.0)
    for x, y in zip(xs, ys):
        ax.text(x, y + 0.04, '%.2f' % y, ha='center', va='bottom', fontsize=6.5, color=INK2)
ax.axhline(1, color=INK2, lw=0.8, ls=':')
ax.set_xticks(range(len(cases)))
ax.set_xticklabels([c for c, _ in cases], fontsize=7.5)
ax.set_ylabel('speedup over blocking (atx.b)')
ax.grid(axis='x', visible=False)
ax.set_ylim(0, 3.6)
h, l = ax.get_legend_handles_labels()
fig.legend(h, l, fontsize=7.5, loc='upper center', ncol=4, bbox_to_anchor=(0.5, 1.0))
fig.tight_layout(rect=(0, 0, 1, 0.9))
fig.savefig(os.path.join(FIGS, 'b0_summary.pdf'))
fig.savefig(os.path.join(FIGS, 'b0_summary.png'))
plt.close(fig)

# ---------------- Fig: squash cost (functional test t03), with and without early abort
sq = {}
for line_ in open(os.path.join(PROJ, 'results', 'functional_tests.txt')):
    parts = line_.split()
    if parts and parts[0] in ('t03_squash', 't03_squash_noabort'):
        res = dict(kv.split('=') for kv in line_.split('results:')[1].split())
        sq[parts[0]] = [int(res[str(10 + i)]) for i in range(4)]
fig, ax = plt.subplots(figsize=(3.6, 2.7))
for i, (key, lab, col) in enumerate([('t03_squash', 'abort on (ATX_ABORT=1)', '#2a78d6'),
                                     ('t03_squash_noabort', 'abort off', '#eb6834')]):
    xs = [j + (i - 0.5) * 0.36 for j in range(4)]
    ax.bar(xs, sq[key], width=0.34, color=col, label=lab, edgecolor=SURFACE, linewidth=1.0)
    for x, y in zip(xs, sq[key]):
        ax.text(x, y * 1.15, str(y), ha='center', va='bottom', fontsize=6.5, color=INK2)
ax.set_yscale('log')
ax.set_ylim(10, 8000)
ax.set_xticks(range(4))
ax.set_xticklabels(['B', 'NS', 'NB', 'NBD'])
ax.set_xlabel('mode of the wrong-path ATX (2000-cycle task)')
ax.set_ylabel('cycles until next task done (log)')
ax.grid(axis='x', visible=False)
ax.legend(fontsize=7, loc='upper left')
save(fig, 'squash')

# ---------------- Fig: B3 speedup over core vs task size, at three memory latencies
fig, axs = plt.subplots(1, 3, figsize=(7.2, 2.6), sharey=True)
for ax, lat in zip(axs, ['0', '10', '40']):
    core = cyc(rows, bench='b3', mode='core', lat=lat)
    for m, code in [('atx.b', 'simple'), ('atx.nbd', 'simple'), ('atx.nbd', 'pipe')]:
        d = sorted((int(r['n']), core / int(r['cycles'])) for r in rows
                   if r['bench'] == 'b3' and r['lat'] == lat and r['mode'] == m and r['code'] == code)
        lab = '%s, %s loop' % (LABEL[m].split(' (')[0], 'pipelined' if code == 'pipe' else 'simple')
        pipe = (code == 'pipe')
        ax.plot([x for x, _ in d], [y for _, y in d], color=COLOR[m],
                marker='o' if (pipe or m == 'atx.b') else 'D',
                markerfacecolor=SURFACE if pipe else COLOR[m],
                markeredgecolor=COLOR[m] if pipe else SURFACE, markeredgewidth=1.2 if pipe else 0.8,
                ls='-' if pipe else '--', label=lab)
    ax.axhline(1, color=INK2, lw=0.8, ls=':')
    ax.set_xscale('log', base=2)
    ax.set_yscale('log', base=2)
    ax.set_xticks([1, 4, 16, 64, 256])
    ax.get_xaxis().set_major_formatter(matplotlib.ticker.ScalarFormatter())
    ax.get_yaxis().set_major_formatter(matplotlib.ticker.FormatStrFormatter('%g'))
    ax.set_yticks([0.25, 0.5, 1, 2, 4, 8, 16])
    ax.set_title('memory latency %s' % lat, fontsize=9, color=INK)
    ax.set_xlabel('task size n (words)')
axs[0].set_ylabel('speedup over core-only (log)')
axs[0].legend(fontsize=6.5, loc='lower right', handlelength=3)
save(fig, 'b3_breakeven')

# ---------------- Fig: B4 engine scaling (pipelined code)
fig, ax = plt.subplots(figsize=(3.6, 2.7))
lats = ['0', '5', '10', '20', '40']
corec = {r['lat']: int(r['cycles']) for r in b4 if r['mode'] == 'core'}
for m, ne, ls, lab in [('atx.nbd', '2', '-', 'NBD, 2 engines'),
                       ('atx.nbd', '1', '--', 'NBD, 1 engine'),
                       ('atx.b', '2', '-', 'B, 1 or 2 engines (identical)')]:
    ys = [corec[l] / cyc(b4, mode=m, code='pipe', neng=ne, lat=l) for l in lats]
    hollow = (ne == '1')
    ax.plot([int(l) for l in lats], ys, color=COLOR[m], marker=MARK[m], ls=ls, label=lab,
            markerfacecolor=SURFACE if hollow else COLOR[m],
            markeredgecolor=COLOR[m] if hollow else SURFACE, markeredgewidth=1.2 if hollow else 0.8)
ax.set_xlabel('memory latency (cycles)')
ax.set_ylabel('speedup over core-only')
ax.set_ylim(0, 8)
ax.legend(fontsize=7, loc='lower right', handlelength=3.2)
save(fig, 'b4_engines')

# ---------------- Fig: B5 [MM] matrix multiply on the Part 1 unit, speedup over core
b5 = [r for r in (_all if '_all' in globals() else []) if r['bench'] == 'b5']
if b5:
    fig, axs = plt.subplots(1, 2, figsize=(7.2, 2.8), sharey=True)
    for ax, lat in zip(axs, ['0', '10']):
        core = cyc(b5, mode='core', N='16', lat=lat)
        w = 0.36
        for j, (code, ne, lab, hollow) in enumerate([('simple', '1', 'simple loop, 1 engine', True),
                                                      ('pipe', '2', 'pipelined, 2 engines', False)]):
            ys = [core / cyc(b5, mode=m, code=code, neng=ne, N='16', lat=lat) for m in MODES]
            xs = [i + (j - 0.5) * (w + 0.03) for i in range(len(MODES))]
            for x, y, m in zip(xs, ys, MODES):
                ax.bar(x, y, width=w, color=SURFACE if hollow else COLOR[m], edgecolor=COLOR[m],
                       linewidth=1.4 if hollow else 1.0, hatch='////' if hollow else None,
                       label=lab if m == 'atx.b' else None)
                ax.text(x, y + 2, '%d' % round(y), ha='center', va='bottom', fontsize=6.5, color=INK2)
        ax.set_xticks(range(len(MODES)))
        ax.set_xticklabels(['B', 'NS', 'NB', 'NBD'])
        ax.set_title('16x16 int8 matmul, memory latency %s' % lat, fontsize=9, color=INK)
        ax.grid(axis='x', visible=False)
        ax.set_ylim(0, 230)
    axs[0].set_ylabel('speedup over core-only\n(software multiply)')
    axs[0].legend(fontsize=7, loc='upper left', ncol=2)
    save(fig, 'b5_matmul')

print('figures written to', FIGS)
