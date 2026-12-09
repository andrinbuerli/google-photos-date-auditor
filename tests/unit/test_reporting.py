import re

from google_photos_date_auditor.models import MISMATCH_CATEGORIES, Category
from google_photos_date_auditor.reporting import Summary


def test_mismatch_rows_add_up_to_the_mismatch_total() -> None:
    summary = Summary(mode="DRY RUN", command="scan")
    summary.add_categories(
        {
            Category.MATCH.value: 10,
            Category.DATE_MISMATCH.value: 1077,
            Category.TIME_MISMATCH.value: 17,
            Category.DATE_AND_TIME_MISMATCH.value: 3,
            Category.LOW_CONFIDENCE.value: 179,
            Category.UNRECOGNIZED_FILENAME.value: 5,
        }
    )
    text = summary.format_text()
    match = re.search(r"^Mismatches\s+(\d+)$", text, re.M)
    assert match is not None
    total = int(match.group(1))
    rows = {name: int(n) for name, n in re.findall(r"^  ([A-Z_]+)\s+(\d+)$", text, re.M)}
    assert total == 1276
    assert set(rows) == {c.value for c in MISMATCH_CATEGORIES}
    assert sum(rows.values()) == total
    assert "Low-confidence results" not in text
