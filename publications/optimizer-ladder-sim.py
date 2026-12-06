#!/usr/bin/env python3
"""
Offline simulation behind the optimizer-ladder.html speedrun-ladder widgets, on a
deep MLP teacher->student (every parameter is a weight matrix — the natural
habitat for the matrix-aware optimizers).

We record TRAIN loss vs step for the optimizers. The page races them to a target
loss (3% of the initial loss), so each optimizer's learning rate is tuned for that
metric: a quarter-decade grid, scored by mean steps-to-target over three
minibatch seeds (an lr whose runs don't all reach the target is ranked after
those that do, by final loss). The plotted curve is seed 1 at the chosen lr. This is an
optimization-SPEED comparison. The broad shape is the one
the chapters describe (SGD slowest, matrix-aware fastest); close neighbours such
as Muon vs Shampoo are within seed noise on a network this small. (A small
quadratic can't show even the broad shape — momentum is near-optimal on
quadratics — so the network has to be genuinely deep.) Weight decay is off, so
Adam and AdamW take identical steps and the page carries a single adaptive rung
(AdamW); AdamW's real edge is generalization, which a training-speed chart can't
show.

Every trial (each optimizer, each lr) uses a freshly seeded batch RNG, so for a
given seed all runs see the identical minibatch sequence and the output is
reproducible.

MuonH keeps each matrix at its initial Frobenius norm R = ||W0||_F, as the essay
describes. This MLP has no normalization layers, so weight scale matters and the
fixed radius is a real handicap here; MuonH's premise (scale invariance under
RMSNorm) is not met by this toy. With a small enough lr it still races well;
what the fixed radius costs is final loss, not speed to the target.

One small network, not a benchmark — rankings are problem-dependent. Real
wall-clock records live in modded-nanogpt.

Run:    python3 optimizer-ladder-sim.py
Emits:  optimizer-ladder-data.json
"""
import json
import warnings
from multiprocessing import Pool
import numpy as np

warnings.filterwarnings('ignore', category=RuntimeWarning, message='.*matmul.*')

DIMS = [16, 64, 64, 64, 32, 8]      # 5 weight matrices => genuinely deep

def init_net(rng, scale):
    return [rng.standard_normal((DIMS[i + 1], DIMS[i])) * (scale / np.sqrt(DIMS[i]))
            for i in range(len(DIMS) - 1)]

def forward(params, X):
    h = X; acts = [h]
    for k, W in enumerate(params):
        z = h @ W.T
        h = np.tanh(z) if k < len(params) - 1 else z
        acts.append(h)
    return h, acts

def grads_on(params, Xb, Yb):
    pred, acts = forward(params, Xb)
    delta = (pred - Yb) / len(Xb)
    g = [None] * len(params)
    for k in range(len(params) - 1, -1, -1):
        g[k] = delta.T @ acts[k]
        if k > 0:
            delta = (delta @ params[k]) * (1 - acts[k] ** 2)
    return g

def mse(params, X, Y):
    pred, _ = forward(params, X)
    return 0.5 * np.mean(np.sum((pred - Y) ** 2, axis=1))

def ns5(G, steps=5):
    a, b, c = 3.4445, -4.7750, 2.0315
    X = G.astype(np.float64); tr = X.shape[0] > X.shape[1]
    if tr: X = X.T
    X = X / (np.linalg.norm(X) + 1e-7)
    for _ in range(steps):
        A = X @ X.T; X = a * X + (b * A + c * A @ A) @ X
    return X.T if tr else X

def inv_pth_root(M, p, eps=1e-6):
    w, V = np.linalg.eigh(M)
    return (V * (np.clip(w, eps, None) ** (-1.0 / p))) @ V.T

def downsample(v, T):
    idx = np.unique(np.geomspace(1, T, 70).astype(int) - 1)
    rel = np.clip(v, 1e-9, None)  # caller passes already-relative values
    return [[int(i), round(float(rel[i]), 7)] for i in idx]

