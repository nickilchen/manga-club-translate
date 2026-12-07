import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import test_all as TA
from pathlib import Path as P

out = P("D:/workbuddy/club-download/_test_gui_pd")
saved = TA.core.default_config_path
TA.core.default_config_path = lambda: out / "_cfg.json"
srv = TA.start_site()
try:
    ok = TA.test_gui(f"{TA.core.BASE}/manhwa/demo", out)
    print("GUI ->", ok)
finally:
    srv.shutdown()
