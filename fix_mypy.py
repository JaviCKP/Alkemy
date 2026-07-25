import threading
from faker import Faker

class FakerLocal(threading.local):
    faker_cache: dict[str | tuple[str, ...], Faker]

_THREAD_LOCAL = FakerLocal()

def _get_faker(locale: str | list[str]) -> Faker:
    if not hasattr(_THREAD_LOCAL, "faker_cache"):
        _THREAD_LOCAL.faker_cache = {}
    cache_key = tuple(locale) if isinstance(locale, list) else locale
    if cache_key not in _THREAD_LOCAL.faker_cache:
        _THREAD_LOCAL.faker_cache[cache_key] = Faker(locale)
    return _THREAD_LOCAL.faker_cache[cache_key]
