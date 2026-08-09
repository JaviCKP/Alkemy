## 2024-08-10 - Faker instance caching bottleneck
**Learning:** Python's `Faker` objects are notoriously slow to instantiate because they load a lot of locale data into memory. Doing this repeatedly per generator or per call adds significant overhead (~0.2s for 100 instances).
**Action:** When a tool needs multiple generators using Faker, cache `Faker(locale)` at the module or class level so the locale data is loaded only once and reused across invocations.
