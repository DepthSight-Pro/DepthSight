"""UTC minute completeness is independent of Parquet timestamp precision."""

from datetime import date

import pandas as pd
import pytest

from infra.history_pipeline import verify_complete_minute
from scripts.download_pipeline import ENRICHMENT_MARKER_COLUMN


def minute_partition(tmp_path, index, *, bad_marker=False):
    path = tmp_path / "BTCUSDT" / "kline_1m" / "2026-12-18.parquet"
    path.parent.mkdir(parents=True)
    frame = pd.DataFrame({ENRICHMENT_MARKER_COLUMN: 1.0}, index=index)
    if bad_marker:
        frame.iloc[23, 0] = float("nan")
    frame.to_parquet(path, index=True)
    return path


def utc_grid():
    return pd.date_range(
        pd.Timestamp(date(2026, 12, 18), tz="UTC"), periods=1440, freq="min"
    )


@pytest.mark.parametrize("unit", ["s", "ms", "us", "ns"])
def test_complete_enriched_minute_partition_across_parquet_units(tmp_path, unit):
    path = minute_partition(tmp_path, utc_grid().as_unit(unit))
    verify_complete_minute(path, enriched=True)


@pytest.mark.parametrize(
    "defect", ["missing", "duplicate", "reversed", "off_grid", "naive"]
)
def test_exact_utc_grid_is_still_required(tmp_path, defect):
    index = utc_grid().as_unit("ns")
    if defect == "missing":
        index = index.delete(17)
    elif defect == "duplicate":
        index = index.delete(17).insert(17, index[16])
    elif defect == "reversed":
        index = index[::-1]
    elif defect == "off_grid":
        index = index + pd.Timedelta(nanoseconds=1)
    else:
        index = index.tz_localize(None)
    path = minute_partition(tmp_path, index)
    with pytest.raises(ValueError, match="1440 exact UTC minute timestamps"):
        verify_complete_minute(path, enriched=False)


def test_missing_enrichment_is_not_validated_as_complete(tmp_path):
    path = minute_partition(tmp_path, utc_grid().as_unit("us"), bad_marker=True)
    with pytest.raises(ValueError, match="missing tape enrichment"):
        verify_complete_minute(path, enriched=True)
    verify_complete_minute(path, enriched=False)
