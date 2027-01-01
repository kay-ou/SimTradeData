# -*- coding: utf-8 -*-
"""更新ETF净值、历史份额、标的指数和带公布日期的汇率补充资料。"""

import argparse
from pathlib import Path

from simtradedata.etf_research import date_range, parse_symbols, restore_dataset, update
from simtradedata.utils.paths import DATA_PATH
from simtradedata.update_validation import validate_updates


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DATA_PATH)
    parser.add_argument(
        "--symbols", help="逗号分隔ETF代码；默认已有ETF池，池为空时更新四只核心ETF"
    )
    parser.add_argument("--start-date", default="2013-01-01", help="H10归档、VIX和美国国债收益率起始日期；其他资料沿用来源范围")
    parser.add_argument("--restore-dataset", help="恢复清单中的数据集，例如 nav/513100.SS；仅恢复，不下载")
    parser.add_argument("--restore-file", type=Path, help="与当前清单哈希一致的Parquet备份")
    parser.add_argument(
        "--end-date", help="默认最近已结束的中国交易日；不虚构来源尚未公布的数据"
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="重取可变源；已验证历史汇率归档继续保留原版本",
    )
    args = parser.parse_args(argv)
    if (args.restore_dataset is not None) != (args.restore_file is not None):
        parser.error("--restore-dataset 和 --restore-file 必须同时提供")
    if args.restore_dataset is not None:
        if not args.restore_dataset.strip():
            parser.error("--restore-dataset 不能为空")
        restore_dataset(args.data_dir, args.restore_dataset, args.restore_file)
        print(f"已恢复 {args.restore_dataset}；可重新运行更新或导出")
        return 0
    try:
        symbols = parse_symbols(args.symbols)
        args.start_date, _ = date_range(args.start_date, args.end_date)
    except (ValueError, TypeError) as error:
        parser.error(str(error))
    result = update(
        args.data_dir, symbols, args.start_date, args.end_date, args.refresh
    )
    partial = sum(unit.get("status") == "partial" for unit in result["failed_units"])
    print(f"写入 {result['written']} 条，跳过 {result['skipped']} 个已刷新单元，"
          f"失败 {len(result['failed_units']) - partial} 个，资料不完整 {partial} 个")
    for failure in result["failed_units"]:
        state = "资料不完整，已保存可用数据" if failure.get("status") == "partial" else "失败，保留此前数据"
        print(f"  {failure['unit']} [{state}, {failure.get('category', 'unknown')}]: {failure['detail']}")
    validation = validate_updates(args.data_dir, [{'dataset':'etf_research', 'start_date':args.start_date,
                                  'end_date':args.end_date, 'symbols':symbols}], result['failed_units'])
    return 1 if validation['status'] != 'pass' else 0


if __name__ == "__main__":
    raise SystemExit(main())
