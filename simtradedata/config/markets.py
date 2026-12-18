"""Market identities shared by routing, validation and export."""

MARKETS = {
    "cn": {"currency": "CNY", "calendar": "XSHG", "timezone": "Asia/Shanghai", "benchmark": "000300.SS"},
    "us": {"region": "us", "currency": "USD", "exchanges": ["NMS", "NGM", "NCM", "NYQ", "ASE", "PCX"], "calendar": "XNYS", "timezone": "America/New_York", "benchmark": "^GSPC"},
    "hk": {"region": "hk", "currency": "HKD", "exchanges": ["HKG"], "calendar": "XHKG", "timezone": "Asia/Hong_Kong", "benchmark": "^HSI"},
    "tw": {"region": "tw", "currency": "TWD", "exchanges": ["TAI", "TWO"], "calendar": "XTAI", "timezone": "Asia/Taipei", "benchmark": "^TWII"},
    "de": {"region": "de", "currency": "EUR", "exchanges": ["GER"], "calendar": "XETR", "timezone": "Europe/Berlin", "benchmark": "^GDAXI"},
}
MARKET_SUFFIXES = {"SS": "cn", "SZ": "cn", "BJ": "cn", "US": "us", "HK": "hk", "TW": "tw", "TWO": "tw", "DE": "de"}
REGIONAL_MARKETS = frozenset({"hk", "tw", "de"})
