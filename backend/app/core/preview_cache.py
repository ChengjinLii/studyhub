from collections import OrderedDict
from threading import Lock
from time import monotonic


# Only validated, current preview keys reach this cache. At most 16 MiB per worker.
_images: OrderedDict[tuple[int, str, int], tuple[float, bytes]] = OrderedDict()
_lock = Lock()


def read_preview(store, key: str, maximum: int) -> bytes:
    cache_key = (id(store), key, maximum)
    with _lock:
        entry = _images.get(cache_key)
        if entry and entry[0] > monotonic():
            _images.move_to_end(cache_key)
            return entry[1]
    content = store.read_bytes(key, max_size_bytes=maximum)
    if 0 < len(content) <= 512 * 1024:
        with _lock:
            _images[cache_key] = (monotonic() + 60, content)
            _images.move_to_end(cache_key)
            if len(_images) > 32:
                _images.popitem(last=False)
    return content
