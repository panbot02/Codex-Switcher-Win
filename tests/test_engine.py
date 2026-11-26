"""Unit tests for Codex Switcher Windows core engine and CLI."""

from __future__ import annotations

import base64
import contextlib
import json
import sqlite3
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from codex_switcher.cli import build_parser
from codex_switcher.engine import (
    CodexSwitcherEngine,
    SwitchOptions,
    _mask_secret,
    _set_toml_kv,
)


def _make_jwt(exp_ts: int) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp_ts}).encode()).decode().rstrip("=")
    return f"{hdr}.{payload}.sig"


class EngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / ".codex-switcher"
        self.codex_dir = base / ".codex"
        self.ccsw_dir = base / ".cc-switch"
        self.codex_dir.mkdir(parents=True)
        self.root.mkdir(parents=True)

        self.logs: list[str] = []
        self.engine = CodexSwitcherEngine(
            root=self.root,
            codex_dir=self.codex_dir,
            ccsw_dir=self.ccsw_dir,
            on_log=self.logs.append,
        )

        # Write providers.json
        providers = {
            "providerId": "main",
            "officialBaseUrl": "https://chatgpt.com/backend-api/codex",
            "proxy": "",
            "providers": [
                {
                    "id": "official",
                    "name": "官方",
                    "mode": "chatgpt",
                    "model": "gpt-6-astra",
                    "effort": "high",
                    "authFile": str(self.root / "auth" / "official.json"),
                },
                {
                    "id": "relay-a",
                    "name": "中继 A",
                    "mode": "apikey",
                    "model": "gpt-6-astra",
                    "effort": "medium",
                    "baseUrl": "https://relay.example.com/v1",
                    "wireApi": "responses",
                    "apiKey": "sk-1234567890abcdef",
                },
            ],
        }
        (self.root / "providers.json").write_text(json.dumps(providers), encoding="utf-8")

        # Initial config.toml (broken custom provider to test self-healing)
        (self.codex_dir / "config.toml").write_text(
            '# User comment\nmodel_provider = "custom"\nmodel = "old-model"\ndisable_response_storage = true\n',
            encoding="utf-8",
        )

        # Initial ChatGPT auth.json with valid token (3 days left)
        auth_data = {
            "auth_mode": "chatgpt",
            "tokens": {
                "access_token": _make_jwt(int(time.time()) + 3 * 86400),
                "refresh_token": "rt_dummy",
                "account_id": "acct_123",
            },
        }
        (self.codex_dir / "auth.json").write_text(json.dumps(auth_data), encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_mask_secret(self) -> None:
        self.assertEqual(_mask_secret("Bearer sk-123456abcdef"), "Bearer sk-123456***")

    def test_toml_windows_backslash_escaping(self) -> None:
        text = 'model_provider = "main"\n'
        updated = _set_toml_kv(text, "model_catalog_json", r"C:\Users\Alice\.codex-switcher\magpie-models.json")
        parsed = tomllib.loads(updated)
        self.assertEqual(
            parsed["model_catalog_json"],
            r"C:\Users\Alice\.codex-switcher\magpie-models.json",
        )

    def test_switch_to_relay_preserves_chatgpt_auth_and_migrates_history(self) -> None:
        # Prepare sqlite state_5.sqlite + session jsonl
        db_path = self.codex_dir / "state_5.sqlite"
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("CREATE TABLE threads (id TEXT, model_provider TEXT)")
            conn.execute("INSERT INTO threads VALUES ('t1', 'openai'), ('t2', 'custom')")
            conn.commit()

        sess_dir = self.codex_dir / "sessions" / "2026"
        sess_dir.mkdir(parents=True)
        sess_file = sess_dir / "chat1.jsonl"
        sess_file.write_text(
            '{"model_provider":"openai","model_provider_id":"custom"}\n', encoding="utf-8"
        )
        copy_file = sess_dir / "chat1.jsonl_副本"
        copy_file.write_text('{"model_provider":"openai"}\n', encoding="utf-8")

        rc = self.engine.run("relay-a", SwitchOptions(verify=False, restart=False))
        self.assertEqual(rc, 0)

        # Verify config.toml updated and valid TOML
        cfg_text = (self.codex_dir / "config.toml").read_text(encoding="utf-8")
        doc = tomllib.loads(cfg_text)
        self.assertEqual(doc["model_provider"], "main")
        self.assertEqual(doc["model"], "gpt-6-astra")
        self.assertEqual(doc["model_reasoning_effort"], "medium")
        self.assertNotIn("disable_response_storage", doc)
        sec = doc["model_providers"]["main"]
        self.assertEqual(sec["base_url"], "https://relay.example.com/v1")
        self.assertEqual(sec["experimental_bearer_token"], "sk-1234567890abcdef")
        self.assertTrue(sec["requires_openai_auth"])
        self.assertIn("# User comment", cfg_text)

        # Verify official snapshot saved & current auth untouched
        self.assertTrue((self.root / "auth" / "official.json").is_file())
        cur_auth = json.loads((self.codex_dir / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(cur_auth["auth_mode"], "chatgpt")

        # Verify sqlite & jsonl migrated
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            providers = [r[0] for r in conn.execute("SELECT model_provider FROM threads").fetchall()]
        self.assertEqual(providers, ["main", "main"])
        self.assertIn('"model_provider":"main"', sess_file.read_text(encoding="utf-8"))
        self.assertIn('"model_provider_id":"main"', sess_file.read_text(encoding="utf-8"))
        self.assertIn('"model_provider":"main"', copy_file.read_text(encoding="utf-8"))

        # Verify inspect_current_status detects relay-a
        st = self.engine.inspect_current_status()
        self.assertEqual(st.current_id, "relay-a")
        self.assertTrue(st.has_token)

        # Verify second switch is NOOP
        self.logs.clear()
        rc2 = self.engine.run("relay-a", SwitchOptions(verify=False, restart=False))
        self.assertEqual(rc2, 0)
        self.assertIn("无需切换", "".join(self.logs))

    def test_dry_run_does_not_mutate_files(self) -> None:
        before = (self.codex_dir / "config.toml").read_text(encoding="utf-8")
        rc = self.engine.run("relay-a", SwitchOptions(dry_run=True, verify=False))
        self.assertEqual(rc, 0)
        after = (self.codex_dir / "config.toml").read_text(encoding="utf-8")
        self.assertEqual(before, after)

    def test_switch_back_to_official(self) -> None:
        self.assertEqual(self.engine.run("relay-a", SwitchOptions(verify=False)), 0)
        self.assertEqual(self.engine.run("official", SwitchOptions(verify=False)), 0)
        doc = tomllib.loads((self.codex_dir / "config.toml").read_text(encoding="utf-8"))
        sec = doc["model_providers"]["main"]
        self.assertEqual(sec["base_url"], "https://chatgpt.com/backend-api/codex")
        self.assertNotIn("experimental_bearer_token", sec)
        st = self.engine.inspect_current_status()
        self.assertEqual(st.current_id, "official")
        self.assertFalse(st.has_token)

    def test_ccswitch_sync(self) -> None:
        self.ccsw_dir.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(self.ccsw_dir / "cc-switch.db")) as db:
            db.execute(
                "CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, is_current INTEGER, settings_config TEXT)"
            )
            db.execute(
                "INSERT INTO providers VALUES (?, 'codex', ?, 0, ?)",
                ("p-relay", "Relay A", json.dumps({"config": "https://relay.example.com/v1"})),
            )
            db.commit()

        rc = self.engine.run("relay-a", SwitchOptions(verify=False, ccswitch=True))
        self.assertEqual(rc, 0)
        with contextlib.closing(sqlite3.connect(self.ccsw_dir / "cc-switch.db")) as db:
            is_cur = db.execute("SELECT is_current FROM providers WHERE id='p-relay'").fetchone()[0]
        self.assertEqual(is_cur, 1)
        settings = json.loads((self.ccsw_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["currentProviderCodex"], "p-relay")

    def test_magpie_off_conflict_merge_restore(self) -> None:
        bk = self.root / "backups" / "20261126_120000-magpie"
        bk.mkdir(parents=True)
        before_toml = (
            'model_provider = "main"\n'
            'model = "gpt-6-astra"\n\n'
            "[model_providers.main]\n"
            'name = "main"\n'
            'wire_api = "responses"\n'
            'base_url = "https://chatgpt.com/backend-api/codex"\n'
            "requires_openai_auth = true\n"
        )
        (bk / "config.toml.before").write_text(before_toml, encoding="utf-8")
        (bk / "config.toml.after.sha256").write_text("different_hash\n", encoding="utf-8")

        # Current config has user manual edit + magpie settings
        current_toml = (
            'model_provider = "main"\n'
            'model = "gpt-6-astra"\n'
            'model_catalog_json = "C:\\\\Users\\\\me\\\\magpie-models.json"\n'
            'custom_user_flag = "keep-me"\n\n'
            "[model_providers.main]\n"
            'name = "main"\n'
            'wire_api = "responses"\n'
            'base_url = "http://127.0.0.1:3425/v1"\n'
            'experimental_bearer_token = "magpie"\n'
            "requires_openai_auth = true\n"
        )
        (self.codex_dir / "config.toml").write_text(current_toml, encoding="utf-8")

        rc = self.engine.run("magpie-off", SwitchOptions(restart=False))
        self.assertEqual(rc, 0)
        restored = tomllib.loads((self.codex_dir / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(restored["custom_user_flag"], "keep-me")
        self.assertNotIn("model_catalog_json", restored)
        self.assertEqual(
            restored["model_providers"]["main"]["base_url"],
            "https://chatgpt.com/backend-api/codex",
        )
        self.assertNotIn("experimental_bearer_token", restored["model_providers"]["main"])

    def test_cli_parser(self) -> None:
        args = build_parser().parse_args(["relay-a", "--restart", "--no-verify", "--dry-run"])
        self.assertEqual(args.target, "relay-a")
        self.assertTrue(args.restart)
        self.assertTrue(args.no_verify)
        self.assertTrue(args.dry_run)

    def test_fetch_and_save_models_from_relay(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_http(url, *, method="GET", headers=None, data=None, proxy="", timeout=20.0):
            calls.append((url, headers or {}))
            if url == "https://relay.example.com/v1/models":
                payload = json.dumps(
                    {
                        "data": [
                            {"id": "claude-3-7-sonnet"},
                            {"id": "gpt-5.3-codex"},
                            {"id": "gpt-5.2"},
                        ]
                    }
                )
                return 200, payload, ""
            return 404, "", "Not Found"

        # Point relay-a to baseUrl without /v1 suffix to test auto /v1/models
        cfg = self.engine.load_providers_config()
        for p in cfg["providers"]:
            if p["id"] == "relay-a":
                p["baseUrl"] = "https://relay.example.com"
                p["model"] = "nonexistent-old-model"
        self.engine.save_providers_config(cfg)

        with mock.patch.object(self.engine, "_http_request", side_effect=fake_http):
            results = self.engine.fetch_and_save_models("relay-a")

        self.assertIn("relay-a", results)
        models, selected = results["relay-a"]
        self.assertEqual(models[0], "gpt-5.3-codex")
        self.assertEqual(selected, "gpt-5.3-codex")
        self.assertEqual(calls[0][0], "https://relay.example.com/v1/models")
        self.assertEqual(calls[0][1].get("Authorization"), "Bearer sk-1234567890abcdef")

        # Verify providers.json was auto-updated
        saved = self.engine.load_providers_config()
        relay = next(p for p in saved["providers"] if p["id"] == "relay-a")
        self.assertEqual(relay["model"], "gpt-5.3-codex")

        # Verify manual model selection also persists
        self.assertTrue(self.engine.update_provider_model("relay-a", "gpt-5.2"))
        saved2 = self.engine.load_providers_config()
        relay2 = next(p for p in saved2["providers"] if p["id"] == "relay-a")
        self.assertEqual(relay2["model"], "gpt-5.2")


if __name__ == "__main__":
    unittest.main()
