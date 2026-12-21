
# Το CDN του bala24 κόβει (403) αιτήματα χωρίς Accept/Accept-Language (21/12): όλα τα requests του bot στέλνουν κεφαλίδες φυλλομετρητή.
import requests.sessions as _rqs
import requests.utils as _rqu

_orig_default_headers = _rqu.default_headers


def _browser_headers():
    h = _orig_default_headers()
    h["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    h["Accept-Language"] = "el-GR,el;q=0.9,en;q=0.8"
    return h


_rqs.default_headers = _browser_headers
