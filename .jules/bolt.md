## 2024-05-24 - Per-Row Schema Indexing
**Learning:** `index_tables(spec)` in `synthdb/graph/dependency.py` was being called inside per-row and per-batch loops (`_foreign_key_errors`, `_self_referenced_values`), causing O(N_rows * N_tables) complexity for a static schema index. This anti-pattern can significantly slow down generation phases.
**Action:** When validating batches or rows against static schemas, always hoist schema indexing out of the loop and pass the pre-computed index to helper functions.
