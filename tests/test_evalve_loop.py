"""Pin the decisions of the Evalve loop runner.

Each test feeds the runner a fixed series of run results through a fake Kitaru
CLI and checks the action it chooses next. The runner under test defaults to
evalve-loop/scripts/loop.py. Set EVALVE_LOOP_RUNNER to test another copy.
"""

import importlib.util
import json
import os
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
RUNNER = Path(os.environ.get("EVALVE_LOOP_RUNNER") or ROOT / "evalve-loop/scripts/loop.py")
spec = importlib.util.spec_from_file_location("evalve_loop", RUNNER)
loop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loop)

COHORT_VERSION = "00000000-0000-4000-8000-000000000001"
SERVER = "https://kitaru.example.test"
AGENT_VERSION = {
    "id": "agent-version", "agent_id": "agent", "version": 1,
    "run_spec": {"env": {"OPENAI_MODEL": "baseline-model"}},
}
START = Namespace(model=None, prompt_file=None, change=None, baseline_model=None, estimate_usd=None)


class RunnerTest(unittest.TestCase):
    def setUp(self):
        project = tempfile.TemporaryDirectory()
        self.addCleanup(project.cleanup)
        self.project = Path(project.name)
        self.experiments = []
        self.runs_by_key = {}
        self.submitted_keys = []
        self.lose_response = False
        self.passed = None
        self.replay_cost = "0.10"
        kitaru = patch.object(loop, "kitaru", side_effect=self.fake_kitaru)
        kitaru.start()
        self.addCleanup(kitaru.stop)

    def preflight(self, **limits):
        settings = {
            "name": "Test loop", "server_url": SERVER, "cohort_version_id": COHORT_VERSION,
            "evaluators": [{"ref": "policy@1"}], "allowed_changes": ["system_prompt"],
            "tool_policy": {"default": {"type": "history", "scope": "baseline", "on_miss": "fail"}},
            "required_consecutive_greens": 2, "max_attempts": 10, "budget_usd": "1.00",
        }
        self.config_path = self.project / "evalve-loop.json"
        self.config_path.write_text(json.dumps(settings | limits))
        self.config = loop.load_config(self.config_path)
        self.config["_dir"].mkdir(parents=True)
        loop.preflight(self.config, None)

    def experiment(self, ref):
        return next((e for e in self.experiments if ref in (e["id"], e["name"])), None)

    def published(self, prefix, lap=0):
        return loop.metadata(prefix, self.experiment(f"test-loop-round-{lap}")["description"])

    def fake_kitaru(self, _config, *args, check=True):
        def item(value):
            return {"ok": True, "item": value}

        def flag(name):
            return args[args.index(name) + 1]

        if args == ("status",):
            return item({"authentication": "authenticated", "server_url": SERVER})
        if args[:3] == ("cohort", "version", "get"):
            return item({"cohort_id": "cohort", "session_count": 1})
        if args[:2] == ("cohort", "get"):
            return item({"agent_id": "agent"})
        if args[:2] == ("session", "list"):
            return {"items": [{"id": "recorded", "agent_version_id": AGENT_VERSION["id"], "cost": "0.10"}]}
        if args[:3] == ("agent", "version", "list"):
            return {"items": [AGENT_VERSION]}
        if args[:3] == ("agent", "version", "get"):
            return item(AGENT_VERSION)
        if args[:2] == ("evaluator", "get"):
            return item({"name": "policy"})
        if args[:3] == ("evaluator", "version", "get"):
            return item({"id": "policy-version"})
        if args[:2] == ("experiment", "get"):
            found = self.experiment(args[2])
            return item(found) if found else {"ok": False, "error": {"kind": "not_found"}}
        if args[:2] == ("experiment", "create"):
            created = {
                "id": f"experiment-{len(self.experiments)}", "name": args[2], "agent_id": flag("--agent"),
                "description": flag("--description"), "tool_policy": json.loads(flag("--tool-policy")),
                "override": json.loads(flag("--override")) if "--override" in args else None,
                "evaluators": [{"evaluator": "policy", "version": 1, "params": {}, "connection_id": None}],
            }
            self.experiments.append(created)
            return item(created)
        if args[:2] == ("experiment", "update"):
            updated = self.experiment(args[2])
            updated["description"] = flag("--description")
            return item(updated)
        if args[:3] == ("experiment", "run", "start"):
            key = flag("--idempotency-key")
            self.submitted_keys.append(key)
            run = self.runs_by_key.setdefault(key, {
                "id": f"run-{len(self.runs_by_key) + 1}", "status": "completed", "experiment_id": args[3],
            })
            if self.lose_response:
                self.lose_response = False
                raise SystemExit("Simulated lost submission response")
            return item({"run": run})
        if args[:3] == ("experiment", "run", "get"):
            return item(next(run for run in self.runs_by_key.values() if run["id"] == args[3]))
        if args[:2] == ("replay", "list"):
            return {"items": [{"id": "replay", "baseline_session_id": "recorded", "result_session_id": "result", "status": "completed"}]}
        if args[:2] == ("evaluation", "list"):
            verdict = {"session_id": "result", "evaluator_version_id": "policy-version", "passed": self.passed}
            return {"items": [] if self.passed is None else [verdict]}
        if args[:2] == ("session", "get"):
            return item({"status": "completed", "cost": self.replay_cost})
        self.fail(f"Unexpected Kitaru call: {args}")

    def replay(self, verdict, outcome, next_action, lap=0, args=START):
        """Submit one full-cohort run, score it, and check the runner's next action."""
        self.passed = verdict
        submission = loop.start(self.config, args)
        self.assertEqual(submission["lap"], lap)
        result = loop.collect(self.config, Namespace(run_id=submission["run_id"]))
        self.assertEqual(result["outcome"], outcome)
        self.assertEqual(result["next"]["action"], next_action)
        return result["next"]

    def red_baseline(self):
        """Finish lap 0 with a red, so the runner asks for the first candidate."""
        self.replay(False, "red", "replay")
        step = self.replay(True, "green", "start_candidate")
        self.assertEqual(step["lap"], 1)

    def prompt_candidate(self, prompt, change="Tighten the refund rule"):
        (self.project / "candidate.txt").write_text(prompt)
        return Namespace(model=None, prompt_file=Path("candidate.txt"), change=change,
                         baseline_model=None, estimate_usd=None)

    def model_candidate(self, model, estimate_usd=None):
        return Namespace(model=model, prompt_file=None, change=f"Try {model}",
                         baseline_model=None, estimate_usd=estimate_usd)


