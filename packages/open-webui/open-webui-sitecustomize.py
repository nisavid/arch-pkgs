"""Keep a system orjson out of Open WebUI's Python processes.

The package leaves orjson out, but system packages stay importable behind the
private site-packages directory, and optional imports use whatever they find.
Python runs this module at startup when that directory is on PYTHONPATH, so it
covers the wrapper's interpreter and every Python child that inherits its
environment. A None entry makes `import orjson` raise ModuleNotFoundError and
importlib.util.find_spec("orjson") return None.

The packaged helpers under /usr/lib/open-webui run without that PYTHONPATH and
make the same entry themselves.
"""

import sys

sys.modules["orjson"] = None
