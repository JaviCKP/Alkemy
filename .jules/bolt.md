## 2024-05-18 - Python Random `getstate()` Cost
**Learning:** `rng.getstate()` in Python's standard `random` module is surprisingly slow when called in a tight loop. It copies a massive internal state array (624 integers for the Mersenne Twister). In our generation engine, doing this per-column per-row accounted for nearly 35% of the total runtime.
**Action:** Always wrap `getstate()` calls in a condition so they only run when the state is actually required for backtracking or reproducibility (in this case, `if compiled.rules:`).
