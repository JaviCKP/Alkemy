## 2026-07-25 - Caching Faker instances safely
**Learning:** Faker instantiations are surprisingly expensive and can dominate generation time if done per-column/generator. However, sharing a single Faker instance globally breaks encapsulation because it contains stateful RNG logic.
**Action:** Always cache Faker instances using `threading.local()` to reuse locale data safely across generations while preventing data races in concurrent setups.
