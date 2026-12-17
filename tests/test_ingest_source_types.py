"""The shared source_type enum must load every value Records can store."""

from townlight_core.ingest.models import DataSource, SourceType


def test_source_type_values() -> None:
    assert [m.value for m in SourceType] == [
        "manual_drop",
        "file_system",
        "rest_api",
        "odbc",
        "sharepoint",
        "m365_mail",
    ]


def test_data_source_column_loads_m365_values() -> None:
    # A row written by Records with a Microsoft 365 source must load through
    # Core's model (ingest_file calls session.get(DataSource, ...)).
    column_type = DataSource.__table__.c.source_type.type
    for value in ("sharepoint", "m365_mail"):
        assert column_type._object_value_for_elem(value).value == value
