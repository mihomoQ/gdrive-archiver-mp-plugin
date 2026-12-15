"""MoviePilot V2/V3 settings are drafts for config.json, never a second source."""

import json
import unittest
from dataclasses import asdict
from unittest.mock import patch

from test_bridge import BridgeFixture
from test_dashboard import nodes


VALUES = {
    "prefer_ipv6": False, "skip_image_files": True, "reconcile_subtitles": False,
    "upload_workers": 6, "max_uploads_per_account": 2,
    "drive_chunk_size": "64M", "drive_upload_cutoff": "128M",
    "scan_interval_seconds": 25, "stable_seconds": 120, "retry_seconds": 450,
    "health_check_seconds": 600, "account_scan_seconds": 80, "history_days": 19,
    "capacity_floor_bytes": 750000000001, "daily_limit_bytes": 749999999999,
}
REVISION = "a" * 64
SNAPSHOT = {"values": VALUES, "revision": REVISION, "writable": True, "pending": False, "message": ""}


class SettingsContract(BridgeFixture):
    def setUp(self):
        super().setUp()
        self.status(settings=SNAPSHOT)

    def draft(self, **changes):
        _, defaults = self.plugin.get_form()
        return {**defaults, **self.config, "settings_apply": True, "settings_prefer_ipv6": True, **changes}

    def commands(self):
        return [json.loads(p.read_text(encoding="utf-8")) for p in (self.bridge / "commands").glob("*.json")]

    def assert_clean_config(self):
        self.assertTrue(self.plugin.configs)
        for saved in self.plugin.configs:
            self.assertFalse([k for k in saved if k.startswith("settings_")], saved)
            self.assertFalse(saved.get("onlyonce"))

    def test_form_uses_current_values_and_only_exposes_editable_fields(self):
        form, defaults = self.plugin.get_form()
        models = {n["props"]["model"] for n in nodes(form) if n.get("props", {}).get("model")}
        expected = {"settings_" + key for key in VALUES}
        self.assertTrue(expected | {"settings_apply"} <= models)
        self.assertEqual(expected | {"settings_apply", "settings_revision", "settings_scope"},
                         {key for key in defaults if key.startswith("settings_")})
        self.assertIs(defaults["settings_apply"], False)
        self.assertEqual(REVISION, defaults["settings_revision"])
        self.assertTrue(defaults["settings_scope"])
        for key, value in VALUES.items():
            self.assertEqual(str(value) if type(value) is int else value, defaults["settings_" + key], key)
        # A fresh heartbeat should update a newly opened form without reinitializing MP.
        self.status(settings={**SNAPSHOT, "revision": "b" * 64, "values": {**VALUES, "prefer_ipv6": True}})
        reopened = self.plugin.get_form()[1]
        self.assertIs(reopened["settings_prefer_ipv6"], True)
        self.assertEqual("b" * 64, reopened["settings_revision"])

    def test_apply_sends_typed_diff_only_and_waits_for_receipt(self):
        draft = self.draft(settings_skip_image_files=False, settings_upload_workers="4",
                           settings_daily_limit_bytes="750000000001", settings_drive_chunk_size="256M",
                           home_message="old feedback")
        self.plugin.init_plugin(draft)
        self.assert_clean_config()
        self.assertEqual(1, len(self.commands()))
        command = self.commands()[0]
        self.assertEqual({"version", "id", "action", "revision", "created_at", "settings"}, set(command))
        self.assertEqual(2, command["version"])
        self.assertEqual("update_settings", command["action"])
        self.assertEqual(REVISION, command["revision"])
        self.assertEqual({"prefer_ipv6": True, "skip_image_files": False, "upload_workers": 4,
                          "daily_limit_bytes": 750000000001, "drive_chunk_size": "256M"}, command["settings"])
        self.assertIs(command["settings"]["prefer_ipv6"], True)
        self.assertIs(command["settings"]["skip_image_files"], False)
        self.assertIs(type(command["settings"]["daily_limit_bytes"]), int)
        self.plugin.init_plugin(self.plugin.configs[-1])
        self.assertEqual(1, len(self.commands()))
        self.assertEqual("pending", self.plugin.get_result(command["id"]).status)
        receipt = {k: command[k] for k in ("version", "action", "id", "created_at")}
        self.write("results/" + command["id"] + ".json", {**receipt, "status": "done", "message": "已应用"})
        result = self.plugin.get_status().commands[0]
        self.assertEqual(("done", "update_settings"), (result.status, result.action))
        self.assertNotIn(REVISION, json.dumps(self.plugin.data))

    def test_saving_plugin_preferences_or_onlyonce_does_not_save_backend_values(self):
        self.plugin.init_plugin(self.draft(settings_apply=False, notify_results=False))
        self.assert_clean_config()
        self.assertFalse(self.plugin.configs[-1]["notify_results"])
        self.assertEqual([], self.commands())
        self.plugin.init_plugin(self.draft(settings_apply=False, onlyonce=True, control_action="pause"))
        self.assert_clean_config()
        self.assertEqual(["pause"], [item["action"] for item in self.commands()])
        self.assertNotIn("settings", self.commands()[0])

    def test_unchanged_legacy_sizes_are_not_normalized_or_rejected(self):
        values = {**VALUES, "drive_upload_cutoff": "0", "drive_chunk_size": "0.25Gi"}
        self.status(paused=True, settings={**SNAPSHOT, "values": values})
        self.plugin.init_plugin(self.draft())
        self.assertEqual([{"prefer_ipv6": True}], [item["settings"] for item in self.commands()])

    def test_edited_sizes_use_canonical_rclone_units_on_the_bridge(self):
        self.plugin.init_plugin(self.draft(settings_prefer_ipv6=False, settings_drive_chunk_size="256mb",
                                          settings_drive_upload_cutoff="512MIB"))
        self.assertEqual([{"drive_chunk_size": "256M", "drive_upload_cutoff": "512M"}],
                         [item["settings"] for item in self.commands()])

    def test_skip_empty_patch_and_refuse_unconfirmed_or_ambiguous_apply(self):
        self.plugin.init_plugin(self.draft(settings_prefer_ipv6=False))
        self.assert_clean_config()
        self.assertEqual([], self.commands())
        for apply in (True, "true"):
            self.plugin.init_plugin(self.draft(settings_apply=apply, onlyonce=True, control_action="pause"))
            self.assert_clean_config()
            self.assertEqual([], self.commands())
            self.assertTrue(self.plugin._control_error)
        for failure in ({"return_value": False}, {"side_effect": OSError("database unavailable")}):
            with patch.object(self.plugin, "update_config", **failure):
                self.plugin.init_plugin(self.draft())
            self.assertEqual([], self.commands())
            self.assertTrue(self.plugin._control_error)

    def test_open_form_cannot_apply_after_snapshot_becomes_unusable(self):
        draft = self.draft()
        for state in ({"age": 20, "settings": SNAPSHOT}, {"running": False, "settings": SNAPSHOT},
                      {"settings": {**SNAPSHOT, "revision": "b" * 64}},
                      {"settings": {**SNAPSHOT, "pending": True}},
                      {"settings": {**SNAPSHOT, "writable": False}},
                      {"settings": {**SNAPSHOT, "values": {"prefer_ipv6": False}}}, {}):
            with self.subTest(state=state):
                self.status(**state)
                self.plugin.init_plugin(dict(draft))
                self.assertEqual([], self.commands())
                self.assertTrue(self.plugin._control_error)
        self.assert_clean_config()

    def test_draft_cannot_be_retargeted_even_when_revisions_match(self):
        other = self.root / "other"
        other.mkdir()
        (other / "status.json").write_bytes((self.bridge / "status.json").read_bytes())
        self.plugin.init_plugin(self.draft(bridge_dir=str(other)))
        self.assertTrue(self.plugin._control_error)
        self.assertEqual([], self.commands())
        self.assertEqual([], list((other / "commands").glob("*.json")))

    def test_invalid_input_cannot_submit_even_an_otherwise_valid_change(self):
        draft = self.draft()
        for key, value in (("revision", ""), ("scope", ""), ("prefer_ipv6", "false"),
                           ("upload_workers", "65"), ("max_uploads_per_account", 0),
                           ("stable_seconds", True), ("scan_interval_seconds", "1.5"),
                           ("daily_limit_bytes", "7.5e11"), ("capacity_floor_bytes", "-1"),
                           ("daily_limit_bytes", "9007199254740992"),
                           ("drive_chunk_size", "3M"), ("drive_upload_cutoff", "2G"),
                           ("drive_chunk_size", "256K"), ("drive_upload_cutoff", "512"),
                           ("rclone_path", "/bin/other"), ("shared_drives", {"Movies": "other"})):
            with self.subTest(key=key):
                self.plugin.init_plugin({**draft, "settings_" + key: value})
                self.assertEqual([], self.commands())
                self.assertTrue(self.plugin._control_error)
        self.plugin.init_plugin({**draft, "enabled": False})
        self.assertEqual([], self.commands())
        self.assert_clean_config()

    def test_no_public_api_for_editing_and_no_host_settings_or_secrets_in_forms(self):
        values = {**VALUES, "accounts_dir": "/SECRET", "source_root": "/SECRET",
                  "shared_drives": {"Movies": "SECRET"}, "client_secret": "SECRET"}
        self.status(settings={**SNAPSHOT, "values": values})
        self.assertNotIn("SECRET", json.dumps(self.plugin.get_form()))
        self.assertNotIn("SECRET", json.dumps(asdict(self.plugin.get_status())))
        request = self.module.CommandRequest("update_settings")
        self.assertEqual("error", self.plugin.submit_command(request).status)
        self.assertEqual([], self.commands())

    def test_partial_offline_or_read_only_status_cannot_offer_editable_defaults(self):
        for state in ({"age": 16, "settings": SNAPSHOT}, {"running": False, "settings": SNAPSHOT},
                      {"settings": {**SNAPSHOT, "revision": "invalid"}},
                      {"settings": {**SNAPSHOT, "values": []}}, {"settings": None}):
            with self.subTest(state=state):
                self.status(**state)
                form, defaults = self.plugin.get_form()
                self.assertNotIn("settings_revision", defaults)
                self.assertIn("onlyonce", json.dumps(form))
        for state in ({"pending": True}, {"writable": False}):
            self.status(settings={**SNAPSHOT, **state})
            form, _ = self.plugin.get_form()
            for node in nodes(form):
                props = node.get("props", {})
                if props.get("model") == "settings_apply":
                    self.assertTrue(props.get("disabled") or props.get("readonly"))

    def test_older_backend_still_supports_one_off_controls(self):
        self.status()
        form, defaults = self.plugin.get_form()
        self.assertNotIn("settings_revision", defaults)
        self.assertIn("onlyonce", json.dumps(form))
        self.plugin.init_plugin({**defaults, **self.config, "onlyonce": True, "control_action": "resume"})
        self.assertEqual(["resume"], [item["action"] for item in self.commands()])


class V2SettingsTests(SettingsContract, unittest.TestCase):
    version = 2


class V3SettingsTests(SettingsContract, unittest.TestCase):
    version = 3


if __name__ == "__main__":
    unittest.main()
