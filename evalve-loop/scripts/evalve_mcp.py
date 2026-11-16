"""Serve the shared Evalve loop commands over local MCP stdio."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import logging
import math
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations

# The wheel gives the runner a distinct module name; the source pilot can
# still run directly alongside the downloadable runner.
if importlib.util.find_spec("evalve_loop_core") is not None:
    import evalve_loop_core as loop
else:
    import loop

SETTINGS = {
    "name", "hypothesis", "cohort_version_id", "evaluators", "tool_policy",
    "allowed_changes", "allowed_models", "required_consecutive_greens", "max_attempts",
    "budget_usd", "agent_version", "baseline_model", "baseline_estimate_usd", "baseline_prompt_file",
}


class LoopTools:
    def __init__(self, server: str, project_root: Path):
        self.server = loop.validate_backend_target(server)
        self.project_root = project_root.resolve(strict=True)
        if not self.project_root.is_dir():
            raise ValueError("The agent project root must be a directory.")
        # An installed tool has its own Kitaru CLI, even when its venv is
        # absent from the MCP client's PATH.
        cli = "kitaru.exe" if sys.platform == "win32" else "kitaru"
        self.kitaru = shutil.which(cli, path=str(Path(sys.executable).parent)) or cli

    def project_file(self, name: str | None) -> Path | None:
        if name is None:
            return None
        candidate = Path(name)
        path = (self.project_root / candidate).resolve(strict=True)
        if candidate.is_absolute() or not path.is_relative_to(self.project_root) or not path.is_file():
            raise ValueError("Choose a prompt file inside the agent project.")
        return path

    def preflight(self, settings: dict[str, Any]) -> dict:
        if set(settings) - SETTINGS - {"server_url"}:
            raise ValueError("Pass only the loop settings from the dashboard and the resolved replay settings.")
        if "server_url" in settings and loop.validate_backend_target(settings["server_url"]) != self.server:
            raise ValueError("The dashboard handoff targets a different Kitaru server.")
        settings = settings | {"server_url": self.server, "storage": "backend"}
        baseline_file = self.project_file(settings.get("baseline_prompt_file"))
        if baseline_file:
            settings["baseline_prompt_file"] = str(baseline_file.relative_to(self.project_root))
        cfg = loop.validate_config(settings, self.project_root / "evalve-loop.json", self.project_root)
        cfg["kitaru"] = self.kitaru
        cfg["_backend"] = loop.BackendStore(self.server, cfg["_slug"])
        return {"slug": cfg["_slug"], "preflight": loop.preflight(cfg, None)}

    def resume(self, slug: str, command: str, handler, **arguments) -> dict:
        def use_local_cli(cfg, args):
            cfg["kitaru"] = self.kitaru
            return handler(cfg, args)

        args = SimpleNamespace(resume=slug, server=self.server, project_root=self.project_root,
                               command=command, handler=use_local_cli, **arguments)
        return loop.dispatch(args, argparse.ArgumentParser())

    def watch(self, slug: str, run_id: str, timeout: float) -> dict:
        if not math.isfinite(timeout) or not 0 < timeout <= 60:
            raise ValueError("Watch for at most 60 seconds, then check again if the run is still active.")

        def handler(cfg, args):
            state = loop.load_state(cfg)
            if not any(a["run_id"] == run_id for lap in state["laps"] for a in lap["attempts"]):
                raise ValueError("This run ID does not belong to the loop.")
            return loop.watch(cfg, args)

        return self.resume(slug, "watch", handler, run_id=run_id, timeout=timeout)


def reply(payload: dict, *, error: bool = False) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        structured_content=payload,
        is_error=error,
    )


async def invoke(operation, *args, **kwargs) -> CallToolResult:
    try:
        return reply(await asyncio.to_thread(operation, *args, **kwargs))
    except (SystemExit, ValueError, OSError, loop.BackendError) as exc:
        return reply({"ok": False, "error": str(exc)}, error=True)


def build_server(tools: LoopTools) -> MCPServer:
    server = MCPServer("evalve", description="Run shared Evalve loops on the configured Kitaru server.")

    async def loop_preflight(settings: dict[str, Any]) -> CallToolResult:
        """Check exact inputs and save the preflight without submitting a replay."""
        return await invoke(tools.preflight, settings)

    async def loop_next(slug: str) -> CallToolResult:
        """Read the next action. For the starter, retry publishing previously saved evidence."""
        def handler(cfg, args):
            step = loop.next_action(cfg, args)
            snapshot = cfg["_backend"].snapshot
            return step | {"settings": snapshot["settings"],
                           "preflight": snapshot["document"]["state"]["preflight"]}

        return await invoke(tools.resume, slug, "next", handler)

    async def loop_start(
        slug: str, model: str | None = None, prompt_file: str | None = None, change: str | None = None,
        baseline_model: str | None = None, estimate_usd: str | None = None,
    ) -> CallToolResult:
        """Submit the next replay or recover its pending submission using the saved key."""
        if model is not None and prompt_file is not None:
            return reply({"ok": False, "error": "Choose one candidate override: model or prompt_file."}, error=True)

        def start():
            return tools.resume(slug, "start", loop.start, model=model, prompt_file=tools.project_file(prompt_file),
                                change=change, baseline_model=baseline_model, estimate_usd=estimate_usd)

        return await invoke(start)

    async def loop_watch(slug: str, run_id: str, timeout: float = 45) -> CallToolResult:
        """Watch one run that belongs to the loop, for the requested number of seconds."""
        return await invoke(tools.watch, slug, run_id, timeout)

    async def loop_collect(slug: str, run_id: str) -> CallToolResult:
        """Save the settled run's result and evidence, and publish the dashboard summary."""
        return await invoke(tools.resume, slug, "collect", loop.collect, run_id=run_id)

    async def loop_evidence(slug: str, run_id: str) -> CallToolResult:
        """Read a run's saved per-session evidence."""
        return await invoke(tools.resume, slug, "evidence", loop.evidence, run_id=run_id)

    async def loop_report(slug: str) -> CallToolResult:
        """Read the loop result and report from shared storage."""
        return await invoke(tools.resume, slug, "report", loop.report)

    for tool, read_only in (
        (loop_preflight, False), (loop_next, False), (loop_start, False), (loop_watch, True),
        (loop_collect, False), (loop_evidence, True), (loop_report, True),
    ):
        server.add_tool(tool, structured_output=True, annotations=ToolAnnotations(
            read_only_hint=read_only, destructive_hint=False, open_world_hint=True,
        ))
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, help="The Evalve deployment's HTTPS origin.")
    parser.add_argument("--project-root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    tools = LoopTools(args.server, args.project_root)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(build_server(tools).run_stdio_async())


if __name__ == "__main__":
    main()
