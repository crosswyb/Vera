"""Offline scope for legacy tests which explicitly enable a search capability."""

from unittest.mock import patch

from live.meeting_ask import MeetingAsk
from live.provider_settings import ProviderSettings
from live.workbench import Workbench
from live_api import create_app as _create_app


_SEARCH = {
    "ZSJH_WB_SEARCH_PROVIDER": "tavily",
    "ZSJH_WB_SEARCH_ENDPOINT": "http://127.0.0.1:1/fixture",
    "ZSJH_WB_SEARCH_API_KEY": "synthetic-fixture-key",
    "ZSJH_WB_SEARCH_APPROVED": "true",
}


def offline_workbench(store, root, capabilities):
    """Bind real receipt machinery for tests constructing a Workbench without the API."""
    wb = Workbench(store, root, capabilities)
    with patch.dict("os.environ", _SEARCH if capabilities.get("search_enabled") else {}):
        wb.provider_settings = ProviderSettings()
    wb.meeting_ask = MeetingAsk(wb, wb.provider_settings)
    wb.meeting_ask.sync_recipient()
    return wb


def create_app(database=None, config=None):
    if (config or {}).get("WORKBENCH_CAPABILITIES", {}).get("search_enabled") is not True:
        return _create_app(database, config)
    # A capability flag alone is no longer an approved service. Test-only
    # fixtures configure a loopback search account; individual tests still
    # supply their own fake search/transport or assert no request occurs.
    with patch.dict("os.environ", _SEARCH):
        return _create_app(database, config)
