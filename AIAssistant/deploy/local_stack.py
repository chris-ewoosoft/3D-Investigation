"""Windows desktop supervisor. Own only processes launched in this session."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "Models"
RUNTIME = MODELS / ".local-runtime"
TEXT = MODELS / "Qwen3-8B-Q4_K_M.gguf"
SMALL = MODELS / "Qwen2.5-3B-Instruct-Q4_K_M.gguf"
REGISTRY = tomllib.loads((ROOT / "config/models.toml").read_text(encoding="utf-8"))
VISION = RUNTIME / "vision" / "SmolVLM-500M-Instruct-Q8_0.gguf"
PROJECTOR = VISION.with_name("mmproj-" + VISION.name)
PINS = {
    TEXT: REGISTRY["models"][0]["sha256"],
    SMALL: REGISTRY["fallback"]["sha256"],
    VISION: "9d4612de6a42214499e301494a3ecc2be0abdd9de44e663bda63f1152fad1bf4",
    PROJECTOR: "d1eb8b6b23979205fdf63703ed10f788131a3f812c7b1f72e0119d5d81295150",
}


def select_text(available_mib: int) -> Path:
    # Leave room for the vision process, KV cache, retrieval and desktop.
    if available_mib >= 9216:
        return TEXT
    if available_mib >= 6144:
        return SMALL
    msg = "Insufficient RAM for text, Vision and the desktop (need 6144 MiB free)"
    raise SystemExit(msg)


def verify(text: Path) -> None:
    for port in (4400, 4401, 4402):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
    for path in (text, VISION, PROJECTOR):
        digest = PINS[path]
        with path.open("rb") as model:
            if hashlib.file_digest(model, "sha256").hexdigest() != digest:
                msg = f"Model integrity failure: {path.name}"
                raise SystemExit(msg)


def stop(child: subprocess.Popen) -> None:
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def spawn(args: list[str], env: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen(  # noqa: S603 -- fixed executables and argv, no shell
        args, env=env, cwd=ROOT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        stdin=subprocess.DEVNULL,
    )


def wait_ready(child: subprocess.Popen, port: int, key: str) -> None:
    endpoint = "/v1/models" if port == 4400 else "/health"
    deadline = time.monotonic() + 240
    with httpx.Client(trust_env=False, timeout=2) as client:
        while time.monotonic() < deadline and child.poll() is None:
            try:
                r = client.get(f"http://127.0.0.1:{port}{endpoint}", headers={"Authorization": "Bearer " + key})
                if r.status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.4)
    msg = f"Service on port {port} failed readiness (exit={child.poll()})"
    raise SystemExit(msg)


def commands(text: Path) -> dict[int, list[str]]:
    cpu = [str(RUNTIME / "b13802" / "llama-server.exe"), "--host", "127.0.0.1", "--offline",
           "--no-webui", "--no-mmproj-offload", "-ngl", "0", "-np", "1", "-c", "8192", "-t", "4",
           "--log-disable"]
    return {
        4401: [*cpu, "--port", "4401", "-m", str(text), "--alias", "qt-text", "--reasoning", "off"],
        4402: [*cpu, "--port", "4402", "-m", str(VISION), "--alias", "qt-vision", "--mmproj", str(PROJECTOR)],
        4400: [str(RUNTIME / "gateway/Scripts/python.exe"), "-c",
               "from litellm.proxy.proxy_cli import run_server; run_server()",
               "--config", str(ROOT / "config/litellm.yaml"), "--host", "127.0.0.1", "--port", "4400"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", action="store_true", help="Run inference checks, then shut down")
    mode.add_argument("--qualify-gpu", action="store_true", help="Measure GPU workload eligibility through LiteLLM")
    mode.add_argument("--benchmark", action="store_true", help=argparse.SUPPRESS)
    mode.add_argument("--check-recovery", action="store_true", help="Exercise managed service restart and readiness")
    mode.add_argument("--check-load", type=int, metavar="SECONDS", help="Measure concurrent CPU traffic for 30–86400s")
    mode.add_argument("--check-routing", action="store_true", help="Test GPU admission and failover on a private stack")
    mode.add_argument("--qt", type=Path, help="Qt executable to run with the managed profile")
    parser.add_argument("--probe-small", action="store_true", help="Exercise lower-RAM model in --probe")
    args = parser.parse_args()
    if args.probe_small and not args.probe:
        parser.error("--probe-small requires --probe")
    if args.check_load is not None and not 30 <= args.check_load <= 86400:
        parser.error("--check-load requires a duration from 30 to 86400 seconds")
    import psutil
    available = psutil.virtual_memory().available // 2**20
    text = select_text(min(available, 8192) if args.probe_small else available)
    if args.benchmark and text != TEXT:
        parser.error("Benchmark requires the same 8B model on both routes")
    verify(text)
    print(f"CPU profile {text.name}, available RAM {available} MiB", flush=True)
    return supervise(args, text)


def child_environment(args: argparse.Namespace, master: str) -> tuple[dict[str, str], dict[str, str], list[str]]:
    base = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "APPDATA", "LOCALAPPDATA", "USERPROFILE",
        "HOMEDRIVE", "HOMEPATH", "PROGRAMFILES", "PROGRAMDATA", "COMSPEC", "NUMBER_OF_PROCESSORS",
    }}
    base.update(PYTHONUTF8="1", HF_HUB_OFFLINE="1", LITELLM_TELEMETRY="False", DO_NOT_TRACK="1",
                LITELLM_LOCAL_MODEL_COST_MAP="True", NO_PROXY="127.0.0.1,localhost")
    env = dict(os.environ, AI_LOCAL_GATEWAY_KEY=master, AGENT_INFERENCE_BACKEND="llama_cpp",
               AGENT_HYBRID_POLICY="local_only", AI_ENABLE_VISION_LLM="1", AI_LLM_GPU_LAYERS="0",
               PYTHONUTF8="1", PYTHONPATH=str(ROOT / "src"), HF_HUB_OFFLINE="1",
               AGENT_HOST="127.0.0.1", AI_ASSISTANT_PROFILE="desktop", AI_TRUSTED_LOCAL_PEER_CIDRS="",
               AI_TELEGRAM_ENABLED="0", AI_SLACK_ENABLED="0", AGENT_CLOUD_TRACE_CONTENT="0",
               AI_MCP_TOKEN=os.environ.get("AI_MCP_TOKEN") or secrets.token_urlsafe(32),
               AI_A2A_TOKEN=os.environ.get("AI_A2A_TOKEN") or secrets.token_urlsafe(32))
    app_python = RUNTIME / "app/Scripts/python.exe"
    if not app_python.is_file():
        msg = "Missing managed application environment. Run Install-LocalAI.ps1"
        raise SystemExit(msg)
    env["PATH"] = str(app_python.parent) + os.pathsep + env.get("PATH", "")
    env["HF_HOME"] = str(RUNTIME / "hf")
    env["HF_HUB_CACHE"] = str(RUNTIME / "hf/hub")
    env.pop("AI_VERIFY_ROUTES", None)
    env.pop("AI_LOCAL_SESSION_LEASE", None)
    if not args.qt:
        env["CUDA_VISIBLE_DEVICES"] = ""
    if args.qt:
        # The desktop launcher reuses the active model index. Never attach this
        # session to an unrelated embedded server with the same index.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", int(env.get("AGENT_PORT", "8080"))))
        target = [str(args.qt.resolve(strict=True))]
    elif args.benchmark:
        target = [str(app_python), str(ROOT / "deploy/benchmark_cpu.py"), "--managed"]
    elif args.probe or args.qualify_gpu or args.check_recovery or args.check_routing or args.check_load:
        target = [str(app_python), str(ROOT / "deploy/probe_stack.py")]
    else:
        if not env.get("AI_AGENT_TOKEN"):
            msg = "Set AI_AGENT_TOKEN in this process or use --qt or --probe"
            raise SystemExit(msg)
        target = [str(app_python), str(ROOT / "src/ai_assistant/bootstrap/server.py")]
    return base, env, target


def probe_app(gpu, work: Path, env: dict[str, str], send_request) -> int:
    hot = dict(env, AI_PROBE_ROOT=str(work / "auto"), AI_VERIFY_ROUTES=json.dumps(gpu.profile["thresholds"]))
    app = spawn([str(RUNTIME / "app/Scripts/python.exe"), str(ROOT / "deploy/probe_protocols.py")], hot)
    try:
        deadline = time.monotonic() + 480
        next_request = time.monotonic() + 25
        while app.poll() is None:
            if time.monotonic() > deadline:
                return 1
            gpu.tick()
            # A cold E5 index can take longer than the normal GPU idle window.
            # Maintain real inference traffic instead of modifying the policy.
            if time.monotonic() >= next_request and gpu.active and gpu.idle():
                send_request()
                next_request = time.monotonic() + 25
            time.sleep(1)
        return app.returncode
    finally:
        stop(app)


def supervise(args: argparse.Namespace, text: Path) -> int:
    engine, master, gpu_key = (f"sk-{secrets.token_hex(32)}" for _ in range(3))
    base, env, target = child_environment(args, master)
    with contextlib.ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="qt-ai-")))
        if args.probe:
            env["AI_PROBE_ROOT"] = str(work / "probe")
        env["AI_GPU_STATE"] = str(work / "gpu.json")
        children = {}
        specs = commands(text)
        attempts = dict.fromkeys(specs, 0)

        def start(port: int) -> None:
            gpu_or_cpu = dict(base, LLAMA_API_KEY=engine)
            proxy = dict(base, LITELLM_MASTER_KEY=master, LOCAL_ENGINE_KEY=engine, LOCAL_GPU_KEY=gpu_key)
            proc = spawn(specs[port], proxy if port == 4400 else gpu_or_cpu)
            stack.callback(stop, proc)
            wait_ready(proc, port, master if port == 4400 else engine)
            children[port] = proc
            print(f"Ready on loopback port {port}", flush=True)

        for port in (4400, 4401, 4402):
            start(port)
        if args.check_load:
            sys.path.insert(0, str(ROOT / "src"))
            from load_cpu import exercise
            return exercise(master, children, args.check_load, text.name, RUNTIME)
        if args.check_recovery:
            durations = []
            for port in (4401, 4402, 4400):
                before = time.monotonic()
                stop(children[port])
                start(port)
                durations.append(time.monotonic() - before)
                print(f"Restart to readiness {port}: {durations[-1]:.2f}s", flush=True)
            return int(max(durations) > 60)
        from gpu_runtime import GPU
        gpu = GPU(ROOT, work, gpu_key)
        stack.callback(gpu.close)
        if args.qualify_gpu:
            from qualify_gpu import qualify
            qualify(gpu, ROOT, master)
            return 0
        if args.check_routing:
            sys.path.insert(0, str(ROOT / "src"))
            from probe_routing import run

            run(gpu, master, lambda send_request: probe_app(gpu, work, env, send_request))
            gpu.close()
            gpu.state.unlink(missing_ok=True)
            env["AI_PROBE_ROOT"] = str(work / "recovery")
            print("Verifying the complete CPU profile after GPU loss", flush=True)
        if args.qt:
            # The Qt manager starts a detached Python server. Windows removes
            # this file on handle close, including an unexpected launcher exit.
            lease = stack.enter_context(tempfile.NamedTemporaryFile(dir=work))
            env["AI_LOCAL_SESSION_LEASE"] = lease.name
            app = spawn(target, env)
        else:
            app = spawn(target, env)
            stack.callback(stop, app)  # Never force-close an interactive Viewer with unsaved work.
        while app.poll() is None:
            for port, proc in children.items():
                if proc.poll() is not None:
                    attempts[port] += 1
                    if attempts[port] > 2:
                        msg = f"Restart budget exhausted on port {port}"
                        raise SystemExit(msg)
                    start(port)
            if not args.probe and not args.benchmark and not args.check_routing:
                gpu.tick()
            time.sleep(1)
        return app.returncode


if __name__ == "__main__":
    raise SystemExit(main())