class BaselineTest(RunnerTest):
    """Lap 0: the unchanged agent."""

    def test_red_baseline_still_requires_two_fully_scored_runs(self):
        self.preflight()
        self.replay(False, "red", "replay")
        self.replay(None, "incomplete", "retry")
        self.replay(True, "green", "start_candidate")

    def test_incomplete_baseline_breaks_the_green_streak(self):
        self.preflight()
        self.replay(True, "green", "replay")
        self.assertEqual(self.replay(None, "incomplete", "retry")["green_streak"], 0)
        self.replay(True, "green", "replay")
        self.assertEqual(self.replay(True, "green", "stop_success")["lap"], 0)

    def test_budget_blocks_next_submission_using_estimated_missing_cost(self):
        self.preflight(budget_usd="0.19")
        self.replay_cost = None
        step = self.replay(None, "incomplete", "retry")
        self.assertEqual(step["accounted_cost_usd"], "0.10")
        self.assertEqual(loop.start(self.config, START)["action"], "stop_budget")
        self.assertEqual(loop.start(self.config, START)["action"], "stop_budget")
        self.assertEqual(len(self.submitted_keys), 1)

    def test_attempt_cap_counts_incomplete_runs(self):
        self.preflight(max_attempts=2)
        self.replay(False, "red", "replay")
        self.replay(None, "incomplete", "stop_attempt_cap")
        self.assertEqual(loop.start(self.config, START)["action"], "stop_attempt_cap")
        self.assertEqual(len(self.submitted_keys), 2)

    def test_interrupted_submission_resumes_with_the_same_key(self):
        self.preflight()
        self.lose_response = True
        with self.assertRaisesRegex(SystemExit, "lost submission response"):
            loop.start(self.config, START)
        pending = loop.load_state(self.config)
        self.assertEqual(loop.decide(self.config, pending)["action"], "resume_start")
        self.assertEqual(loop.start(self.config, START)["run_id"], "run-1")
        self.assertEqual(len(self.submitted_keys), 2)
        self.assertEqual(self.submitted_keys[0], self.submitted_keys[1])
        self.assertEqual(len(self.runs_by_key), 1)
        settled = loop.load_state(self.config)
        self.assertEqual(loop.decide(self.config, settled)["attempts"], 1)
        self.assertEqual(loop.decide(self.config, settled)["action"], "collect")

    def test_watch_returns_failed_run_as_terminal(self):
        response = {"ok": False, "error": {"kind": "remote_failed", "details": {"receipt": {
            "run": {"id": "run-1", "status": "failed", "error": "worker failed"},
            "terminal": True,
        }}}}
        with patch.object(loop, "kitaru", return_value=response):
            result = loop.watch({}, Namespace(run_id="run-1", timeout=15))
        self.assertEqual(result, {"run_id": "run-1", "status": "failed", "terminal": True, "error": "worker failed"})

    def test_baseline_change_flags_are_refused(self):
        self.preflight()
        self.replay(False, "red", "replay")
        with self.assertRaisesRegex(SystemExit, "Omit change flags"):
            loop.start(self.config, self.prompt_candidate("New prompt"))
        self.assertEqual(len(self.submitted_keys), 1)

    def test_changed_config_after_preflight_is_refused(self):
        self.preflight()
        settings = json.loads(self.config_path.read_text())
        self.config_path.write_text(json.dumps(settings | {"max_attempts": 11}))
        with self.assertRaisesRegex(SystemExit, "config changed after preflight"):
            loop.load_state(loop.load_config(self.config_path))


