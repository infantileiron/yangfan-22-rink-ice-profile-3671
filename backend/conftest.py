"""pytest 引导：保证以 backend/ 为包根导入 ``src.*`` 与 tests/ 下的夹具。"""

import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
