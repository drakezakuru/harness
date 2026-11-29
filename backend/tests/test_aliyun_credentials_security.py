"""Offline credential regression tests; never execute solver/provider/browser code.

Run directly with Python -I -B to avoid backend conftest and runtime settings.
"""
import ast
import importlib.util
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND = Path(__file__).resolve().parents[1]
SOURCE = BACKEND / "swarmdeck/lib/captcha/aliyun_solver.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))
ID = "ALIYUN_CAPTCHA_AK_ID"
SECRET = "ALIYUN_CAPTCHA_AK_SECRET"


def isolated_config():
    """Use the actual private-file loader, without importing service dependencies."""
    tree = ast.parse((BACKEND / "swarmdeck/config.py").read_text(encoding="utf-8"))
    nodes = [node for node in tree.body
             if isinstance(node, (ast.ClassDef, ast.FunctionDef))
             and node.name in {"ConfigError", "read_secret_file"}]
    module = types.ModuleType("swarmdeck.config")
    module.Path = Path
    module.stat = stat
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "isolated-config", "exec"),
         module.__dict__)
    return module


class CredentialSecurityTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.effects = []
        for target in ("socket.socket", "subprocess.Popen", "subprocess.run",
                       "urllib.request.urlopen", "urllib.request.build_opener"):
            blocker = patch(target, side_effect=AssertionError("external action forbidden"))
            self.effects.append(blocker.start())
            self.addCleanup(blocker.stop)
        modules = patch.dict(sys.modules, {"swarmdeck.config": isolated_config()})
        modules.start()
        self.addCleanup(modules.stop)
        spec = importlib.util.spec_from_file_location("isolated_aliyun_credentials", SOURCE)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def tearDown(self):
        for effect in self.effects:
            effect.assert_not_called()

    def test_import_is_inert_and_no_embedded_credential_defaults(self):
        self.assertFalse(hasattr(self.module, "_AK_ID"))
        self.assertFalse(hasattr(self.module, "_AK_SECRET"))
        helper = next(n for n in TREE.body if isinstance(n, ast.FunctionDef)
                      and n.name == "_credential")
        gets = [n for n in ast.walk(helper) if isinstance(n, ast.Call)
                and ast.unparse(n.func) == "os.environ.get"]
        self.assertEqual(len(gets), 1)
        self.assertEqual(ast.literal_eval(gets[0].args[1]), "")
        loader = next(n for n in TREE.body if isinstance(n, ast.FunctionDef)
                      and n.name == "_require_credentials")
        self.assertEqual([n.value for n in ast.walk(loader) if isinstance(n, ast.Constant)],
                         [ID, SECRET])
        for node in TREE.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                self.assertNotIn("ALIYUN_CAPTCHA_AK", ast.unparse(node))

    def test_missing_partial_empty_and_whitespace_fail_closed(self):
        for values in ({}, {ID: "synthetic-id"}, {SECRET: "synthetic-secret"},
                       {ID: "", SECRET: "synthetic-secret"},
                       {ID: "synthetic-id", SECRET: " \t"}):
            with self.subTest(fields=sorted(values)), patch.dict(os.environ, values, clear=True):
                with self.assertRaises(self.module.AliyunCredentialError) as caught:
                    self.module._require_credentials()
                self.assertNotIn("synthetic", str(caught.exception))

    def test_explicit_legacy_environment_values_are_preserved(self):
        with patch.dict(os.environ, {ID: "synthetic-id", SECRET: "synthetic-secret"}):
            self.assertEqual(self.module._require_credentials(),
                             ("synthetic-id", "synthetic-secret"))

    def test_private_files_take_precedence(self):
        with tempfile.TemporaryDirectory(dir=BACKEND) as directory:
            paths = {}
            for name in (ID, SECRET):
                path = Path(directory) / name
                path.write_text("synthetic-file-value\n", encoding="utf-8")
                path.chmod(0o600)
                paths[name + "_FILE"] = str(path)
            with patch.dict(os.environ, {ID: "synthetic-env", SECRET: "synthetic-env", **paths}):
                self.assertEqual(self.module._require_credentials(),
                                 ("synthetic-file-value", "synthetic-file-value"))

    def test_bad_file_never_falls_back_or_discloses_values_or_paths(self):
        with tempfile.TemporaryDirectory(dir=BACKEND) as directory:
            path = Path(directory) / "private-fixture"
            for content, mode in ((b"synthetic-secret", 0o644), (b"", 0o600),
                                  (b"\xffsynthetic-secret", 0o600)):
                path.write_bytes(content)
                path.chmod(mode)
                with patch.dict(os.environ, {ID: "synthetic-id", SECRET: "synthetic-secret",
                                              SECRET + "_FILE": str(path)}):
                    with self.assertRaises(self.module.AliyunCredentialError) as caught:
                        self.module._require_credentials()
                    message = str(caught.exception)
                    self.assertNotIn(str(path), message)
                    self.assertNotIn("synthetic", message)
            for value in ("", str(Path(directory) / "missing"), directory):
                with patch.dict(os.environ, {ID: "synthetic-id", SECRET: "synthetic-secret",
                                              SECRET + "_FILE": value}):
                    with self.assertRaises(self.module.AliyunCredentialError):
                        self.module._require_credentials()

    def test_guards_precede_external_action_entry_points_without_running_them(self):
        names = {"solve_aliyun", "_fetch_live_cfg", "live_captcha_cfg",
                 "mint_via_node", "mint_param", "_verify_param_in_page", "_sign"}
        functions = {n.name: n for n in TREE.body
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for name in names:
            body = functions[name].body
            first = body[1] if isinstance(body[0], ast.Expr) and isinstance(
                body[0].value, ast.Constant) else body[0]
            calls = [n for n in ast.walk(first) if isinstance(n, ast.Call)]
            self.assertEqual(len(calls), 1, name)
            self.assertEqual(ast.unparse(calls[0].func), "_require_credentials", name)
        main_try = next(n for n in functions["main"].body if isinstance(n, ast.Try))
        self.assertEqual(ast.unparse(main_try.body[0]), "_require_credentials()")
        # Every module-level direct network/process entry is guarded; no execution here.
        for name, function in functions.items():
            for call in ast.walk(function):
                if isinstance(call, ast.Call) and ast.unparse(call.func) in {
                    "subprocess.run", "urllib.request.build_opener", "async_playwright",
                }:
                    self.assertIn(name, names)


if __name__ == "__main__":
    unittest.main()
