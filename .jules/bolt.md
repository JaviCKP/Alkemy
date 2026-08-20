## 2024-05-24 - Python `random.getstate()` overhead
**Learning:** Python's `random.getstate()` is surprisingly heavy when called in tight loops because it copies the entire internal state of the Mersenne Twister (a large tuple). Calling it unconditionally per-column, per-row in a data generator can account for ~25% of the total execution time.
**Action:** Avoid calling `random.getstate()` defensively. Only save random states when explicitly needed for deterministic replay, and consider alternatives or lazy state capture if it becomes a bottleneck.
