"""The header can switch among DeepSeek, Qwen, and live Gemini."""

import json
import os
import unittest
from unittest.mock import patch

from ai_client import AIConfig, model_choices, select_model


ENV = {
    "MODEL_PROVIDER": "local",
    "MODEL_API_KEY": "local",
    "MODEL_BASE_URL": "http://127.0.0.1:8081/v1",
    "MODEL_NAME": "Qwen2.5-Coder-14B",
    "GEMINI_API_KEY": "test-gemini-key",
    "GEMINI_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai",
    "GEMINI_MODEL": "gemini-3.8-flash",
    "AI_ENABLED": "true",
}


class ModelSwitchTests(unittest.TestCase):
    def test_switch_among_deepseek_qwen_and_gemini(self):
        with patch.dict(os.environ, ENV, clear=False):
            local = AIConfig.from_env()
            self.assertEqual(local.model, "Qwen2.5-Coder-14B")
            self.assertTrue(local.no_thinking)
            names = [item["label"] for item in model_choices()["models"]]
            self.assertEqual(names, ["DeepSeek-Coder-V2-Lite", "Qwen2.5-Coder-14B", "Gemini"])
            deepseek = select_model("deepseek", persist=False)
            self.assertEqual(deepseek["active"], "deepseek")
            self.assertEqual(AIConfig.from_env().model, "DeepSeek-Coder-V2-Lite")
            self.assertEqual(AIConfig.from_env().base_url, "http://127.0.0.1:8081/v1")
            selected = select_model("gemini", persist=False)
            live = AIConfig.from_env()
            self.assertEqual(live.model, "gemini-3.8-flash")
            self.assertFalse(live.no_thinking)
            self.assertEqual(selected["active"], "gemini")
            self.assertNotIn("test-gemini-key", json.dumps(model_choices()))
            restored = select_model("qwen", persist=False)
            self.assertEqual(restored["active"], "qwen")
            self.assertEqual(AIConfig.from_env().model, "Qwen2.5-Coder-14B")
            self.assertEqual(AIConfig.from_env().base_url, "http://127.0.0.1:8081/v1")

    def test_both_local_models_are_named_in_the_env(self):
        custom = {
            **ENV,
            "MODEL_PROVIDER": "deepseek",
            "DEEPSEEK_MODEL": "DeepSeek-Coder-V2-Lite",
            "QWEN_MODEL": "Qwen2.5-Coder-14B",
        }
        with patch.dict(os.environ, custom, clear=False):
            self.assertEqual(AIConfig.from_env().model, "DeepSeek-Coder-V2-Lite")
            select_model("qwen", persist=False)
            self.assertEqual(AIConfig.from_env().model, "Qwen2.5-Coder-14B")
            self.assertEqual(os.environ["DEEPSEEK_MODEL"], "DeepSeek-Coder-V2-Lite")
            self.assertEqual(os.environ["QWEN_MODEL"], "Qwen2.5-Coder-14B")


if __name__ == "__main__":
    unittest.main()
