"""Seven-provider configuration and durable consent regressions (synthetic only)."""

import json
import os
import unittest
from unittest.mock import patch

from live.model_transport import model_http_error
from live.provider_settings import (
    SEARCH_PROVIDER_DEFAULTS, SEARCH_PROVIDER_LABELS, ProviderSettings,
    SearchService, SettingsUpdate, credential_endpoint, from_environment,
    search_fetch_endpoint, search_request_endpoint,
)
from live_api import create_app
from tests import test_provider_settings as fixtures


class SearchProviderSettingsV2(unittest.TestCase):
    setUp = fixtures.ProviderSettingsTest.setUp
    draft = fixtures.ProviderSettingsTest.draft
    save = fixtures.ProviderSettingsTest.save

    def recipient(self):
        ask = self.app.extensions["meeting_ask"]
        with self.store.read_transaction() as db:
            return ask._search_recipient(db)

    def select(self, provider, endpoint, key=None):
        value = self.draft()
        value["search"].update(provider=provider, base_url=endpoint, use_model_key=False, api_key=key)
        return value

    def test_provider_defaults_and_explicit_endpoints(self):
        endpoints = {
            "deepseek": "https://api.deepseek.com/v1/tools/search",
            "tavily": "https://api.tavily.com/search",
            "keenable": "https://api.keenable.ai/v1/search",
            "exa": "https://api.exa.ai/search",
            "firecrawl": "https://api.firecrawl.dev/v2/search",
            "jina": "https://s.jina.ai/",
            "perplexity": "https://api.perplexity.ai/search",
        }
        self.assertEqual(set(SEARCH_PROVIDER_LABELS), set(endpoints))
        for provider, target in endpoints.items():
            with self.subTest(provider=provider):
                config = from_environment({"ZSJH_WB_SEARCH_PROVIDER": provider, "ZSJH_WB_SEARCH_API_KEY": "synthetic-key"})
                self.assertEqual(config.search.base_url, SEARCH_PROVIDER_DEFAULTS[provider])
                self.assertEqual(SearchService(provider=provider).base_url, config.search.base_url)
                self.assertEqual(search_request_endpoint(provider, config.search.base_url), target)
                self.assertEqual(search_request_endpoint(provider, target), target)
                fetch = search_fetch_endpoint(provider, config.search.base_url)
                self.assertEqual(fetch, "https://api.keenable.ai/v1/fetch" if provider == "keenable" else None)
                self.assertEqual(from_environment({"ZSJH_WB_SEARCH_PROVIDER": provider,
                    "ZSJH_WB_SEARCH_ENDPOINT": "https://gateway.invalid/tenant"}).search.base_url,
                    "https://gateway.invalid/tenant")

    def test_official_aliases_but_not_custom_tenant_paths(self):
        for provider, aliases in {
            "deepseek": ["/v1"],
            "keenable": ["/v1", "/v1/search"],
            "exa": ["/search"],
            "firecrawl": ["/v2", "/v2/search"],
            "perplexity": ["/search"],
        }.items():
            for alias in aliases:
                with self.subTest(provider=provider, alias=alias):
                    base = SEARCH_PROVIDER_DEFAULTS[provider]
                    self.assertEqual(credential_endpoint(provider, base), credential_endpoint(provider, base + alias))
                    self.assertNotEqual(credential_endpoint(provider, "https://gateway.invalid/tenant"),
                                        credential_endpoint(provider, "https://gateway.invalid/tenant" + alias))
        self.assertEqual(search_request_endpoint("firecrawl", "https://gateway.invalid/v1"),
                         "https://gateway.invalid/v1/search")
        self.assertNotEqual(credential_endpoint("firecrawl", SEARCH_PROVIDER_DEFAULTS["firecrawl"]),
                            credential_endpoint("firecrawl", SEARCH_PROVIDER_DEFAULTS["firecrawl"] + "/v1"))
        self.assertEqual(search_request_endpoint("jina", "https://gateway.invalid/custom"),
                         "https://gateway.invalid/custom")
        for custom in ("https://gateway.invalid/custom/", "https://gateway.invalid/chat/completions"):
            self.assertEqual(SearchService(provider="jina", base_url=custom).base_url, custom)
            self.assertEqual(search_request_endpoint("jina", custom), custom)
        self.assertNotEqual(credential_endpoint("jina", "https://gateway.invalid/team"),
                            credential_endpoint("jina", "https://gateway.invalid/team/"))
        self.assertEqual(search_request_endpoint("exa", "https://search"), "https://search/search")
        self.assertEqual(search_fetch_endpoint("keenable", "https://gateway.invalid/team/v1"),
                         "https://gateway.invalid/team/v1/fetch")

    def test_seven_providers_isolate_credentials_and_restore_addresses(self):
        for provider in ("keenable", "exa", "firecrawl", "jina", "perplexity", "tavily", "deepseek"):
            endpoint = f"https://gateway.invalid/{provider}"
            with self.subTest(provider=provider):
                previous = self.settings.current.search
                draft = self.select(provider, previous.base_url)
                self.assertFalse(self.settings.preview(SettingsUpdate.model_validate(draft)).search.api_key)
                draft = self.select(provider, endpoint, "synthetic-" + provider)
                response = self.save(draft)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("synthetic-" + provider, response.get_data(as_text=True))
                reopened = ProviderSettings(self.path)
                self.assertEqual(reopened.current.search.key(reopened.current.model), "synthetic-" + provider)
                self.assertEqual(reopened.public()["search_addresses"][provider], endpoint)
                self.assertEqual(self.recipient()["name"], SEARCH_PROVIDER_LABELS[provider])
                if provider == "keenable":
                    self.assertEqual(self.recipient()["fetch_url"], endpoint + "/v1/fetch")
                else:
                    self.assertNotIn("fetch_url", self.recipient())
                self.assertEqual(os.stat(self.settings.search_state_path).st_mode & 0o777, 0o600)
                self.assertNotIn("synthetic-" + provider, self.settings.search_state_path.read_text())
        self.assertEqual(len(ProviderSettings(self.path).public()["search_addresses"]), 7)
        # Switched back to an old provider: no new fields in providers.json.
        self.assertNotIn("search_epoch", json.loads(self.path.read_text()))
        self.assertNotIn("search_addresses", json.loads(self.path.read_text()))

    def test_same_path_same_key_a_b_a_invalidates_recipient_and_survives_restart(self):
        base = "https://gateway.invalid/shared"
        self.assertEqual(self.save(self.select("exa", base, "same-synthetic-key")).status_code, 200)
        first = self.recipient()["recipient_id"]
        self.assertEqual(self.save(self.select("tavily", base, "same-synthetic-key")).status_code, 200)
        second = self.recipient()["recipient_id"]
        self.assertEqual(self.save(self.select("exa", base, "same-synthetic-key")).status_code, 200)
        third = self.recipient()["recipient_id"]
        self.assertEqual(len({first, second, third}), 3)
        app = create_app(self.root / "workbench.sqlite3", {"TESTING": True,
            "WORKBENCH_SETTINGS_PATH": self.path, "WORKBENCH_ROOT": self.root / "meetings"})
        self.assertEqual(app.extensions["workbench"].capabilities["search_consent"]["recipient_id"], third)

    def test_interrupted_second_write_invalidates_old_approval_without_changing_configuration(self):
        self.assertEqual(self.save().status_code, 200)
        first = self.recipient()["recipient_id"]
        candidate = self.settings.preview(SettingsUpdate.model_validate(
            self.select("exa", "https://gateway.invalid/shared", "same-synthetic-key")))
        original_write = self.settings._atomic_write
        def fail_provider_write(path, data):
            if path == self.path:
                raise OSError("synthetic interruption")
            original_write(path, data)
        with patch.object(self.settings, "_atomic_write", side_effect=fail_provider_write):
            with self.assertRaises(OSError):
                self.settings.commit(candidate)
        self.assertEqual(self.settings.current.search.provider, "deepseek")
        self.assertIsNone(self.recipient())
        app = create_app(self.root / "workbench.sqlite3", {"TESTING": True,
            "WORKBENCH_SETTINGS_PATH": self.path, "WORKBENCH_ROOT": self.root / "meetings"})
        self.assertNotEqual(app.extensions["workbench"].capabilities["search_consent"]["recipient_id"], first)
        self.assertEqual(app.extensions["workbench_settings"].current.search.provider, "deepseek")

    def test_unknown_future_search_does_not_discard_model_speech_profiles(self):
        self.assertEqual(self.save().status_code, 200)
        raw = json.loads(self.path.read_text())
        original_model = raw["model"]
        other_model = {**original_model, "name": "second-synthetic-model"}
        raw["model_profiles"] = [other_model]
        raw["speech"]["custom_hotwords"] = ["合成热词"]
        raw["speech"]["providers"]["deepseek"]["api_key"] = "synthetic-speech-key"
        for replacement in ({"provider": "future_provider"}, {"new_capability": True}, {"provider": []}):
            changed = {**raw, "search": {**raw["search"], **replacement}}
            self.path.write_text(json.dumps(changed))
            reopened = ProviderSettings(self.path)
            self.assertTrue(reopened.current.model.configured)
            self.assertEqual(reopened.current.model.model_dump(), original_model)
            self.assertEqual(reopened.current.speech.custom_hotwords, ("合成热词",))
            self.assertEqual(reopened.current.speech.providers.deepseek.api_key, "synthetic-speech-key")
            self.assertEqual({model.name for model in reopened.model_profiles},
                             {original_model["name"], other_model["name"]})
            self.assertNotIn("synthetic-speech-key", json.dumps(reopened.public()))
            self.assertFalse(reopened.current.capabilities()["search_enabled"])
            self.assertIn("不受支持", reopened.public()["warning"])

    def test_corrupted_epoch_stops_search_but_preserves_model_and_can_recover(self):
        self.assertEqual(self.save(self.select("exa", SEARCH_PROVIDER_DEFAULTS["exa"], "synthetic-key")).status_code, 200)
        path = self.settings.search_state_path
        self.path.parent.joinpath(path.name).write_text("{bad state")
        reopened = ProviderSettings(self.path)
        self.assertFalse(reopened.current.capabilities()["search_enabled"])
        self.assertTrue(reopened.current.capabilities()["model_enabled"])
        draft = reopened.current.model_dump()
        draft["search"].update(enabled=True, api_key="synthetic-replacement")
        reopened.commit(reopened.preview(SettingsUpdate.model_validate(draft)))
        repaired = ProviderSettings(self.path)
        self.assertTrue(repaired.current.capabilities()["search_enabled"])
        self.assertFalse(repaired.search_state_invalid)
        self.assertFalse(repaired.load_error)

    def test_credit_failure_sanitized(self):
        error = model_http_error(fixtures.Response({"error": {
            "code": "insufficient_credits", "message": "synthetic-fixture-key"}}, status=402))
        self.assertIn("余额或额度不足", error.public_message())
        self.assertNotIn("synthetic-fixture-key", error.public_message())
        self.assertEqual(error.code, "insufficient_credits")

    def test_non_ascii_gateway_url_rejected_before_save_while_percent_encoded_passes(self):
        from live.provider_settings import normalize_search_base_url
        with self.assertRaises(ValueError) as ctx:
            normalize_search_base_url("tavily", "https://gateway.invalid/研发")
        self.assertIn("百分号编码", str(ctx.exception))
        bad = self.save(self.select("tavily", "https://gateway.invalid/研发", "synthetic-key"))
        self.assertEqual(bad.status_code, 400)
        good = self.save(self.select("tavily", "https://gateway.invalid/%E7%A0%94%E5%8F%91", "synthetic-key"))
        self.assertEqual(good.status_code, 200)


if __name__ == "__main__":
    unittest.main()
