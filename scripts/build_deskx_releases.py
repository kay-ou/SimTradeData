"""Build explicitly requested DeskX regional release assets from existing history."""

import argparse
import json
from pathlib import Path

from simtradedata.deskx_release import LANGUAGE_MARKETS, build_market_release, read_hkex_board_lots, sha256


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-root', default='data')
    parser.add_argument('--output-root', default='data/deskx-releases')
    parser.add_argument('--catalogues', required=True, help='Directory containing <market>/catalogue.json')
    parser.add_argument('--hkex-securities', required=True, help='Official HKEX ListOfSecurities.xlsx')
    parser.add_argument('--markets', default='cn,us,de,tw,hk')
    args = parser.parse_args(argv)
    lots = read_hkex_board_lots(args.hkex_securities)
    releases = []
    for market in args.markets.split(','):
        catalogue = Path(args.catalogues) / market / 'catalogue.json'
        data = json.loads(catalogue.read_text()) if market != 'cn' else {}
        evidence = {'classification': data.get('classification_source', 'Yahoo verified quoteType'),
                    'catalogue_observed_at': data.get('observed_at'), 'historical_classification_verified': False}
        if market == 'cn':
            evidence['classification'] = 'BaoStock security_type and existing CN stock-code classification'
        if market == 'hk':
            evidence.update({'board_lot_source': 'https://www.hkex.com.hk/eng/services/trading/securities/securitieslists/ListOfSecurities.xlsx',
                             'board_lot_source_sha256': sha256(args.hkex_securities),
                             'historical_board_lots_verified': False})
        if market == 'tw':
            evidence.update({key: data[key] for key in ('otc_source_url', 'otc_source_sha256') if key in data})
        receipt = build_market_release(args.data_root, args.output_root, market,
                                       data.get('securities', []), lots, evidence)
        releases.append(receipt)
        print(json.dumps(receipt, ensure_ascii=False), flush=True)
    (Path(args.output_root) / 'regional-releases.json').write_text(json.dumps(
        {'language_markets': LANGUAGE_MARKETS, 'releases': releases}, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