class CandidateTest(RunnerTest):
    """Laps 1 and up: one prompt or model override per lap."""

    def test_prompt_candidate_wins_with_consecutive_greens(self):
        self.preflight()
        self.red_baseline()
        self.replay(True, "green", "replay", lap=1, args=self.prompt_candidate("New prompt"))
        self.assertEqual(self.replay(True, "green", "stop_success", lap=1)["lap"], 1)
        self.assertEqual([e["name"] for e in self.experiments], ["test-loop-round-0", "test-loop-round-1"])
        self.assertIsNone(self.experiment("test-loop-round-0")["override"])
        self.assertEqual(self.experiment("test-loop-round-1")["override"], {"system_prompt": "New prompt"})
        self.assertEqual(loop.start(self.config, START)["action"], "stop_success")
        self.assertEqual(len(self.submitted_keys), 4)

    def test_candidate_ends_on_its_first_red(self):
        self.preflight()
        self.red_baseline()
        step = self.replay(False, "red", "start_candidate", lap=1, args=self.prompt_candidate("Prompt A"))
        self.assertEqual(step["lap"], 2)
        self.replay(True, "green", "replay", lap=2, args=self.prompt_candidate("Prompt B"))
        self.assertEqual(self.experiment("test-loop-round-2")["override"], {"system_prompt": "Prompt B"})

    def test_incomplete_candidate_is_retried_and_breaks_the_streak(self):
        self.preflight()
        self.red_baseline()
        self.replay(True, "green", "replay", lap=1, args=self.prompt_candidate("New prompt"))
        self.assertEqual(self.replay(None, "incomplete", "retry", lap=1)["green_streak"], 0)
        self.replay(True, "green", "replay", lap=1)
        self.assertEqual(self.replay(True, "green", "stop_success", lap=1)["attempts"], 6)

    def test_candidate_needs_a_change_summary_and_one_override(self):
        self.preflight()
        self.red_baseline()
        with self.assertRaisesRegex(SystemExit, "Start a candidate with one of"):
            loop.start(self.config, START)
        missing_summary = self.prompt_candidate("New prompt", change=None)
        with self.assertRaisesRegex(SystemExit, "Start a candidate with one of"):
            loop.start(self.config, missing_summary)
        self.assertEqual(len(self.submitted_keys), 2)
        self.assertEqual(loop.decide(self.config, loop.load_state(self.config))["action"], "start_candidate")

    def test_an_override_is_tried_only_once(self):
        self.preflight()
        self.red_baseline()
        self.replay(False, "red", "start_candidate", lap=1, args=self.prompt_candidate("Prompt A"))
        with self.assertRaisesRegex(SystemExit, "already been tried"):
            loop.start(self.config, self.prompt_candidate("Prompt A"))
        self.assertEqual(len(self.submitted_keys), 3)

    def test_prompt_candidate_must_be_nonempty_and_change_the_baseline(self):
        (self.project / "baseline.txt").write_text("Baseline prompt")
        self.preflight(baseline_prompt_file="baseline.txt")
        self.red_baseline()
        for prompt in ("  \n", "Baseline prompt"):
            with self.assertRaisesRegex(SystemExit, "nonempty system prompt that changes the baseline"):
                loop.start(self.config, self.prompt_candidate(prompt))
        self.assertEqual(len(self.submitted_keys), 2)

    def test_prompt_candidate_must_be_an_allowed_change(self):
        self.preflight(allowed_changes=["model"], allowed_models=["other-model"])
        self.red_baseline()
        with self.assertRaisesRegex(SystemExit, "must enable system prompt changes"):
            loop.start(self.config, self.prompt_candidate("New prompt"))
        self.assertEqual(len(self.submitted_keys), 2)

    def test_model_candidate_must_be_allowed_and_differ_from_the_baseline(self):
        self.preflight(allowed_changes=["system_prompt", "model"], allowed_models=["baseline-model", "other-model"])
        self.red_baseline()
        with self.assertRaisesRegex(SystemExit, "must be selected in the form"):
            loop.start(self.config, self.model_candidate("unlisted-model", estimate_usd="0.25"))
        with self.assertRaisesRegex(SystemExit, "differs from the baseline"):
            loop.start(self.config, self.model_candidate("baseline-model", estimate_usd="0.25"))
        self.assertEqual(len(self.submitted_keys), 2)

    def test_model_candidate_must_be_an_allowed_change(self):
        self.preflight()
        self.red_baseline()
        with self.assertRaisesRegex(SystemExit, "must be selected in the form"):
            loop.start(self.config, self.model_candidate("other-model", estimate_usd="0.25"))

    def test_model_candidate_needs_its_own_cost_estimate(self):
        self.preflight(allowed_changes=["model"], allowed_models=["other-model"])
        self.red_baseline()
        with self.assertRaisesRegex(SystemExit, "supply start --estimate-usd"):
            loop.start(self.config, self.model_candidate("other-model"))
        self.assertEqual(len(self.submitted_keys), 2)
        self.passed = True
        submission = loop.start(self.config, self.model_candidate("other-model", estimate_usd="0.25"))
        self.assertEqual((submission["lap"], submission["estimated_cost_usd"]), (1, "0.25"))
        self.assertEqual(self.experiment("test-loop-round-1")["override"], {"model": "other-model"})
        result = loop.collect(self.config, Namespace(run_id=submission["run_id"]))
        self.assertEqual(result["next"]["action"], "replay")
        self.assertEqual(self.replay(True, "green", "stop_success", lap=1)["lap"], 1)

    def test_attempt_cap_stops_a_candidate_without_a_winner(self):
        self.preflight(max_attempts=3)
        self.red_baseline()
        self.replay(True, "green", "stop_attempt_cap", lap=1, args=self.prompt_candidate("New prompt"))
        result = self.published(loop.RESULT_PREFIX)
        self.assertEqual((result["status"], result["winner_lap"], result["attempts"]), ("stop_attempt_cap", None, 3))

    def test_budget_stops_before_a_candidate_that_would_exceed_it(self):
        self.preflight(budget_usd="0.25")
        self.red_baseline()
        step = loop.start(self.config, self.prompt_candidate("New prompt"))
        self.assertEqual(step["action"], "stop_budget")
        self.assertIn("would exceed the budget", step["reason"])
        self.assertEqual(len(self.submitted_keys), 2)
        self.assertEqual(len(loop.load_state(self.config)["laps"]), 1)
        self.assertEqual(loop.start(self.config, START)["action"], "stop_budget")


