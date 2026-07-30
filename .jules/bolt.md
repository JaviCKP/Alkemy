## 2026-07-30 - [Seeding Function Overhead]
**Learning:** `_frame` inside `rng_for_row` was a significant overhead since `table_seed` framing was re-computed for every single row. Caching the `table_seed` framing logic and concatenating directly instead of using a `bytearray` loop yielded ~24% performance gain for batch generation.
**Action:** Always look for invariants in hot-path loops that can be extracted and cached, especially byte manipulation overhead in Python.
