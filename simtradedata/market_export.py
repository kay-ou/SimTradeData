"""Export the common daily-data contract with the correct market identity."""

from simtradedata.config.markets import MARKETS


def export_market(writer, output, market, progress_callback=None):
    if market not in MARKETS:
        raise ValueError("Unsupported market")
    if market != 'cn':
        raise ValueError('海外标的使用按需扩展下载，不生成默认Desk数据包')
    writer.export_to_parquet(
        str(output),
        market=market,
        progress_callback=progress_callback,
    )
