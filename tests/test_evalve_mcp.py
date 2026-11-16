"""Smoke-test the stdio protocol and fixed target/working directory."""

import asyncio
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

SERVER_SCRIPT = Path(__file__).resolve().parents[1] / "evalve-loop/scripts/evalve_mcp.py"


@unittest.skipUnless(importlib.util.find_spec("mcp"), "install MCP 2.x to test the stdio server")
class StdioTest(unittest.TestCase):
    def test_tools_are_available_and_reject_unrelated_server_or_prompt(self):
        from mcp.client import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        async def check(root):
            child_env = {"PYTHONPATH": os.environ["PYTHONPATH"]} if "PYTHONPATH" in os.environ else {}
            transport = stdio_client(StdioServerParameters(
                command=sys.executable,
                args=["-B", str(SERVER_SCRIPT), "--server", "https://evalve.example.test",
                      "--project-root", str(root)],
                env=child_env,
            ))
            async with transport as (receive, send), ClientSession(receive, send, read_timeout_seconds=5) as client:
                await client.initialize()
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                self.assertEqual(set(tools), {
                    "loop_preflight", "loop_next", "loop_start", "loop_watch", "loop_collect",
                    "loop_evidence", "loop_report",
                })
                self.assertFalse(tools["loop_start"].annotations.read_only_hint)
                self.assertTrue(tools["loop_evidence"].annotations.read_only_hint)
                wrong = await client.call_tool("loop_preflight", {
                    "settings": {"server_url": "https://other.example.test"},
                })
                self.assertFalse(wrong.structured_content["ok"])
                self.assertIn("different Kitaru server", wrong.structured_content["error"])
                escape = await client.call_tool("loop_start", {
                    "slug": "test-loop", "prompt_file": "../other.txt",
                })
                self.assertFalse(escape.structured_content["ok"])
                self.assertIn("inside the agent project", escape.structured_content["error"])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            root.mkdir()
            (root.parent / "other.txt").touch()
            asyncio.run(check(root))