# =========================================================================
# EXPERIMENT A — train-loss speedrun ladders (no weight decay)
# =========================================================================
def step_opt(kind, W, st, g, j, lr_t, t, wd, R0):
    b1, b2, eps, mu = 0.9, 0.999, 1e-8, 0.9
    s = st[j]
    if kind == 'sgd':
        W[j] -= lr_t * g
    elif kind == 'momentum':
        v = s.get('v', np.zeros_like(g)); v = mu * v + g; s['v'] = v; W[j] -= lr_t * v
    elif kind == 'adam':
        m = s.get('m', np.zeros_like(g)); v = s.get('v', np.zeros_like(g))
        m = b1 * m + (1 - b1) * g; v = b2 * v + (1 - b2) * g * g; s['m'], s['v'] = m, v
        W[j] -= lr_t * (m / (1 - b1 ** (t + 1))) / (np.sqrt(v / (1 - b2 ** (t + 1))) + eps)
    elif kind == 'adamw':
        m = s.get('m', np.zeros_like(g)); v = s.get('v', np.zeros_like(g))
        m = b1 * m + (1 - b1) * g; v = b2 * v + (1 - b2) * g * g; s['m'], s['v'] = m, v
        W[j] -= lr_t * (m / (1 - b1 ** (t + 1))) / (np.sqrt(v / (1 - b2 ** (t + 1))) + eps)
        W[j] -= lr_t * wd * W[j]
    elif kind == 'signsgd':
        W[j] -= lr_t * np.sign(g)
    elif kind == 'lion':
        m = s.get('m', np.zeros_like(g))
        W[j] -= lr_t * (np.sign(0.9 * m + 0.1 * g) + wd * W[j]); s['m'] = 0.99 * m + 0.01 * g   # wd=0 in the no-decay ladder, like AdamW
    elif kind == 'muon':
        u = s.get('u', np.zeros_like(g)); u = mu * u + g; s['u'] = u
        W[j] -= lr_t * ns5(u) * max(1, g.shape[0] / g.shape[1]) ** 0.5   # reference Muon scale: max(1, rows/cols)^0.5
    elif kind == 'shampoo':
        m_, n_ = g.shape
        u = s.get('u', np.zeros_like(g)); u = mu * u + g; s['u'] = u   # momentum, as Shampoo is used in practice
        Lm = s.get('L', np.eye(m_) * 1e-6); Rm = s.get('R', np.eye(n_) * 1e-6)
        Lm = 0.95 * Lm + 0.05 * (g @ g.T); Rm = 0.95 * Rm + 0.05 * (g.T @ g); s['L'], s['R'] = Lm, Rm
        W[j] -= lr_t * (inv_pth_root(Lm, 4) @ u @ inv_pth_root(Rm, 4))   # precondition the smoothed gradient
    elif kind == 'muonh':
        u = s.get('u', np.zeros_like(g)); u = mu * u + g; s['u'] = u
        uhat = ns5(u); U = -lr_t * R0[j] * uhat / (np.linalg.norm(uhat) + 1e-12)
        Wt = W[j] + U; W[j] = R0[j] * Wt / (np.linalg.norm(Wt) + 1e-12)

def lr_sched(lr, t, T, warmup=0.1, decay=0.2):
    """10% linear warmup, constant middle, cosine cooldown over the last 20%."""
    fr = t / T
    if fr < warmup:
        return lr * fr / warmup
    if fr < 1 - decay:
        return lr
    return lr * 0.5 * (1 + np.cos(np.pi * (fr - (1 - decay)) / decay))

TARGET = 0.03                 # relative train loss the page races to
SEEDS = (1, 2, 3)              # minibatch seeds averaged when choosing lr
N, BATCH, T = 2048, 128, 4000

