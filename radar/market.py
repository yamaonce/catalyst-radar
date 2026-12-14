"""Optional market context: public crypto price/volume snapshots around detection time.

The pipeline is complete without this module; when the provider is unreachable the block says
so. Venue-aggregated volume is never described as total market volume, and nothing here is a
buy/sell recommendation.
"""
from __future__ import annotations

import json
import urllib.request

from .model import iso
from .net import tls_context
from .sources import MAX_BYTES, SourceError, error_code

PROVIDERS = {"coingecko": ("https://api.coingecko.com/api/v3/simple/price", "CoinGecko public API")}
USER_AGENT = "CatalystRadar/1.0 (information-only market-context reader)"


def _fetch(url: str) -> bytes:
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=tls_context()))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with opener.open(request, timeout=10) as response:
        payload = response.read(MAX_BYTES + 1)
    if len(payload) > MAX_BYTES:
        raise SourceError("RESPONSE_TOO_LARGE")
    return payload


def snapshot(config: dict, now, *, fetcher=_fetch) -> dict:
    options = config.get("market_context") or {}
    if not options.get("enabled"):
        return {"status": "DISABLED", "note": "Optional market context is disabled; the briefing is complete without it."}
    provider = options.get("provider", "coingecko")
    if provider not in PROVIDERS:
        return {"status": "UNAVAILABLE", "reason": "UNKNOWN_PROVIDER",
                "note": "The configured provider is not registered; nothing was fetched and no provider was substituted."}
    assets = options.get("assets") or {"BTC": "bitcoin", "ETH": "ethereum"}
    if not isinstance(assets, dict) or not assets or not all(isinstance(key, str) and isinstance(value, str) for key, value in assets.items()):
        return {"status": "UNAVAILABLE", "reason": "INVALID_ASSET_CONFIGURATION", "note": "Asset map is malformed; nothing was fetched."}
    base, name = PROVIDERS[provider]
    url = base + "?ids=" + ",".join(sorted(assets.values())) + "&vs_currencies=usd&include_24hr_change=true&include_24hr_vol=true"
    try:
        data = json.loads(fetcher(url))
        if not isinstance(data, dict):
            raise SourceError("UNEXPECTED_SHAPE")
        instruments = []
        for symbol, asset_id in sorted(assets.items()):
            entry = data.get(asset_id)
            if not isinstance(entry, dict):
                continue
            instruments.append({"symbol": symbol, "provider_id": asset_id,
                                "price_usd": entry.get("usd") if isinstance(entry.get("usd"), (int, float)) else None,
                                "change_24h_pct": entry.get("usd_24h_change") if isinstance(entry.get("usd_24h_change"), (int, float)) else None,
                                "volume_24h_usd": entry.get("usd_24h_vol") if isinstance(entry.get("usd_24h_vol"), (int, float)) else None})
        return {"status": "OK", "provider": name, "provider_key": provider, "source_url": url,
                "fetched_at": iso(now), "instruments": instruments,
                "window": "24-hour change and 24-hour volume exactly as reported by the provider at fetch time",
                "delay_note": "The provider aggregates venue data with its own delay; this is not a consolidated real-time tape.",
                "volume_note": "These volumes cover the provider's tracked venues only and are never total global market volume.",
                "session_note": "Crypto trades continuously; no market-open/close session applies to these instruments.",
                "advice_note": "Context only; nothing here is a buy or sell recommendation."}
    except (OSError, ValueError, TypeError, SourceError) as error:
        return {"status": "UNAVAILABLE",
                "reason": error_code(error) if isinstance(error, (OSError, ValueError, SourceError)) else "MARKET_CONTEXT_FAILURE",
                "note": "Optional context could not be fetched; the briefing is complete without it and no cached or invented figures are substituted."}
