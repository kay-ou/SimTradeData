"""Export the common daily-data contract with the correct market identity."""

from simtradedata.config.markets import MARKETS


def export_market(writer, output, market, progress_callback=None):
    if market not in MARKETS:
        raise ValueError("Unsupported market")
    writer.export_to_parquet(
        str(output),
        market=market,
        progress_callback=progress_callback,
    )
