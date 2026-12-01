# -*- coding: utf-8 -*-
"""更新ETF净值、历史份额、标的指数和带公布日期的汇率补充资料。"""

import argparse
from pathlib import Path

from simtradedata.etf_research import date_range, parse_symbols, restore_dataset, update
from simtradedata.utils.paths import DATA_PATH


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DATA_PATH)
    parser.add_argument(
        "--symbols", help="逗号分隔ETF代码；默认已有ETF池，池为空时更新四只核心ETF"
    )
    parser.add_argument("--start-date", default="2013-01-01", help="H10汇率归档起始范围；其他资料沿用各来源请求范围")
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
    print(
        f"写入 {result['written']} 条，跳过 {result['skipped']} 个已刷新单元，失败 {len(result['failed_units'])} 个"
    )
    for failure in result["failed_units"]:
        print(f"  {failure['unit']}: {failure['detail']}")
    return 1 if result["failed_units"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
