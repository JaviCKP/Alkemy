## 2026-07-31 - Expensive Faker Initialization
**Learning:** `Faker()` instantiation is surprisingly expensive (~20-60ms per instance depending on providers). Creating a new instance per column generator in `FakerGenerator` causes significant overhead because it happens repeatedly.
**Action:** Always cache and reuse `Faker` instances by `locale`. Because we use `seed_instance()` with a per-row random number right before calling the provider, it is perfectly safe and deterministic to share the instance across multiple columns/tables.
