"""Admission for one measured, pinned vLLM deployment. Default is CPU until calibrated."""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import shutil
import socket
import subprocess
import time
from pathlib import Path

import httpx

STARTUP_LIMIT = 360


def bundle_digest(model: Path, config: Path) -> str:
    """Bind a measurement to all weights, processor, tokenizer and serving flags."""
    digest = hashlib.sha256(config.read_bytes())
    files = sorted(model.rglob("*"))
    if not (model / "config.json").is_file() or not any(p.suffix == ".safetensors" for p in files):
        msg = "Incomplete local GPU model"
        raise ValueError(msg)
    for path in files:
        if path.is_symlink() or not path.resolve().is_relative_to(model.resolve()):
            msg = "Model links are not permitted"
            raise ValueError(msg)
        if path.is_file():
            digest.update(path.relative_to(model).as_posix().encode() + b"\0")
            with path.open("rb") as f:
                digest.update(hashlib.file_digest(f, "sha256").digest())
    return digest.hexdigest()


def device_id() -> str:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return ""
    return subprocess.run(  # noqa: S603 -- static read-only inventory
        [exe, "-i", "0", "--query-gpu=uuid", "--format=csv,noheader"],
        text=True, check=True, capture_output=True, timeout=3,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def measured_faster(root: Path, proof: dict) -> bool:
    """Recompute p95 from the recorded samples and reject stale runtime installs."""
    lock = hashlib.sha256((root / "deploy/vllm-linux.lock").read_bytes()).hexdigest()
    installed = root / "Models/.local-runtime/vllm-0.36.0/installed.sha256"
    if proof["runtime_lock"] != lock or installed.read_text(encoding="ascii").strip() != lock:
        return False
    for kind in proof["thresholds"]:
        pair = proof["results"][kind]
        cpu = "cpu-vision" if kind == "vision" else "cpu-text"
        timings = []
        for route in ("gpu-auto", cpu):
            samples = pair[route]["samples_ms"]
            if not isinstance(samples, list) or len(samples) < 20 or any(type(x) is not int or x <= 0 for x in samples):
                return False
            p95 = sorted(samples)[math.ceil(len(samples) * 0.95) - 1]
            if p95 != pair[route]["p95_ms"]:
                return False
            timings.append(p95)
        if len(pair["gpu-auto"]["samples_ms"]) != len(pair[cpu]["samples_ms"]) or timings[0] >= timings[1]:
            return False
    return True


def qualified_profiles(root: Path, config: Path) -> list[dict]:
    profiles = []
    for proof in sorted((root / "Models/gpu").glob("*/qualification.json")):
        try:
            p = json.loads(proof.read_text(encoding="utf-8"))
            if not isinstance(p, dict) or p.get("passed") is not True:
                continue
            thresholds = p["thresholds"]
            if not isinstance(thresholds, dict) or not thresholds or not all(
                k in {"text", "vision", "planner"} and type(n) is int and 1 <= n <= 8192
                for k, n in thresholds.items()
            ):
                continue
            if not all(type(p[k]) is int and p[k] > 0 for k in ("peak_mib", "qt_reserve_mib")):
                continue
            if not 0 < p["fraction"] < 1 or not p["gpu_uuid"] or p["gpu_uuid"] != device_id():
                continue
            if not measured_faster(root, p):
                continue
            model = proof.parent / "model"
            if not model.resolve().is_relative_to((root / "Models/gpu").resolve()):
                continue
            if p["digest"] == bundle_digest(model, config):
                profiles.append({**p, "model": model.resolve().as_posix()})
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            continue  # GPU qualification cannot prevent the CPU profile from starting.
    return sorted(profiles, key=lambda p: p["peak_mib"], reverse=True)


class GPU:
    def __init__(self, root: Path, work: Path, key: str):
        self.state = work / "gpu.json"
        self.request = self.state.with_suffix(".demand")
        self.config = root / "deploy/vllm.compose.yaml"
        self.key = key
        self.active = False
        self.started = 0.0
        self.first_ready: float | None = None
        self.profile = {}
        self.profiles = qualified_profiles(root, self.config)
        self.project = "qt-local-" + secrets.token_hex(6)
        self.next_start = 0.0

    def compose(self, *args: str) -> bool:
        docker = shutil.which("docker")
        if not docker:
            return False
        if args[0] == "up":
            # An unrelated listener on this optional port must not block CPU service.
            try:
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 4403))
            except OSError:
                return False
        env = dict(os.environ, LOCAL_ENGINE_KEY=self.key, GPU_FRACTION=str(self.profile["fraction"]),
                   GPU_MODEL=self.profile["model"])
        return subprocess.run(  # noqa: S603 -- fixed compose file and subcommands
            [docker, "compose", "-p", self.project, "-f", str(self.config), *args], env=env,
            timeout=45, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).returncode == 0

    def close(self) -> None:
        if self.active and self.compose("down", "--timeout", "30"):
            self.active = False
            self.next_start = time.monotonic() + 60

    def running(self) -> bool:
        docker = shutil.which("docker")
        if not docker:
            return False
        result = subprocess.run(  # noqa: S603 -- opaque, locally generated compose project id
            [docker, "ps", "-q", "--filter", f"label=com.docker.compose.project={self.project}"],
            capture_output=True, check=True, timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return bool(result.stdout.strip())

    @staticmethod
    def total_memory() -> int:
        exe = shutil.which("nvidia-smi")
        if not exe:
            return 0
        result = subprocess.run(  # noqa: S603 -- read-only GPU query
            [exe, "-i", "0", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, check=True, timeout=3, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return int(result.stdout)

    @staticmethod
    def sample() -> tuple[int, int]:
        exe = shutil.which("nvidia-smi")
        if not exe:
            return 0, 100
        result = subprocess.run(  # noqa: S603 -- static read-only GPU query
            [exe, "-i", "0", "--query-gpu=memory.free,utilization.gpu", "--format=csv,noheader,nounits"],
            capture_output=True, check=True, text=True, timeout=2,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        free, load = result.stdout.strip().split(",")
        return int(free), int(load)

    def tick(self) -> None:
        if not self.profiles:
            return
        try:
            self._update()
        except (OSError, subprocess.SubprocessError, httpx.TransportError, ValueError, KeyError, TypeError, IndexError):
            self.state.unlink(missing_ok=True)
            self.next_start = time.monotonic() + 60

    def healthy(self) -> bool:
        try:
            with httpx.Client(trust_env=False, timeout=1) as client:
                r = client.get("http://127.0.0.1:4403/v1/models", headers={"Authorization": "Bearer " + self.key})
                return r.is_success and any(m["id"] == "qt-gpu" for m in r.json()["data"])
        except httpx.TransportError:
            return False

    def _update(self) -> None:
        free, load = self.sample()
        now = time.monotonic()
        # On NTFS a just-closed file can lead Python's wall clock by a fraction of a millisecond.
        recent = self.request.exists() and -0.001 <= time.time() - self.request.stat().st_mtime < 60
        thresholds: dict[str, int] = {}
        for candidate in self.profiles:
            for kind, threshold in candidate["thresholds"].items():
                thresholds[kind] = min(threshold, thresholds.get(kind, threshold))
        if not self.active and recent and now >= self.next_start and load < 70:
            kind, count = self.request.read_text(encoding="ascii").split()
            for candidate in self.profiles:
                if (kind in candidate["thresholds"] and int(count) >= candidate["thresholds"][kind]
                        and free >= candidate["peak_mib"] + candidate["qt_reserve_mib"]):
                    self.profile = candidate
                    self.next_start = now + 60
                    self.active = self.compose("up", "-d", "--no-build")
                    self.started = now
                    self.first_ready = None
                    break
        ready = False
        if self.active:
            ready = self.healthy()
            thresholds = self.profile["thresholds"]
            pressure = free < self.profile["qt_reserve_mib"]
            if ready and self.first_ready is None:
                self.first_ready = now
            boot_timeout = not ready and now - self.started > STARTUP_LIMIT
            expired = (self.first_ready is not None and not recent and now - self.first_ready >= 60) or boot_timeout
            if pressure or expired:
                self.state.unlink(missing_ok=True)
                if boot_timeout or self.first_ready is None or self.idle():
                    self.close()
                return
            ready = ready and load < 85
        tmp = self.state.with_suffix(".tmp")
        tmp.write_text(json.dumps({"sampled": time.time(), "ready": ready,
                                   "thresholds": thresholds}), encoding="utf-8")
        tmp.replace(self.state)

    def idle(self) -> bool:
        """Drain real streams before stopping the GPU under memory pressure."""
        with httpx.Client(trust_env=False, timeout=2) as client:
            response = client.get("http://127.0.0.1:4403/metrics", headers={"Authorization": "Bearer " + self.key})
            if not response.is_success:
                return False
            for prefix in ("vllm:num_requests_running{", "vllm:num_requests_waiting{"):
                values = [float(line.split()[1]) for line in response.text.splitlines() if line.startswith(prefix)]
                if not values or any(values):
                    return False
            return True
