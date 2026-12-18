"""Unit tests for Local AI Control core logic (safe to run without a GPU or live services)."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import ai_control  # noqa: E402


class TestHelpers(unittest.TestCase):
    def test_fmt(self):
        self.assertEqual(ai_control.fmt(0), "0")
        self.assertEqual(ai_control.fmt(512 * 2**20), "512 MB")
        self.assertEqual(ai_control.fmt(2 * 2**30), "2.0 GB")
        self.assertEqual(ai_control.fmt(int(1.5 * 2**30)), "1.5 GB")

    def test_is_ai_process(self):
        self.assertTrue(ai_control.is_ai_process("llama-server", ["/usr/local/bin/llama-server", "--port", "8080"]))
        self.assertTrue(ai_control.is_ai_process("python3", ["/opt/bin/vllm", "serve"]))
        self.assertTrue(ai_control.is_ai_process("ollama", []))
        self.assertFalse(ai_control.is_ai_process("firefox", ["/usr/bin/firefox"]))
        self.assertFalse(ai_control.is_ai_process("plasmashell", ["/usr/bin/plasmashell"]))

    def test_serving_model(self):
        self.assertEqual(ai_control.serving_model(["llama-server", "--alias", "qwen-2.5"]), "qwen-2.5")
        self.assertEqual(ai_control.serving_model(["llama-server", "--models-preset", "/etc/models.ini"]), "(router)")
        self.assertEqual(ai_control.serving_model(["ollama", "runner", "--model", "foo"]), "(ollama runner)")
        self.assertEqual(ai_control.serving_model(["llama-server"]), "")

    def test_pretty_unit(self):
        self.assertEqual(ai_control.pretty_unit(None), "—")
        self.assertEqual(ai_control.pretty_unit(""), "—")
        self.assertEqual(ai_control.pretty_unit("app-firefox@1234.service"), "firefox")
        self.assertEqual(ai_control.pretty_unit("plasma-kwin\\x2dwayland.service"), "kwin-wayland")

    def test_parse_systemctl_show_blocks(self):
        sample = (
            "Id=llama-server.service\n"
            "LoadState=loaded\n"
            "ActiveState=active\n"
            "\n"
            "Id=ollama.service\n"
            "LoadState=not-found\n"
            "ActiveState=inactive\n"
        )
        parsed = ai_control._parse_systemctl_show_blocks(sample, ["llama-server.service", "ollama.service"])
        self.assertEqual(parsed["llama-server.service"]["ActiveState"], "active")
        self.assertEqual(parsed["ollama.service"]["LoadState"], "not-found")

    def test_cleanup_plan_only_targets_leftovers_looping_and_models(self):
        snap = {
            "procs": [
                {"pid": 100, "name": "llama-server", "ai": True, "leftover": True,
                 "rss": 2 * 2**30, "vram": 4 * 2**30, "create_time": 1000.0},
                {"pid": 101, "name": "llama-server", "ai": True, "leftover": False,
                 "rss": 1 * 2**30, "vram": 2 * 2**30, "create_time": 1001.0},
                {"pid": 200, "name": "firefox", "ai": False, "leftover": False,
                 "rss": 512 * 2**20, "vram": 256 * 2**20, "create_time": 1002.0},
            ],
            "services": [
                {"unit": "openclaw-gateway.service", "name": "OpenClaw gateway", "looping": True, "restarts": 5},
                {"unit": "llama-server.service", "name": "llama.cpp server", "looping": False, "restarts": 0},
            ],
            "models": [
                {"id": "model-a", "status": "loaded"},
                {"id": "model-b", "status": "unloaded"},
            ],
        }
        plan_all = ai_control.cleanup_plan(snap, include_models=True)
        self.assertEqual([k for k, _t, _d in plan_all], ["kill", "stop", "unload"])
        self.assertEqual(plan_all[0][1]["pid"], 100)
        self.assertEqual(plan_all[1][1], "openclaw-gateway.service")
        self.assertEqual(plan_all[2][1], "model-a")

        plan_no_models = ai_control.cleanup_plan(snap, include_models=False)
        self.assertEqual([k for k, _t, _d in plan_no_models], ["kill", "stop"])

    def test_parse_args(self):
        args, extra = ai_control._parse_args(["--check", "--llama-url", "http://127.0.0.1:9000", "-style", "Fusion"])
        self.assertTrue(args.check)
        self.assertEqual(args.llama_url, "http://127.0.0.1:9000")
        self.assertEqual(extra, ["-style", "Fusion"])


if __name__ == "__main__":
    unittest.main()
