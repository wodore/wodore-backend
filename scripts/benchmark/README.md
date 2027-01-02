# Benchmarks

Standalone scripts under `scripts/benchmark/` — the repo's convention for
custom benchmark tooling (CI-optional; run against a lane database with
template data, or a staging dump). They are measuring tools: their query
construction is copied from the code under decision and will drift —
rerun against the commit under decision and record the output in
`_work/` and the PR.

| script | what | run |
| --- | --- | --- |
| `readers_hot_paths.py` | hand-tuned vs readers-generated hot paths (openspec `adopt-django-readers-query-optimization`) | `scripts/lane-run.sh .venv/bin/python scripts/benchmark/readers_hot_paths.py --runs 50 --q alp` |
| `get_hut.py` | the hut detail endpoint | `./scripts/lane-run.sh .venv/bin/python scripts/benchmark/get_hut.py` |
| `poi_isolation_tiles.py` | the tile function's isolation stage (openspec `poi-density-rank`): cold tiles with/without the stage (p50/p95, fresh session per run), halo rows and plan, `--halo` (cap 0.5×/1×/2×), `--compare` (the design's alternatives: cross product, per-feature index kNN, count early-out), `--guard` (the pair-budget WARNING sweep over the frames' tiles) | `scripts/lane-run.sh .venv/bin/python scripts/benchmark/poi_isolation_tiles.py --runs 20 --halo` |
| `poi_density_frames.py` | eligible presence icons per 360×800 px phone frame (Bern, Zürich, Kandersteg, Eyholz; z12–17) today vs the density proposal, per-family isolation quantiles from the Python port, `--compare-tiles` parity with the tile function | `scripts/lane-run.sh .venv/bin/python scripts/benchmark/poi_density_frames.py --restaurant-floor-14 --compare-tiles` |