class PublishedResultTest(RunnerTest):
    """The two lines on the control experiment that the Evalve dashboard reads."""

    def test_control_experiment_carries_the_loop_settings(self):
        self.preflight()
        self.replay(True, "green", "replay")
        settings = self.published(loop.SETTINGS_PREFIX)
        loop_id = settings.pop("loop_id")
        self.assertEqual(loop_id, loop.load_state(self.config)["loop_id"])
        self.assertEqual(settings, {
            "schema_version": 1, "lap": 0, "name": "Test loop", "agent_version_id": "agent-version",
            "cohort_version_id": COHORT_VERSION, "evaluators": ["policy@1"],
            "allowed_changes": ["system_prompt"], "allowed_models": [],
            "required_consecutive_greens": 2, "max_attempts": 10, "budget_usd": "1.00",
        })

    def test_candidate_experiment_carries_only_its_lap(self):
        self.preflight()
        self.red_baseline()
        self.replay(True, "green", "replay", lap=1, args=self.prompt_candidate("New prompt"))
        settings = self.published(loop.SETTINGS_PREFIX, lap=1)
        self.assertEqual(set(settings), {"schema_version", "loop_id", "lap"})
        self.assertEqual(settings["lap"], 1)
        description = self.experiment("test-loop-round-1")["description"]
        self.assertTrue(description.startswith("Round 1: Tighten the refund rule"))

    def test_result_line_names_the_winning_lap(self):
        self.preflight()
        self.red_baseline()
        self.replay(True, "green", "replay", lap=1, args=self.prompt_candidate("New prompt"))
        self.assertEqual(self.published(loop.RESULT_PREFIX)["status"], "running")
        self.replay(True, "green", "stop_success", lap=1)
        result = self.published(loop.RESULT_PREFIX)
        self.assertEqual((result["status"], result["winner_lap"], result["attempts"]), ("stop_success", 1, 4))
        self.assertEqual(result["baseline_model"], "baseline-model")
        self.assertEqual((result["recorded_cost_usd"], result["accounted_cost_usd"]), ("0.40", "0.40"))
        baseline, candidate = result["laps"]
        self.assertEqual((baseline["lap"], baseline["green"], baseline["red"], baseline["green_streak"]), (0, 1, 1, 1))
        self.assertEqual((candidate["lap"], candidate["green"], candidate["red"], candidate["green_streak"]), (1, 2, 0, 2))
        self.assertEqual(candidate["experiment_id"], self.experiment("test-loop-round-1")["id"])
        self.assertEqual(candidate["runs"], [
            {"run_id": "run-3", "outcome": "green", "passed": 1, "failed": 0, "unscored": 0},
            {"run_id": "run-4", "outcome": "green", "passed": 1, "failed": 0, "unscored": 0},
        ])

    def test_report_returns_the_same_result_it_publishes(self):
        self.preflight()
        self.replay(True, "green", "replay")
        self.replay(True, "green", "stop_success")
        report = loop.report(self.config, None)
        report.pop("report")
        self.assertEqual(report, self.published(loop.RESULT_PREFIX))
        self.assertEqual((report["status"], report["winner_lap"]), ("stop_success", 0))




