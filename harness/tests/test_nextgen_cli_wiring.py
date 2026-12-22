"""Integration-only seam; the real supervisor adapter has separate E2E tests."""

import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import sys
import types
import unittest
from unittest.mock import patch

from sqwidix.cli import main
from sqwidix.cli_plugins import CliPlugin, discover_plugins


class NextgenCliWiringTest(unittest.TestCase):
    def test_public_cli_dispatches_through_existing_plugin_seam(self):
        fake = types.ModuleType("harness.nextgen_supervisor")
        fake.__spec__ = importlib.machinery.ModuleSpec(fake.__name__, loader=None)
        seen = []

        def register(sub):
            parser = sub.add_parser("nextgen", help="isolated experimental pilot")
            parser.add_argument("nextgen_cmd", choices=("start", "status", "stop", "run-once"))
            parser.set_defaults(cmd="nextgen", _plugin_handler=lambda args, ctx: fake.handler(args, ctx))
            return parser

        def handler(args, ctx):
            del ctx
            return fake.nextgen_cli(["nextgen", args.nextgen_cmd])

        fake.nextgen_cli = lambda argv: seen.append(tuple(argv)) or 0
        fake.PLUGINS = (
            CliPlugin("nextgen", register=register, handler=handler, help_text="experimental pilot"),
        )
        with patch.dict(sys.modules, {"harness.nextgen_supervisor": fake}):
            self.assertTrue(any(plugin.name == "nextgen" for plugin in discover_plugins()))
            self.assertEqual(main(["nextgen", "status"]), 0)
        self.assertEqual(seen, [("nextgen", "status")])

    def test_top_level_version_does_not_import_supervisor(self):
        output = io.StringIO()
        with (
            patch.dict(sys.modules, {"harness.nextgen_supervisor": None}),
            patch.object(sys, "argv", ["sqwidix", "--version"]),
            contextlib.redirect_stdout(output),
        ):
            with self.assertRaises(SystemExit) as exited:
                main(["--version"])
        self.assertEqual(exited.exception.code, 0)
        self.assertIn("sqwidix", output.getvalue())

    def test_surfaces_does_not_require_optional_supervisor_module(self):
        def absent_nextgen(name, *args):
            if name in (".nextgen_supervisor", "harness.nextgen_supervisor"):
                return None
            return importlib.util.find_spec(name, *args)

        with (
            patch.dict(sys.modules, {"harness.nextgen_supervisor": None}),
            patch("harness.cli_plugins.find_spec", side_effect=absent_nextgen),
        ):
            self.assertEqual(main(["surfaces", "--json"], stdout=io.StringIO()), 0)
