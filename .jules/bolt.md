## 2026-08-06 - Avoid rng.getstate() in tight loops
**Learning:** `rng.getstate()` returns a massive tuple representing the MT19937 random state. Doing this for every cell generated just in case a rule needs it is a massive performance bottleneck.
**Action:** Instead of eagerly saving rng state for every column, only capture it for columns actually targeted by rules that require re-evaluation. Keep track of targeted columns during table compilation to avoid redundant `getstate` calls in the tight generation loop.
