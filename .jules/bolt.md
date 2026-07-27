## 2026-07-27 - [Faker instance instantiation overhead]
**Learning:** `Faker` objects have significant instantiation overhead (~200ms for 100 instantiations vs ~39ms when cached). In applications where generators are dynamically resolved or initialized frequently (like compiling generators per column in SynthDB), creating a new `Faker` object per resolution is a silent performance bottleneck.
**Action:** Always cache `Faker` instances by locale when they need to be reused or rapidly initialized multiple times within a single process.
