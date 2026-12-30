"""GPU state machine checks without a device, external peers or Docker."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from deploy import gpu_runtime, local_stack


class GpuRuntimeTests(unittest.TestCase):
    def test_load_duration_is_bounded_before_any_process_starts(self):
        memory = Mock()
        memory.virtual_memory.return_value.available = 12000 * 2**20
        with patch("sys.stderr"), patch("builtins.print"), patch.object(local_stack, "verify") as verify, \
                patch.object(local_stack, "supervise", return_value=0) as supervise, \
                patch.dict("sys.modules", {"psutil": memory}):
            for seconds in ("0", "29", "86401"):
                with patch("sys.argv", ["launcher", "--check-load", seconds]), self.assertRaises(SystemExit) as error:
                    local_stack.main()
                self.assertEqual(error.exception.code, 2)
            verify.assert_not_called()
            supervise.assert_not_called()
            for seconds in ("30", "86400"):
                with patch("sys.argv", ["launcher", "--check-load", seconds]):
                    self.assertEqual(local_stack.main(), 0)
                    self.assertEqual(supervise.call_args.args[0].check_load, int(seconds))

    def test_cpu_selection_preserves_room_for_vision_and_the_viewer(self):
        self.assertEqual(local_stack.select_text(10000), local_stack.TEXT)
        self.assertEqual(local_stack.select_text(7000), local_stack.SMALL)
        with self.assertRaisesRegex(SystemExit, "RAM"):
            local_stack.select_text(2000)
        with patch("deploy.local_stack.socket.socket") as sock, patch.object(local_stack, "PINS", {}):
            # No model files need to be opened to check the preflight binds.
            with self.assertRaises(KeyError):
                local_stack.verify(local_stack.TEXT)
            ports = [call.args[0][1] for call in sock.return_value.__enter__.return_value.bind.call_args_list]
            self.assertEqual(ports, [4400, 4401, 4402])
        with patch("deploy.gpu_runtime.shutil.which", return_value="docker"), \
                patch("deploy.gpu_runtime.socket.socket") as sock, patch("deploy.gpu_runtime.subprocess.run") as run:
            sock.return_value.__enter__.return_value.bind.side_effect = OSError("port occupied")
            self.assertFalse(self.make_gpu().compose("up", "-d"))
            run.assert_not_called()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.proof = self.root / "Models/gpu/small/qualification.json"
        self.proof.parent.mkdir(parents=True)
        self.config = self.root / "deploy/vllm.compose.yaml"
        self.config.parent.mkdir()
        self.config.write_bytes(b"composition")
        self.model = self.proof.parent / "model"
        self.model.mkdir()
        (self.model / "config.json").write_bytes(b"{}")
        (self.model / "model.safetensors").write_bytes(b"weights")

    def make_gpu(self):
        return gpu_runtime.GPU(self.root, self.root, "private")

    def test_bad_proof_never_blocks_cpu_startup(self):
        (self.root / "Models/gpu/qualification.json").write_text("{", encoding="utf-8")
        self.proof.write_text("{", encoding="utf-8")
        gpu = self.make_gpu()
        with patch.object(gpu, "compose") as docker:
            gpu.tick()
            docker.assert_not_called()
        self.assertFalse(gpu.state.exists())

    def test_fresh_ntfs_demand_survives_clock_rounding(self):
        gpu = self.qualified()
        gpu.sample = Mock(return_value=(2560, 10))
        gpu.healthy = Mock(return_value=False)
        gpu.compose = Mock(return_value=True)
        gpu.request.write_text("vision 512", encoding="ascii")
        with patch("deploy.gpu_runtime.time.time", return_value=gpu.request.stat().st_mtime - 0.0001):
            gpu.tick()
        self.assertTrue(gpu.active)
        self.assertTrue(gpu.state.exists())
        gpu.started -= 65
        gpu.tick()
        self.assertTrue(gpu.active)
        self.assertEqual(gpu.compose.call_count, 1)
        gpu.close()

    def test_minimum_vram_and_gpu_load(self):
        gpu = self.qualified()
        gpu.sample = Mock(return_value=(2559, 10))
        gpu.compose = Mock(return_value=True)
        gpu.request.write_text("vision 512", encoding="ascii")
        gpu.tick()
        self.assertFalse(gpu.active)
        gpu.sample.return_value = (2600, 90)
        gpu.tick()
        self.assertFalse(gpu.active)
        gpu.sample.return_value = (2600, 10)
        with patch.object(gpu, "healthy", return_value=True), patch.object(gpu, "idle", return_value=False):
            gpu.tick()
            self.assertTrue(gpu.active)
            self.assertTrue(json.loads(gpu.state.read_text())["ready"])
            gpu.sample.return_value = (510, 20)
            gpu.tick()
            self.assertFalse(gpu.state.exists())
            self.assertTrue(gpu.active)
        with patch.object(gpu, "healthy", return_value=True), patch.object(gpu, "idle", return_value=True):
            gpu.tick()
        self.assertFalse(gpu.active)
        self.assertEqual(gpu.compose.call_count, 2)
        self.assertGreater(gpu.next_start, time.monotonic())

    def qualified(self):
        (self.root / "deploy/vllm-linux.lock").write_bytes(b"pinned")
        lock = hashlib.sha256(b"pinned").hexdigest()
        marker = self.root / "Models/.local-runtime/vllm-0.36.0/installed.sha256"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(lock, encoding="ascii")
        self.proof.write_text(json.dumps({
            "passed": True, "peak_mib": 2048, "qt_reserve_mib": 512, "fraction": 0.3,
            "digest": gpu_runtime.bundle_digest(self.model, self.config),
            "thresholds": {"vision": 512}, "gpu_uuid": "desktop",
            "runtime_lock": lock,
            "results": {"vision": {"gpu-auto": {"samples_ms": [80] * 20, "p95_ms": 80},
                                   "cpu-vision": {"samples_ms": [120] * 20, "p95_ms": 120}}},
        }), encoding="utf-8")
        device = patch.object(gpu_runtime, "device_id", return_value="desktop")
        device.start()
        self.addCleanup(device.stop)
        return self.make_gpu()

    def test_model_change_disables_gpu(self):
        self.qualified()
        (self.model / "config.json").write_bytes(b"changed")
        self.assertFalse(self.make_gpu().profiles)

    def test_ready_after_slow_boot_gets_a_full_dispatch_window(self):
        gpu = self.qualified()
        gpu.sample = Mock(return_value=(3000, 0))
        gpu.compose = Mock(return_value=True)
        gpu.idle = Mock(return_value=True)
        gpu.request.write_text("vision 512", encoding="ascii")
        with patch.object(gpu, "healthy", side_effect=[False, True]):
            gpu.tick()
            stale = time.time() - 80
            os.utime(gpu.request, (stale, stale))
            gpu.started -= 80
            gpu.tick()
            self.assertTrue(gpu.active)
            self.assertTrue(json.loads(gpu.state.read_text())["ready"])

    def test_unqualified_or_foreign_profiles_are_skipped(self):
        self.qualified()
        valid = json.loads(self.proof.read_text())
        for field, bad in [("passed", False), ("gpu_uuid", "other"), ("fraction", 1.0), ("thresholds", {}),
                           ("runtime_lock", "another build"), ("results", {}), ("thresholds", {"text": 512}),
                           ("qt_reserve_mib", 0), ("peak_mib", -3), ("thresholds", {"vision": 0})]:
            self.proof.write_text(json.dumps({**valid, field: bad}))
            self.assertFalse(self.make_gpu().profiles, field)
        for latency, count, claimed in [(120, 20, 120), (80, 19, 80), (80, 20, 70), (0, 20, 0), (80, 21, 80)]:
            valid["results"]["vision"]["gpu-auto"] = {"samples_ms": [latency] * count, "p95_ms": claimed}
            self.proof.write_text(json.dumps(valid))
            self.assertFalse(self.make_gpu().profiles)
        self.qualified()
        brief = json.loads(self.proof.read_text())
        for measure in brief["results"]["vision"].values():
            measure["samples_ms"].pop()
        self.proof.write_text(json.dumps(brief))
        self.assertFalse(self.make_gpu().profiles)
        self.qualified()
        (self.root / "Models/.local-runtime/vllm-0.36.0/installed.sha256").write_text("obsolete")
        self.assertFalse(self.make_gpu().profiles)

    def test_slow_boot_is_bounded_and_no_blind_retry(self):
        gpu = self.qualified()
        gpu.sample = Mock(return_value=(3000, 0))
        gpu.compose = Mock(return_value=True)
        gpu.request.write_text("text 1024", encoding="ascii")
        gpu.tick()
        self.assertFalse(gpu.active)
        gpu.request.write_text("vision 512", encoding="ascii")
        with patch.object(gpu, "healthy", return_value=False):
            gpu.tick()
            stale = time.time() - 65
            os.utime(gpu.request, (stale, stale))
            gpu.started -= 65
            gpu.tick()
            self.assertTrue(gpu.active)
            gpu.started -= 120
            gpu.tick()
            self.assertTrue(gpu.active)
            gpu.started -= 200
            gpu.tick()
            self.assertFalse(gpu.active)
        self.assertEqual(gpu.compose.call_count, 2)

    def test_active_and_waiting_must_both_be_idle(self):
        gpu = self.make_gpu()
        with patch("deploy.gpu_runtime.httpx.Client") as client:
            response = client.return_value.__enter__.return_value.get.return_value
            response.is_success = True
            running = 'vllm:num_requests_running{model_name="qt-gpu"} 0\n'
            response.text = running * 2
            self.assertFalse(gpu.idle())
            response.text = running + 'vllm:num_requests_waiting{model_name="qt-gpu"} 1\n'
            self.assertFalse(gpu.idle())
            response.text = running + 'vllm:num_requests_waiting{model_name="qt-gpu"} 0\n'
            self.assertTrue(gpu.idle())