def problem():
    rng = np.random.default_rng(0)
    teacher = init_net(rng, 1.2)
    X = rng.standard_normal((N, DIMS[0])); Y, _ = forward(teacher, X)
    W0 = init_net(rng, 1.0); R0 = [np.linalg.norm(w) for w in W0]   # MuonH radius = ||W0||_F, the student's own init norm
    return X, Y, W0, R0, mse(W0, X, Y)

def qdec(lo, hi):
    """Quarter-decade grid from 10^lo to 10^hi (exponents in quarters)."""
    return [float(f'{10 ** (k / 4):.3g}') for k in range(lo, hi + 1)]

GRID = {'sgd': qdec(-6, 2), 'momentum': qdec(-9, 0), 'adamw': qdec(-14, -4),
        'signsgd': qdec(-17, -6), 'lion': qdec(-19, -8),
        'muon': qdec(-12, -4), 'shampoo': qdec(-12, -4), 'muonh': qdec(-13, -2)}
ORDER = ['sgd', 'momentum', 'adam', 'adamw', 'signsgd', 'lion', 'muon', 'shampoo', 'muonh']

def trial(args):
    kind, lr, seed = args
    X, Y, W0, R0, init_loss = problem()
    # Fresh, identically seeded batch RNG per trial: every optimizer and every lr sees the
    # exact same minibatch sequence, and a diverged trial can't shift later trials' batches.
    brng = np.random.default_rng(seed)
    W = [w.copy() for w in W0]; st = [dict() for _ in W]; losses = []
    for t in range(T):
        lr_t = lr_sched(lr, t, T)
        idx = brng.integers(0, N, BATCH)
        grads = grads_on(W, X[idx], Y[idx])
        for j, g in enumerate(grads):
            step_opt(kind, W, st, g, j, lr_t, t, 0.0, R0)
        losses.append(mse(W, X, Y))
        if not all(np.isfinite(w).all() for w in W):
            losses += [np.inf] * (T - len(losses)); break
    return kind, lr, seed, np.array(losses) / init_loss

def steps_to_target(v):
    hit = np.nonzero(v <= TARGET)[0]
    return int(hit[0]) if len(hit) else None

def run_train_ladder():
    jobs = [(k, lr, sd) for k in GRID for lr in GRID[k] for sd in SEEDS]
    with Pool() as pool:
        res = pool.map(trial, jobs)
    runs = {}
    for kind in GRID:
        best = None
        for lr in GRID[kind]:
            vs = {sd: v for k, l, sd, v in res if k == kind and l == lr}
            hits = [steps_to_target(v) for v in vs.values()]
            fin = float(np.mean([np.min(v[-50:]) for v in vs.values()]))
            # all seeds reach the target -> rank by mean steps; otherwise rank after them by final loss
            score = (0, float(np.mean(hits))) if all(h is not None for h in hits) else (1, fin)
            if best is None or score < best[0]: best = (score, lr, vs[1])
        score, lr, v = best
        if lr in (GRID[kind][0], GRID[kind][-1]):
            print(f"  warning: {kind} best lr {lr} is at the edge of its grid")
        runs[kind] = {'lr': lr, 'curve': downsample(v, T), 'final_rel': round(float(np.min(v[-50:])), 7),
                      'steps_to_target': steps_to_target(v)}
        print(f"[train] {kind:9s} lr={lr:<7} mean_steps={score[1] if score[0] == 0 else 'n/a'} "
              f"seed1_steps={steps_to_target(v)} final_rel={np.min(v[-50:]):.4g}")
    runs['adam'] = dict(runs['adamw'])   # wd=0: Adam and AdamW take identical steps
    json.dump({'meta': {'T': T, 'dims': DIMS, 'metric': 'train_loss', 'target': TARGET, 'seeds': list(SEEDS)},
               'order': ORDER, 'runs': {k: runs[k] for k in ORDER}},
              open('optimizer-ladder-data.json', 'w'), indent=0)
    print("wrote optimizer-ladder-data.json")

if __name__ == '__main__':
    run_train_ladder()
