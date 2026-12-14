"""Incremental static repository intelligence over disposable workspaces."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from indiecode import repo


class RepoTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / "work"
        self.root.mkdir()
        self.cache = self.home / "state" / "repo-index"
        env = patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def query(self, action, **kwargs):
        return repo.query(self.root, action, cache_dir=self.cache, **kwargs)

    def test_incremental_reuse_edit_delete_and_corrupt_cache(self):
        self.write("src/widgets/base.py", "def old_name(): pass\n")
        self.write("src/widgets/api.py", "from .base import old_name\n")
        first = self.query("status")["index"]
        self.assertEqual((first["read"], first["reused"]), (2, 0))
        cache_file, = self.cache.glob("*.json")
        if os.name == "posix":
            self.assertEqual(cache_file.stat().st_mode & 0o777, 0o600)
        second = self.query("symbols", query="old_name")
        self.assertEqual(second["symbols"][0]["path"], "src/widgets/base.py")
        self.assertEqual(second["index"]["reused"], 2)
        target = self.write("src/widgets/base.py", "def new_name(): pass\n")
        edited = self.query("symbols", query="new_name")
        self.assertEqual(edited["index"]["read"], 1)
        self.assertEqual(edited["index"]["reused"], 1)
        self.assertEqual(edited["total"], 1)
        target.unlink()
        deleted = self.query("impact", paths=["src/widgets/base.py"])
        self.assertEqual(deleted["index"]["files"], 1)
        self.assertEqual(deleted["impact"][-1], {"path": "src/widgets/api.py", "distance": 1,
                                                "via": "src/widgets/base.py"})
        cache_file.write_text("broken")
        self.assertEqual(self.query("status")["index"]["read"], 1)

    def test_python_dependencies_impact_and_test_ranking(self):
        self.write("src/pkg/__init__.py", "")
        self.write("src/pkg/base.py", "class Engine:\n    def run(self): pass\n")
        self.write("src/pkg/core.py", "from .base import Engine\nfrom . import helper\n")
        self.write("src/pkg/helper.py", "import pkg.core\n")
        self.write("tests/test_core.py", "from pkg.core import Engine\n")
        self.write("tests/test_base.py", "def test_indirect(): pass\n")
        self.write("tests/test_other.py", "def test_unrelated(): pass\n")
        results = self.query("dependencies", paths=["src/pkg/core.py"])["dependencies"]
        self.assertEqual(results[0]["imports"], ["src/pkg/__init__.py", "src/pkg/base.py", "src/pkg/helper.py"])
        self.assertEqual(results[0]["dependents"], ["src/pkg/helper.py", "tests/test_core.py"])
        affected = self.query("impact", paths=["src/pkg/base.py"])["impact"]
        self.assertEqual({row["path"]: row["distance"] for row in affected}, {
            "src/pkg/base.py": 0, "src/pkg/core.py": 1, "src/pkg/helper.py": 2, "tests/test_core.py": 2,
        })
        tests = self.query("tests", paths=["src/pkg/base.py", "tests/test_other.py"])["tests"]
        self.assertEqual([(row["path"], row["reason"]) for row in tests], [
            ("tests/test_other.py", "changed"), ("tests/test_core.py", "dependency"),
            ("tests/test_base.py", "filename"),
        ])
        symbols = self.query("symbols", query="run")["symbols"]
        self.assertEqual(symbols, [{"path": "src/pkg/base.py", "line": 2, "kind": "function", "name": "Engine.run"}])

    def test_monorepo_src_imports_prefer_local_package(self):
        self.write("projects/east/src/lib.py", "def east(): pass\n")
        self.write("projects/west/src/lib.py", "def west(): pass\n")
        self.write("projects/east/src/entry.py", "import lib\n")
        self.write("projects/west/tests/test_lib.py", "import lib\n")
        dependencies = self.query("dependencies", paths=["projects/east/src/entry.py", "projects/west/tests/test_lib.py"])
        self.assertEqual([entry["imports"] for entry in dependencies["dependencies"]], [
            ["projects/east/src/lib.py"], ["projects/west/src/lib.py"],
        ])

    def test_typescript_symbols_and_static_imports_from_mixed_syntax(self):
        self.write("web/engine.ts", "export class Engine {}\nexport async function start() {}\n")
        self.write("web/app.ts", "/* import " + '"./ghost"; */\n'
                   'import {\n  Engine\n} from "./engine.js";\n'
                   'const fake = \'require("./ghost")\';\n'
                   'export { start } from "./engine";\n')
        self.write("web/ghost.ts", "export const ghost = true;\n")
        self.write("web/app.test.ts", 'const app = require("./app");\n')
        deps = self.query("dependencies", paths=["web/app.ts"])["dependencies"][0]
        self.assertEqual(deps["imports"], ["web/engine.ts"])
        self.assertEqual(deps["dependents"], ["web/app.test.ts"])
        self.assertEqual(self.query("symbols", query="start")["symbols"], [
            {"name": "start", "kind": "function", "line": 2, "path": "web/engine.ts"},
        ])
        tests = self.query("tests", paths=["web/engine.ts"])["tests"]
        self.assertEqual(tests[0]["path"], "web/app.test.ts")
        self.assertEqual(tests[0]["distance"], 2)

    def test_c_quoted_includes_and_deleted_test_files(self):
        self.write("native/include/api.h", "int value();\n")
        self.write("native/main.c", '/* #include "other.h" */\n#include "include/api.h"\n')
        self.write("native/other.h", "")
        dependencies = self.query("dependencies", paths=["native/main.c"])["dependencies"]
        self.assertEqual(dependencies[0]["imports"], ["native/include/api.h"])
        self.assertEqual(self.query("tests", paths=["tests/test_deleted.py"])["tests"], [])

    def test_read_only_boundaries_and_limits(self):
        outside = self.home / "outside.py"
        outside.write_text("def secret(): pass\n")
        if os.name == "posix":
            (self.root / "link.py").symlink_to(outside)
            (self.root / "link_dir").symlink_to(self.home, target_is_directory=True)
            os.mkfifo(self.root / "pipe.py")
        self.write(".hidden/ignored.py", "def secret(): pass\n")
        self.write("node_modules/ignored.py", "def secret(): pass\n")
        self.write("visible.py", 'with open("marker", "w"): pass\ndef shown(): pass\n')
        self.write("broken.py", "def broken(\n")
        with patch("subprocess.Popen", side_effect=AssertionError("executed a program")):
            result = self.query("symbols")
        self.assertEqual([row["name"] for row in result["symbols"]], ["shown"])
        self.assertEqual(result["index"]["parse_errors"], 1)
        self.assertFalse((self.root / "marker").exists())
        with self.assertRaisesRegex(ValueError, "workspace-relative"):
            self.query("dependencies", paths=["../../outside.py"])
        with self.assertRaisesRegex(ValueError, "workspace-relative"):
            self.query("dependencies", paths=[str(outside)])
        with patch.object(repo, "_MAX_FILES", 1):
            self.assertTrue(self.query("status")["index"]["truncated"])
        self.write("items.py", "def alpha(): pass\ndef beta(): pass\n")
        limited = self.query("symbols", paths=["items.py"], limit=1)
        self.assertEqual((len(limited["symbols"]), limited["total"]), (1, 2))

    def test_script_brace_depth_regex_literals_and_dot_imports(self):
        locals_block = "\n".join(f"  const local_{i} = {i};" for i in range(200))
        self.write(
            "web/big.ts",
            "export function big() {\n"
            f"{locals_block}\n"
            "  let temp = 1;\n"
            "  var old = 2;\n"
            "}\n"
            "const r1 = /\\/*/;\n"
            "const r2 = /'/;\n"
            "const r3 = /\\{/;\n"
            "const r4 = /[/]/g;\n"
            "const ratio = a / b / c;\n"
            "export namespace NS {\n"
            "  export const exportedInNs = 1;\n"
            "  const privateInNs = 2;\n"
            "}\n"
            "export function afterLocalsAndRegex() {}\n",
        )
        symbols = self.query("symbols", paths=["web/big.ts"])
        names = {row["name"] for row in symbols["symbols"]}
        self.assertIn("big", names)
        self.assertIn("afterLocalsAndRegex", names)
        self.assertIn("exportedInNs", names)
        self.assertNotIn("local_0", names)
        self.assertNotIn("temp", names)
        self.assertNotIn("old", names)
        self.assertNotIn("privateInNs", names)
        self.assertEqual(symbols["index"]["file_records_truncated"], 0)

        self.write("index.ts", "export const rootIndex = 1;\n")
        self.write("web/index.ts", "export const webIndex = 1;\n")
        self.write("web/sub/index.ts", "export const subIndex = 1;\n")
        self.write("web/sub/child.ts", 'import ".";\nimport "..";\n')
        self.write("web/peer.ts", 'import { rootIndex } from "..";\n')
        self.write("root_app.ts", 'import { rootIndex } from ".";\n')
        deps = {
            row["path"]: row["imports"]
            for row in self.query("dependencies", paths=["web/sub/child.ts", "web/peer.ts", "root_app.ts"])["dependencies"]
        }
        self.assertEqual(deps["web/sub/child.ts"], ["web/index.ts", "web/sub/index.ts"])
        self.assertEqual(deps["web/peer.ts"], ["index.ts"])
        self.assertEqual(deps["root_app.ts"], ["index.ts"])

    def test_cache_byte_limit_unlinks_stale_cache_and_traversal_ignores_skipped_dirs(self):
        self.write("src/app.py", "def initial_sym(): pass\n")
        self.query("status")
        cache_file, = self.cache.glob("*.json")
        self.assertTrue(cache_file.exists())
        self.write("src/app.py", "def updated_sym(): pass\n")
        with patch.object(repo, "_MAX_CACHE_BYTES", 10):
            result = self.query("symbols", query="updated_sym")
        self.assertEqual([row["name"] for row in result["symbols"]], ["updated_sym"])
        self.assertFalse(cache_file.exists())

        for i in range(10):
            self.write(f".hidden_{i}/ignored.py", "def hidden(): pass\n")
        for skipped in ("node_modules", "build", "dist", "target", "vendor"):
            self.write(f"{skipped}/ignored.py", "def skipped(): pass\n")
        with patch.object(repo, "_MAX_ENTRIES", 5):
            scanned = self.query("symbols", query="updated_sym")
        self.assertFalse(scanned["index"]["truncated"])
        self.assertEqual([row["name"] for row in scanned["symbols"]], ["updated_sym"])


if __name__ == "__main__":
    unittest.main()
