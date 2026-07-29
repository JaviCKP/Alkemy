
## 2024-05-30 - [Optimize FK Parent Lookup]
**Learning:** Found a specific performance anti-pattern where resolving parent rows for missing foreign keys in `_fill_missing_foreign_keys` used an O(N*M) nested loop (filtering the full parent dataset for each child row). This becomes a severe bottleneck given SynthDB generates tables that can be quite large.
**Action:** Implemented caching dictionary (hash map) to index parents by the matched foreign key values, reducing lookup complexity to O(N+M) and accelerating generation time for large datasets dramatically.
