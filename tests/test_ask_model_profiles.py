"""Ask model configuration must preserve destination and account boundaries."""

import json
import unittest
from threading import RLock
from types import SimpleNamespace

from live.ask_model_profiles import catalog, select
from live.provider_settings import ModelService


class AskModelProfilesBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.key = b"local-test-fingerprint"
        self.primary = ModelService(provider="openai_compatible", base_url="http://127.0.0.1:8000/v1",
                                    name="sample", api_key="fixture-first-account")
        self.other = self.primary.model_copy(update={"base_url": "http://127.0.0.1:9000/v1", "api_key": ""})
        self.settings = SimpleNamespace(current=SimpleNamespace(revision=7, model=self.primary),
                                        model_profiles=[self.primary, self.other], lock=RLock())

    def test_catalog_ids_are_distinct_and_opaque(self):
        current = catalog(self.settings, self.key)
        first, second = current["profiles"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertNotEqual(first["name"], second["name"])
        self.assertEqual(current["default_id"], first["id"])
        self.assertRegex(first["id"], r"^[a-f0-9]{64}$")
        rendered = json.dumps(current)
        for private in (self.primary.base_url, self.other.base_url, self.primary.api_key):
            self.assertNotIn(private, rendered)
        selected = select(self.settings, self.key, second["id"], second["version"])
        self.assertEqual(selected.base_url, self.other.base_url)
        with self.assertRaises(ValueError):
            select(self.settings, self.key, second["id"], second["version"], "high")

    def test_rotating_the_service_credential_invalidates_selection_version(self):
        first = catalog(self.settings, self.key)["profiles"][0]
        rotated = self.primary.model_copy(update={"api_key": "fixture-rotated-account"})
        self.settings.current.model = rotated
        self.settings.model_profiles[0] = rotated
        new = catalog(self.settings, self.key)["profiles"][0]
        self.assertEqual(first["id"], new["id"])
        self.assertNotEqual(first["version"], new["version"])
        with self.assertRaises(ValueError):
            select(self.settings, self.key, first["id"], first["version"])
        self.assertEqual(select(self.settings, self.key, new["id"], new["version"]), rotated)

    def test_configured_default_omits_override_and_keeps_payload_rules(self):
        model = ModelService(name="deepseek-v4-flash", api_key="fixture", thinking="enabled", reasoning_effort="high")
        self.settings.current.model = model
        self.settings.model_profiles = [model]
        profile, = catalog(self.settings, self.key)["profiles"]
        self.assertEqual(profile["efforts"], ["high", "max"])
        choice = (self.settings, self.key, profile["id"], profile["version"])
        self.assertEqual(select(*choice).payload("rules", {})["reasoning_effort"], "high")
        self.assertEqual(select(*choice, "max").payload("rules", {})["reasoning_effort"], "max")
        self.assertEqual(self.settings.current.model.reasoning_effort, "high")
