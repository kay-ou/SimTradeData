"""Verify and supplement existing overseas market histories without changing source databases."""

import argparse
import json
from pathlib import Path

from simtradedata.deskx_release import read_hkex_board_lots
from simtradedata.market_supplements import build_supplements, download_regional_research, supplement_tw_official, download_hk_financial_research
from simtradedata.tw_valuation import supplement_tw_valuation, download_mops_research
from simtradedata.international_financials import supplement_international_financials, supplement_cross_market_financials, download_hk_statement_research
from simtradedata.tw_government import supplement_government_balances


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-root', default='data')
    parser.add_argument('--output-root', default='data/overseas-supplements')
    parser.add_argument('--evidence-root', default='data/deskx-releases/evidence')
    parser.add_argument('--markets', default='us,de,tw,hk')
    parser.add_argument('--workers', type=int, default=6)
    parser.add_argument('--research-only', action='store_true')
    parser.add_argument('--offline', action='store_true')
    parser.add_argument('--tw-official', action='store_true')
    parser.add_argument('--hk-research', action='store_true')
    parser.add_argument('--tw-valuation', action='store_true')
    parser.add_argument('--tw-mops-research', action='store_true')
    parser.add_argument('--tw-government-balances', action='store_true')
    parser.add_argument('--max-new-dates', type=int, default=200)
    parser.add_argument('--sec-international', action='store_true')
    parser.add_argument('--cross-market-financials', action='store_true')
    parser.add_argument('--hk-statements', action='store_true')
    args = parser.parse_args(argv)
    if args.cross_market_financials:
        if not set(args.markets.split(',')) <= {'de', 'hk'}:
            parser.error('--cross-market-financials requires --markets de,hk or a subset')
        for market in args.markets.split(','):
            result = supplement_cross_market_financials(args.data_root, args.output_root, market)
            print(json.dumps({'market': market, 'datasets': result['datasets'],
                              'added': len(result['cross_market_financials']['added_symbols'])}), flush=True)
        return 0
    if args.tw_government_balances:
        result = supplement_government_balances(args.data_root, args.output_root)
        print(json.dumps(result['datasets'], ensure_ascii=False))
        return 0
    if args.tw_mops_research:
        result = download_mops_research(args.output_root)
        print(json.dumps(result['coverage_by_market'], ensure_ascii=False))
        return 0
    if args.hk_statements:
        result = download_hk_statement_research(args.output_root)
        print(json.dumps([{'report': row['report_name'], 'rows': row['rows'], 'securities': row['securities']}
                          for row in result], ensure_ascii=False))
        return 0
    if args.sec_international:
        if not set(args.markets.split(',')) <= {'de', 'tw', 'hk'}:
            parser.error('--sec-international requires --markets de,tw,hk or a subset')
        for market in args.markets.split(','):
            result = supplement_international_financials(args.data_root, args.output_root, market)
            print(json.dumps({'market': market, 'datasets': result['datasets']}), flush=True)
        return 0
    if args.hk_research:
        print(json.dumps(download_hk_financial_research(args.output_root),ensure_ascii=False))
        return 0
    if args.research_only:
        print(json.dumps(download_regional_research(args.output_root), ensure_ascii=False, indent=2))
        return 0
    evidence = Path(args.evidence_root)
    lots = None if args.tw_valuation else read_hkex_board_lots(evidence / 'hkex-securities.xlsx')
    for market in args.markets.split(','):
        catalogue = json.loads((evidence / market / 'catalogue.json').read_text())['securities']
        if args.tw_valuation:
            if market != 'tw':
                parser.error('--tw-valuation requires --markets tw')
            result = supplement_tw_valuation(args.data_root, args.output_root, catalogue, args.workers, args.offline, args.max_new_dates)
        elif args.tw_official:
            result = supplement_tw_official(args.data_root, args.output_root, catalogue)
        else:
            result = build_supplements(args.data_root, args.output_root, market, catalogue, lots, args.workers, args.offline)
        print(json.dumps({'market': market, 'datasets': result['datasets'], 'unresolved': len(result['unresolved'])}), flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
