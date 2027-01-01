"""Download a selected ETF or overseas asset as a separate K-line extension package."""

import argparse
import json

from simtradedata.extensions import download_etf, download_foreign, download_crypto


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--symbol', required=True)
    parser.add_argument('--market', choices=['cn', 'us', 'hk', 'tw', 'de', 'crypto'], default='cn')
    parser.add_argument('--asset-type', choices=['stock', 'etf', 'security'])
    parser.add_argument('--start-date', required=True)
    parser.add_argument('--end-date')
    parser.add_argument('--output-root')
    args = parser.parse_args(argv)
    if args.market == 'crypto':
        if args.asset_type is not None:
            parser.error('虚拟币扩展类型自动标记为 crypto')
        result = download_crypto(args.symbol, args.start_date, args.end_date,
                                 args.output_root or 'data/extensions/crypto')
    elif args.market == 'cn':
        if args.asset_type not in {None, 'etf'}:
            parser.error('境内股票使用默认股票下载入口；此入口仅支持境内ETF')
        result = download_etf(args.symbol, args.start_date, args.end_date, args.output_root or 'data/extensions/etf')
    else:
        result = download_foreign(args.symbol, args.market, args.start_date, args.end_date,
                                  args.output_root, args.asset_type or 'security')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