class SharedRunnerTest(RunnerTest):
    """Exercise recovery from a second runner with no copy of local loop state."""

    def setUp(self):
        super().setUp()
        self.saved = None
        self.lease = None
        self.account = "starter"
        self.clock = loop.datetime.fromisoformat("2026-01-01T10:00:00+00:00")
        self.fail_publish = False
        api = patch.object(loop.BackendStore, "call", autospec=True, side_effect=self.backend_call)
        api.start()
        self.addCleanup(api.stop)
        self.second = self.project / "second-checkout"
        self.second.mkdir()

    def backend_call(self, _store, method, suffix="", body=None):
        copy = lambda payload: json.loads(json.dumps(payload))
        if method == "GET":
            if self.saved is None:
                raise loop.BackendError(404, "Not found")
            return copy(self.saved)
        if method == "POST" and not suffix:
            self.saved = {"settings": copy(body["settings"]), "starter_id": self.account, "revision": 0,
                          "document": {"state": copy(body["state"]), "pending_publish": False,
                                       "report": None, "result": None, "evidence": {}}}
            return copy(self.saved)
        if self.account != self.saved["starter_id"]:
            raise loop.BackendError(403, "Only the starter can advance this loop.")
        if method == "POST" and suffix == "/lease":
            self.assertIsNone(self.lease)
            self.lease = "lease-token"
            return {"token": self.lease, "server_time": self.clock.isoformat()}
        if method == "POST" and suffix == "/lease/release":
            self.assertEqual(self.lease, body["token"])
            self.lease = None
            return None
        if method == "PUT":
            self.assertEqual(self.lease, body["token"])
            self.assertEqual(self.saved["revision"], body["revision"])
            self.saved["revision"] += 1
            self.saved["document"] = copy(body["document"])
            return copy(self.saved) | {"server_time": self.clock.isoformat()}
        self.fail(f"Unexpected backend call: {method} {suffix}")

    def fake_kitaru(self, cfg, *args, check=True):
        if args[:2] == ("experiment", "update") and self.fail_publish:
            raise SystemExit("Simulated Kitaru outage")
        if args[:3] == ("experiment", "run", "list"):
            return {"items": list(self.runs_by_key.values())}
        response = super().fake_kitaru(cfg, *args, check=check)
        if args[:3] == ("experiment", "run", "start"):
            response["item"]["run"].update(cohort_version_id=COHORT_VERSION, agent_version_id=AGENT_VERSION["id"])
        return response

    def preflight(self, **limits):
        from contextlib import ExitStack
        stack = self.enterContext(ExitStack())
        stack.enter_context(patch.dict(os.environ, {"KITARU_API_URL": SERVER}))
        create_local = loop.load_config
        with patch.object(loop, "load_config", side_effect=lambda *a: self.attach_store(create_local(*a))):
            super().preflight(storage="backend", **limits)

    @staticmethod
    def attach_store(config):
        config["_backend"] = loop.BackendStore(config["server_url"], config["_slug"])
        return config

    def resume(self, handler, args=None, command=None, server=SERVER):
        return loop.dispatch(Namespace(
            resume="test-loop", server=server, project_root=self.second, handler=handler, command=command,
            **vars(args or Namespace()),
        ), loop.argparse.ArgumentParser())

    def test_lost_response_is_recovered_on_a_second_machine_with_same_key(self):
        self.preflight()
        self.lose_response = True
        with self.assertRaisesRegex(SystemExit, "lost submission response"):
            self.resume(loop.start, START, "start")
        self.assertEqual(self.resume(loop.start, START, "start")["run_id"], "run-1")
        self.assertEqual(self.submitted_keys, [self.submitted_keys[0]] * 2)
        self.assertEqual(len(self.runs_by_key), 1)
        self.assertEqual(list(self.second.iterdir()), [])
        self.assertFalse((self.config["_dir"] / "state.json").exists())

    def test_expired_replay_never_resubmits_even_with_a_similar_existing_run(self):
        self.preflight()
        self.lose_response = True
        with self.assertRaisesRegex(SystemExit, "lost submission response"):
            self.resume(loop.start, START, "start")
        self.runs_by_key[self.submitted_keys[0]].update(
            cohort_version_id=COHORT_VERSION, agent_version_id=AGENT_VERSION["id"],
        )
        self.clock += loop.timedelta(minutes=15)
        step = self.resume(loop.start, START, "start")
        self.assertEqual((step["action"], step["matching_run_ids"]), ("paused_submission", ["run-1"]))
        self.assertEqual(len(self.submitted_keys), 1)
        self.runs_by_key.clear()
        step = self.resume(loop.start, START, "start")
        self.assertEqual((step["action"], step["matching_run_ids"]), ("paused_submission", []))
        self.assertEqual(len(self.submitted_keys), 1)

    def test_publish_failure_keeps_evidence_and_retries_only_for_starter(self):
        self.preflight(required_consecutive_greens=1)
        self.passed = True
        run_id = self.resume(loop.start, START, "start")["run_id"]
        self.fail_publish = True
        collected = self.resume(loop.collect, Namespace(run_id=run_id), "collect")
        self.assertTrue(collected["pending_publish"])
        self.assertFalse(self.published(loop.RESULT_PREFIX))
        self.account = "teammate"
        self.assertEqual(self.resume(loop.evidence, Namespace(run_id=run_id)), collected["evidence"])
        self.assertEqual(self.resume(loop.report)["status"], "stop_success")
        self.fail_publish = False
        self.assertTrue(self.resume(loop.next_action)["pending_publish"])
        with self.assertRaisesRegex(loop.BackendError, "Only the starter"):
            self.resume(loop.start, START, "start")
        self.account = "starter"
        self.assertFalse(self.resume(loop.next_action)["pending_publish"])
        self.assertEqual(self.published(loop.RESULT_PREFIX)["status"], "stop_success")
        self.assertEqual(len(self.submitted_keys), 1)

    def test_restored_host_is_readable_but_cannot_advance(self):
        self.preflight()
        restored = "https://restored.example.test"
        self.assertEqual(self.resume(loop.next_action, server=restored)["action"], "start_baseline")
        with self.assertRaisesRegex(loop.BackendError, "original server address"):
            self.resume(loop.start, START, "start", server=restored)
        self.assertEqual(self.submitted_keys, [])


if __name__ == "__main__":
    unittest.main()
