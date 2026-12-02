"""後端各層的 import 方向（docs/ARCHITECTURE.md §3）。

層次由下而上是 `app/`（設定、profile、`app/services/`）→ `web/`（HTTP 組合層）→ 入口（`scripts/`、`eval/`、
容器入口）。下層不 import 上層：

- `app/` 不 import `web`、`scripts`、`eval`、`deploy`。
- `web/` 不 import `scripts`、`eval`、`deploy`。
- `ops_agent/` 不在這條鏈上：它是只用標準庫的獨立套件，`app/` 與 `web/` 可以 import 它的協定常數與純函式
  （`web/ops_client.py`、`app/services/ops_monitoring.py`），它自己不 import 任何一層。
- `app/services/` 的模組頂層 import 不成環；連函式內的延遲 import 一起算，唯一的環是 §3 記載的那一組
  （`answer`、`retrieval_pipeline`、`agentic_qa`）。新的環要先在 §3 寫下理由，再改這裡的 `KNOWN_CYCLE`。

個別模組更嚴的約束各有自己的測試：`ops_agent/` 只用標準庫（tests/test_ops_agent.py）、`app/profile.py`
（tests/test_profile.py）與 `app/services/llm_models.py`（tests/test_llm_models.py）是葉模組、框架不 import 主機層
（tests/test_ownership.py）。

全部是靜態掃描（AST），不 import 受測模組。
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVICES = REPO_ROOT / "app" / "services"
SERVICES_PKG = "app.services"

# 每一層不得 import 的頂層套件。
FORBIDDEN = {
    "app": {"web", "scripts", "eval", "deploy"},
    "web": {"scripts", "eval", "deploy"},
}

# §3 的那一組：`retrieval_pipeline` 頂層 import `answer`，反方向一律函式內 import。
KNOWN_CYCLE = frozenset({"answer", "retrieval_pipeline", "agentic_qa"})


def _module_name(path: Path) -> str:
    """`app/services/radar/compute.py` → `app.services.radar.compute`；`__init__.py` 是套件本身。"""
    parts = list(path.relative_to(REPO_ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _imports(source: str, module: str, *, is_package: bool) -> list[tuple[int, str, bool]]:
    """這份原始碼的每一個 import：(行號, 被 import 的完整模組名, 是否在模組頂層執行)。

    `from pkg import name` 回 `pkg.name`（name 可能是子模組，也可能只是符號，由呼叫端對照已知模組）；
    相對 import 依 `module` 解成絕對名稱。類別主體在 import 期執行，算頂層；函式主體不算。
    """
    package = module.split(".") if is_package else module.split(".")[:-1]
    found: list[tuple[int, str, bool]] = []

    def visit(node: ast.AST, top: bool) -> None:
        for child in ast.iter_child_nodes(node):
            child_top = top and not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
            if isinstance(child, ast.Import):
                found.extend((child.lineno, alias.name, top) for alias in child.names)
            elif isinstance(child, ast.ImportFrom):
                if child.level:
                    base = package[: len(package) - (child.level - 1)]
                    prefix = ".".join(base + ([child.module] if child.module else []))
                else:
                    prefix = child.module or ""
                found.append((child.lineno, prefix, top))
                found.extend((child.lineno, f"{prefix}.{alias.name}", top) for alias in child.names)
            visit(child, child_top)

    visit(ast.parse(source), True)
    return found


def _python_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def _layer_violations(layer: str) -> list[str]:
    forbidden = FORBIDDEN[layer]
    out: set[str] = set()
    for path in _python_files(REPO_ROOT / layer):
        module = _module_name(path)
        for lineno, target, _top in _imports(path.read_text(encoding="utf-8"), module,
                                             is_package=path.name == "__init__.py"):
            root = target.split(".")[0]
            if root in forbidden:
                out.add(f"{path.relative_to(REPO_ROOT)}:{lineno}: import {root}")
    return sorted(out)


def _service_graph(*, include_lazy: bool) -> dict[str, set[str]]:
    """`app/services/` 模組之間的 import 圖（節點是去掉 `app.services.` 前綴的模組名）。

    套件與它自己的子模組之間的邊不算：`radar/__init__.py` 重新匯出 `radar.compute`、子模組再 import 套件裡的
    兄弟，是同一個套件內部的事，不是兩個模組互相依賴。
    """
    files = {_module_name(p): p for p in _python_files(SERVICES)}
    graph: dict[str, set[str]] = {}
    for module, path in files.items():
        short = module[len(SERVICES_PKG) + 1:] or "__init__"
        edges = graph.setdefault(short, set())
        for _lineno, target, top in _imports(path.read_text(encoding="utf-8"), module,
                                             is_package=path.name == "__init__.py"):
            if not (top or include_lazy) or target not in files or target in (module, SERVICES_PKG):
                continue
            dest = target[len(SERVICES_PKG) + 1:]
            if dest.startswith(short + ".") or short.startswith(dest + "."):
                continue
            edges.add(dest)
    return graph


def _cycles(graph: dict[str, set[str]]) -> list[frozenset[str]]:
    """強連通分量裡節點數大於 1 的（Tarjan，迭代版）。"""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    out: list[frozenset[str]] = []
    counter = 0
    for root in sorted(graph):
        if root in index:
            continue
        work = [(root, iter(sorted(graph[root])))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, successors = work[-1]
            advanced = False
            for nxt in successors:
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, iter(sorted(graph.get(nxt, ())))))
                    advanced = True
                    break
                if nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component = set()
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.add(member)
                    if member == node:
                        break
                if len(component) > 1:
                    out.append(frozenset(component))
    return out


class LayerDirectionTests(unittest.TestCase):
    def test_app_does_not_import_upper_layers(self):
        self.assertEqual(_layer_violations("app"), [], "app/ 是最底層，不 import web／scripts／eval／deploy")

    def test_web_does_not_import_entrypoints(self):
        self.assertEqual(_layer_violations("web"), [], "web/ 不 import 批次腳本、評測與部署入口")

    def test_scan_covers_the_layers(self):
        """掃描真的有讀到檔案（目錄搬家時，上面兩題不能因為掃到零個檔而綠）。"""
        self.assertGreater(len(_python_files(REPO_ROOT / "app")), 50)
        self.assertGreater(len(_python_files(REPO_ROOT / "web")), 30)


class ServiceCycleTests(unittest.TestCase):
    def test_module_level_imports_are_acyclic(self):
        cycles = _cycles(_service_graph(include_lazy=False))
        self.assertEqual([sorted(c) for c in cycles], [],
                         "app/services 的模組頂層 import 成環：改成函式內 import，或把共用的部分抽成葉模組")

    def test_the_only_cycle_is_the_documented_one(self):
        cycles = _cycles(_service_graph(include_lazy=True))
        self.assertEqual([sorted(c) for c in cycles], [sorted(KNOWN_CYCLE)],
                         "連延遲 import 一起算，唯一的環是 docs/ARCHITECTURE.md §3 那一組；"
                         "新的環先在 §3 寫理由，再改 KNOWN_CYCLE")

    def test_known_cycle_is_broken_by_lazy_imports_only(self):
        """§3：`retrieval_pipeline` 頂層 import `answer`；`answer` 與 `agentic_qa` 走回頭路的那幾條只在函式內。"""
        top = _service_graph(include_lazy=False)
        self.assertIn("answer", top["retrieval_pipeline"])
        self.assertNotIn("retrieval_pipeline", top["answer"])
        self.assertNotIn("agentic_qa", top["answer"])
        self.assertNotIn("retrieval_pipeline", top["agentic_qa"])

    def test_graph_covers_the_services(self):
        graph = _service_graph(include_lazy=True)
        self.assertGreater(len(graph), 80)
        self.assertTrue(any("db" in edges for edges in graph.values()))
        self.assertIn("radar.compute", graph)


class ScannerTests(unittest.TestCase):
    """掃描器本身：每一種 import 寫法都認得、頂層與函式內分得開、環抓得到。"""

    def test_import_forms(self):
        source = (
            "import web.deps\n"
            "from app.services import db, answer as a\n"
            "from . import sibling\n"
            "from .sub import thing\n"
            "from .. import cousin\n"
            "class C:\n"
            "    import scripts.x\n"
            "def f():\n"
            "    from app.services.answer import Source\n"
            "    def g():\n"
            "        import eval.run\n"
        )
        got = _imports(source, "app.services.radar.compute", is_package=False)
        targets = {(target, top) for _lineno, target, top in got}
        for expected in (
            ("web.deps", True), ("app.services.db", True), ("app.services.answer", True),
            ("app.services.radar.sibling", True), ("app.services.radar.sub", True),
            ("app.services.radar.sub.thing", True), ("app.services.cousin", True), ("scripts.x", True),
            ("app.services.answer", False), ("eval.run", False),
        ):
            self.assertIn(expected, targets)

    def test_relative_import_in_package_init(self):
        got = _imports("from .compute import run\nfrom . import queries\n", "app.services.radar", is_package=True)
        targets = {target for _lineno, target, _top in got}
        self.assertLessEqual({"app.services.radar.compute", "app.services.radar.queries"}, targets)

    def test_cycles(self):
        self.assertEqual(_cycles({"a": {"b"}, "b": {"c"}, "c": set()}), [])
        self.assertEqual(_cycles({"a": {"b"}, "b": {"c"}, "c": {"a"}, "d": {"a"}}), [frozenset("abc")])
        self.assertEqual(sorted(map(sorted, _cycles({"a": {"b"}, "b": {"a"}, "c": {"d"}, "d": {"c"}}))),
                         [["a", "b"], ["c", "d"]])


if __name__ == "__main__":
    unittest.main()
