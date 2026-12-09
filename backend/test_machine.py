"""Tests for reading this computer's model and operating system, and for searching with them."""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import agent1
import agent2
import tools
from tools import machine_identity, machine_label, search_query, web_search

DELL = {"model": "Dell Inc. Latitude 5420", "os": "Windows 11 23H2", "detail": "build 22631"}


class FakeRegistry:
    """Stands in for the Windows registry module."""

    HKEY_LOCAL_MACHINE = "HKLM"

    def __init__(self, values):
        self.values = values

    def OpenKey(self, root, path):
        registry = self

        class Key:
            def __enter__(self):
                return path

            def __exit__(self, *details):
                return False

        if not any(key[0] == path for key in registry.values):
            raise OSError(path)
        return Key()

    def QueryValueEx(self, key, name):
        if (key, name) not in self.values:
            raise OSError(name)
        return self.values[(key, name)], 1


BIOS = r"HARDWARE\DESCRIPTION\System\BIOS"
CURRENT = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"


class IdentityTests(unittest.TestCase):
    def setUp(self):
        machine_identity.cache_clear()
        self.addCleanup(machine_identity.cache_clear)

    def windows(self, values):
        with patch("tools.platform.system", return_value="Windows"), patch("tools.platform.release", return_value="10"), patch.dict(sys.modules, {"winreg": FakeRegistry(values)}):
            return machine_identity()

    def test_windows_reads_the_model_and_tells_windows_11_from_10(self):
        identity = self.windows({
            (BIOS, "SystemManufacturer"): "Dell Inc.",
            (BIOS, "SystemProductName"): "Latitude 5420",
            (BIOS, "SystemVersion"): "Not Specified",
            (CURRENT, "CurrentBuild"): "22631",
            (CURRENT, "DisplayVersion"): "23H2",
        })
        self.assertEqual(identity, DELL)

    def test_windows_10_keeps_its_own_name(self):
        identity = self.windows({
            (BIOS, "SystemManufacturer"): "HP",
            (BIOS, "SystemProductName"): "HP Pavilion Laptop 15-eg0xxx",
            (BIOS, "SystemVersion"): "Type1ProductConfigId",
            (CURRENT, "CurrentBuild"): "19045",
            (CURRENT, "DisplayVersion"): "22H2",
        })
        # The maker is not repeated when the model already starts with it.
        self.assertEqual(identity["model"], "HP Pavilion Laptop 15-eg0xxx")
        self.assertEqual(identity["os"], "Windows 10 22H2")

    def test_a_self_built_computer_is_named_by_its_mainboard(self):
        identity = self.windows({
            (BIOS, "SystemManufacturer"): "System manufacturer",
            (BIOS, "SystemProductName"): "System Product Name",
            (BIOS, "BaseBoardManufacturer"): "ASUSTeK COMPUTER INC.",
            (BIOS, "BaseBoardProduct"): "PRIME B450M-A",
            (CURRENT, "CurrentBuild"): "19045",
        })
        self.assertEqual(identity["model"], "ASUSTeK COMPUTER INC. PRIME B450M-A")

    def test_linux_reads_the_model_number_and_the_distribution(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "sys_vendor").write_text("LENOVO\n", encoding="utf-8")
            (root / "product_name").write_text("20XW004DUS\n", encoding="utf-8")
            (root / "product_version").write_text("ThinkPad X1 Carbon Gen 9\n", encoding="utf-8")
            with patch("tools.platform.system", return_value="Linux"), patch("tools.platform.release", return_value="6.8.0-45-generic"), patch("tools.DMI_DIR", root), patch("tools.platform.freedesktop_os_release", return_value={"PRETTY_NAME": "Ubuntu 24.04.1 LTS"}, create=True):
                identity = machine_identity()
        self.assertEqual(identity["model"], "LENOVO 20XW004DUS ThinkPad X1 Carbon Gen 9")
        self.assertEqual(identity["os"], "Ubuntu 24.04.1 LTS")
        self.assertEqual(identity["detail"], "kernel 6.8.0-45-generic")

    def test_linux_without_firmware_details_still_names_the_system(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = Path(folder) / "none"
            with patch("tools.platform.system", return_value="Linux"), patch("tools.DMI_DIR", missing), patch("tools.DEVICE_TREE_MODEL", missing / "model"), patch("tools.platform.freedesktop_os_release", side_effect=OSError, create=True):
                identity = machine_identity()
        self.assertEqual(identity["model"], "")
        self.assertEqual(identity["os"], "Linux")

    def test_a_failed_reading_leaves_the_system_name_only(self):
        with patch("tools.platform.system", return_value="Windows"), patch("tools._windows_identity", side_effect=RuntimeError("no registry")):
            self.assertEqual(machine_identity(), {"model": "", "os": "Windows", "detail": ""})


class SearchTests(unittest.TestCase):
    def test_the_model_and_version_are_added_to_a_search(self):
        with patch("tools.machine_identity", return_value=DELL):
            self.assertEqual(search_query("Wifi driver   not supported"), "Wifi driver not supported Dell Inc. Latitude 5420 Windows 11 23H2")
            self.assertEqual(machine_label(), "Dell Inc. Latitude 5420, Windows 11 23H2")
            self.assertEqual(machine_label(detail=True), "Dell Inc. Latitude 5420, Windows 11 23H2 (build 22631)")

    def test_a_search_that_already_names_them_is_left_alone(self):
        with patch("tools.machine_identity", return_value=DELL):
            query = "wifi driver for dell inc. latitude 5420 on windows 11 23h2"
            self.assertEqual(search_query(query), query)
            self.assertEqual(search_query("wifi driver dell inc. latitude 5420"), "wifi driver dell inc. latitude 5420 Windows 11 23H2")

    def test_a_long_report_is_cut_but_the_model_and_version_stay(self):
        with patch("tools.machine_identity", return_value=DELL):
            query = search_query("problem " * 80)
        self.assertLessEqual(len(query), 300)
        self.assertTrue(query.endswith("Dell Inc. Latitude 5420 Windows 11 23H2"))

    def test_an_unknown_computer_searches_with_the_plain_words(self):
        with patch("tools.machine_identity", return_value={"model": "", "os": "", "detail": ""}):
            self.assertEqual(search_query("screen flickers"), "screen flickers")
            self.assertEqual(machine_label(detail=True), "")

    def test_web_search_sends_the_model_and_version(self):
        response = SimpleNamespace(text="", raise_for_status=lambda: None)
        with patch("tools.machine_identity", return_value=DELL), patch("requests.post", return_value=response) as post:
            result = web_search("Wifi driver not supported")
            empty = web_search("   ")
        self.assertTrue(result["ok"])
        self.assertEqual(result["query"], "Wifi driver not supported Dell Inc. Latitude 5420 Windows 11 23H2")
        self.assertEqual(post.call_args.kwargs["data"], {"q": result["query"]})
        self.assertFalse(empty["ok"])
        post.assert_called_once()

    def test_the_agents_are_told_which_computer_this_is(self):
        with patch("tools.machine_identity", return_value=DELL):
            first = agent1._user_prompt("Wifi driver not supported", "", {})
            second = agent2._user_prompt({"action": "Repair the Wi-Fi driver", "report": "Wifi"}, "resolve", False)
            findings = agent1._findings_from_model(agent1._parse_model_text("{}"), {}, searched=True)
        line = "This computer: Dell Inc. Latitude 5420, Windows 11 23H2 (build 22631)"
        self.assertIn(line, first)
        self.assertIn(line, second)
        self.assertIn("Public web search was used for Dell Inc. Latitude 5420, Windows 11 23H2 because", findings["evidence"][0])
        self.assertIn("supports them", agent1._agent_prompt())


if __name__ == "__main__":
    unittest.main()
