"""The plugin lies at the root of this repository, whatever the checkout is called. The tests know it as `talaria_focus`."""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if "talaria_focus" not in sys.modules:
    spec = importlib.util.spec_from_file_location("talaria_focus", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    sys.modules["talaria_focus"] = module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
