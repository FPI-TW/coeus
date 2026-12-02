"""`web/routers/*.py` 之間不互相 import（docs/ARCHITECTURE.md §2.4）。

每支 router 只依賴 `web/` 的共用模組與 `app/`：兩支 router 都要用的東西放在 router 之外
（`web/deps.py`、`web/stats_snapshot.py`、`web/health_probes.py`、`web/elevation.py`、`web/admin_listing.py`、
`web/branding_payload.py`…）。理由有二：router 可以單獨 import、單獨測；測試以模組物件為 patch 點，
符號只有一個家，patch 才不會落在另一支 router 的副本上。

靜態掃描（含函式內的延遲 import），不 import 受測模組。
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROUTERS = Path(__file__).resolve().parents[1] / "web" / "routers"


def _router_imports(source: str) -> list[tuple[int, str]]:
    """回傳這份原始碼 import 到 `web.routers` 底下的每一處：(行號, 寫法)，依行號排序。"""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "web.routers" or alias.name.startswith("web.routers."):
                    found.append((node.lineno, f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:  # 相對 import：在 web/routers/ 裡，任何一層都指向別的 router 或這個套件
                found.append((node.lineno, f"from {'.' * node.level}{module} import …"))
            elif module == "web.routers" or module.startswith("web.routers."):
                found.append((node.lineno, f"from {module} import …"))
            elif module == "web" and any(alias.name == "routers" for alias in node.names):
                found.append((node.lineno, "from web import routers"))
    return sorted(found)


class RouterImportTests(unittest.TestCase):
    def test_routers_do_not_import_each_other(self):
        offenders = [
            f"{path.relative_to(ROUTERS.parents[1])}:{lineno}: {stmt}"
            for path in sorted(ROUTERS.glob("*.py")) if path.name != "__init__.py"
            for lineno, stmt in _router_imports(path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(offenders, [], "router 之間不互相 import；共用的符號搬到 web/ 底下 router 之外的模組")

    def test_scan_covers_the_routers(self):
        """掃描真的有讀到檔案（目錄搬家或改名時，上一題不能因為掃到零個檔而綠）。"""
        files = [p for p in ROUTERS.glob("*.py") if p.name != "__init__.py"]
        self.assertGreater(len(files), 20)

    def test_scan_recognises_every_import_form(self):
        source = (
            "import web.routers.health\n"
            "from web.routers import health\n"
            "from web.routers.health import feed_reading\n"
            "from web import routers\n"
            "from . import health\n"
            "def f():\n"
            "    from web.routers.search import X\n"
            "from web import deps\n"
            "from web.health_probes import feed_reading\n"
        )
        self.assertEqual([lineno for lineno, _ in _router_imports(source)], [1, 2, 3, 4, 5, 7])


if __name__ == "__main__":
    unittest.main()
