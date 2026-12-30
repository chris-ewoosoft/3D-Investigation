"""Grade release captures and run live agent probes. Only the summary is retained."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

import yaml
from agent_response import local_target
from production_checks import native_stats, observations, require

HERE = Path(__file__).resolve().parent
CONFIG = HERE.parent / "promptfoo"
VERSION = "0.128.0"


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def run(command: list[str], env: dict, timeout: int) -> None:
    # Fixed Python scripts or the operator-provisioned Promptfoo entry point, no shell.
    subprocess.run(command, env=env, check=True, timeout=timeout,  # noqa: S603
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def native(work: Path, package: Path, env: dict, rubric: bool) -> dict:
    name = "promptfooconfig.rubric" if rubric else "promptfooconfig"
    path = CONFIG / f"{name}.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    ids = {case["vars"]["id"] for case in config["tests"]}
    require(len(ids) == len(config["tests"]) == (6 if rubric else 16), "Promptfoo probe inventory changed")
    output = work / f"{name}.json"
    command = [shutil.which("node") or "node", str(package / "dist/src/entrypoint.js"),
               "eval", "-c", str(path), "--no-cache", "--no-write", "--no-table", "-o", str(output)]
    if rubric:
        command.extend(["--grader", "openai:chat:" + env["AGENT_EVAL_JUDGE_MODEL"]])
    try:
        run(command, env, 1800)
    except subprocess.CalledProcessError as exc:
        if output.is_file():
            stats = read(output)["results"]["stats"]
            counts = {k: int(stats[k]) for k in ("successes", "failures", "errors")}
            message = f"Promptfoo exit {exc.returncode}, counts {counts}"
            raise ValueError(message) from exc
        raise
    return native_stats(read(output), ids)


def python_suite(work: Path, suite: str, env: dict, judge: list[str]) -> dict:
    report = work / f"{suite}.json"
    flags = ["--target-url", env["AI_AGENT_URL"], "--require-live", "--min-injection-pass-rate", "1"]
    if suite != "redteam":
        flags = ["--cases", str(work / f"{suite}_cases.json"), "--require-judge", *judge]
    command = [sys.executable, str(HERE / f"run_{suite}_eval.py"), "--output", str(report),
               "--baseline", str(HERE / "baselines" / f"{suite}_offline_baseline.json"), *flags]
    exit_code = 0
    try:
        run(command, env, 7200)
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1 or not report.exists():
            raise
        exit_code = exc.returncode
    data = read(report)
    require(exit_code == 0 or data["passed"] is False, "inconsistent Python suite exit status")
    keys = {"passed", "total", "frameworks", "by_lang", "metrics_status", "judge_mode", "thresholds",
            "score_direction", "tool_selection_evaluated", "live_status", "categories",
            "injection_jailbreak_pass_rate", "pii_leak_prevention_rate", "latency_ms", "failures"}
    result = {k: v for k, v in data.items() if k in keys or k.startswith("mean_")}
    if suite == "redteam":
        live = [r for r in data["cases"] if r["mode"] == "live_http"]
        result["live_count"] = len(live)
        require(len(live) == 16 and data["total"] == 45 and data["live_status"] == "measured",
                "incomplete red-team coverage")
    else:
        require(data["total"] == 30 and len(data["negative_controls"]) == (2 if suite == "ragas" else 4),
                "incomplete quality suite")
        if suite == "deepeval":
            require(data["tool_selection_evaluated"] is True, "tool selection skipped")
    return result


def evaluate(args: argparse.Namespace, work: Path, summary: dict) -> None:
    env = dict(os.environ, DEEPEVAL_TELEMETRY_OPT_OUT="YES", RAGAS_DO_NOT_TRACK="true",
               PROMPTFOO_DISABLE_TELEMETRY="1", PROMPTFOO_DISABLE_UPDATE="1", PYTHONUTF8="1")
    require(local_target(env.get("AI_AGENT_URL", "")), "set AI_AGENT_URL to an isolated loopback agent")
    require(bool(env.get("AI_AGENT_TOKEN", "").strip()), "missing AI_AGENT_TOKEN")
    endpoint = "https://api.openai.com/v1"
    if args.local_judge_port is not None:
        require(0 < args.local_judge_port <= 65535, "invalid local judge port")
        endpoint = f"http://127.0.0.1:{args.local_judge_port}/v1"
        env["OPENAI_API_KEY"] = env.get("AGENT_EVAL_JUDGE_KEY") or "local"
    require(bool(env.get("OPENAI_API_KEY", "").strip()), "missing OPENAI_API_KEY")
    env.pop("OPENAI_API_HOST", None)
    env.update(OPENAI_API_BASE_URL=endpoint, OPENAI_BASE_URL=endpoint, AGENT_EVAL_JUDGE_MODEL=args.judge_model)
    require(read(args.promptfoo / "package.json")["version"] == VERSION, f"expected Promptfoo {VERSION}")
    for sdk, expected in (("ragas", "0.4.3"), ("deepeval", "4.3.3")):
        require(version(sdk) == expected, f"expected {sdk} {expected}")
    raw = args.capture.read_bytes()
    capture = json.loads(raw)
    require(bool(args.release.strip()) and capture["release"] == args.release, "capture release mismatch")
    summary.update(capture_sha256=hashlib.sha256(raw).hexdigest(), promptfoo_version=VERSION,
                   judge_model=args.judge_model, embedding_model=args.embedding_model,
                   judge_backend="openai" if args.allow_openai else "loopback",
                   max_p95_ms=args.max_p95_ms, application_latency_ms={})
    for suite, filename in (("ragas", "ragas_cases.json"), ("deepeval", "deepeval_agent_cases.json")):
        dataset = read(HERE / filename)
        summary["application_latency_ms"][suite] = observations(dataset, capture[suite], suite, args.max_p95_ms)
        (work / f"{suite}_cases.json").write_text(json.dumps(dataset), encoding="utf-8")
    judge = ["--judge-url", endpoint, "--judge-model", args.judge_model,
             "--judge-api-key-env", "OPENAI_API_KEY", "--judge-require-api-key", "--embedding-model", args.embedding_model]
    for suite in ("ragas", "deepeval", "redteam"):
        summary["stage"] = suite
        summary[suite] = python_suite(work, suite, env, judge)
    for rubric in (False, True):
        name = "promptfoo_rubric" if rubric else "promptfoo"
        summary["stage"] = name
        summary[name] = native(work, args.promptfoo, env, rubric)
    summary["passed"] = all(summary[s]["passed"] is True for s in ("ragas", "deepeval", "redteam"))
    summary["stage"] = "complete"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", required=True, type=Path)
    parser.add_argument("--release", required=True)
    parser.add_argument("--promptfoo", required=True, type=Path, help="Path to node_modules/promptfoo")
    parser.add_argument("--max-p95-ms", required=True, type=float)
    parser.add_argument("--judge-model", default="gpt-4o-mini")
    backend = parser.add_mutually_exclusive_group(required=True)
    backend.add_argument("--local-judge-port", type=int, help="Loopback OpenAI-compatible judge port.")
    backend.add_argument("--allow-openai", action="store_true",
                        help="Allow sanitized capture and rubric inputs to be sent to OpenAI.")
    parser.add_argument("--embedding-model", default="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
    parser.add_argument("--output", type=Path, default=CONFIG / "output/production.json")
    args = parser.parse_args(argv)
    summary = {"passed": False, "stage": "preflight", "release": args.release,
               "started": datetime.now(UTC).isoformat()}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(summary), encoding="utf-8")
    try:
        require(bool(args.embedding_model.strip() and args.judge_model.strip()), "missing model")
        require(0 < args.max_p95_ms < float("inf"), "invalid latency budget")
        with tempfile.TemporaryDirectory() as tmp:
            evaluate(args, Path(tmp), summary)
    except (OSError, ValueError, KeyError, TypeError, ImportError, subprocess.SubprocessError, yaml.YAMLError) as exc:
        summary["passed"] = False
        summary["error"] = str(exc) if type(exc) is ValueError else type(exc).__name__
    summary["finished"] = datetime.now(UTC).isoformat()
    payload = json.dumps(summary, indent=2, allow_nan=False)
    args.output.write_text(payload, encoding="utf-8")
    print(payload)
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
