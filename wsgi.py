from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from app.modules.products.factory import get_product_service


spec = spec_from_file_location("bld_matcher_web", Path(__file__).with_name("app.py"))
if spec is None or spec.loader is None:
    raise ImportError("无法加载 BLD 应用入口 app.py。")
module = module_from_spec(spec)
spec.loader.exec_module(module)

app = module.app
get_product_service().warm_catalog()
