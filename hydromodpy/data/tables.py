"""The tables a user brings: a CSV as a spreadsheet or a logger writes it, or a Parquet file.

The separator and the encoding are found, never guessed on the values: the separator is the one
that makes the wanted columns appear. A number or a date that cannot be read, or that reads two
ways, is refused with its line, because a silent hole or a swapped month looks like data.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from hydromodpy.errors import DataError

# %% constants
TABLES = (".csv", ".parquet")
"""The suffixes of a table of series."""
SEPARATORS = (",", ";", "\t")
DECIMAL_COMMA = re.compile(r"[+-]?\d*,\d+(?:[eE][+-]?\d+)?")
THOUSANDS = re.compile(r"[+-]?[1-9]\d{0,2}(?:,\d{3})+")
SLASHED = re.compile(r"(\d{1,2})[/.\-](\d{1,2})[/.\-]\d{4}(?:\D.*)?")
"""A day and a month, in an order the text does not say, then a year."""
SHORT_YEAR = re.compile(r"\d{1,2}[/.\-]\d{1,2}[/.\-]\d{1,2}(?:\D.*)?")
MISSING_CODES = (-999.0, -9999.0, -99999.0)
"""Numbers that loggers and rasters write for a missing value."""
YYYYMMDD = (18000101, 22001231)
"""The numbers read as days written YYYYMMDD."""
MIN_UNIX_MS = 1e11
"""A larger number is milliseconds since 1970 (from March 1973 on)."""


# %% dates
def naive_utc(series):
    """Parse dates, convert a zone-aware stamp to UTC, drop the zone.

    Parameters
    ----------
    series : pandas.Series
        Dates to parse, a value that is no date becomes NaT.

    Returns
    -------
    pandas.Series
        Naive datetimes in UTC.
    """
    import pandas as pd

    return pd.to_datetime(series, errors="coerce", utc=True).dt.tz_localize(None)


def parse_datetime_column(series):
    """Parse a column of ISO strings, days written YYYYMMDD, or Unix milliseconds.

    Another number (a year, seconds, a spreadsheet day) has no certain reading: refused.

    Parameters
    ----------
    series : pandas.Series
        Date column of a table. A number of at least `MIN_UNIX_MS` is in ms since 1970.

    Returns
    -------
    pandas.Series
        Naive datetimes in UTC.

    Raises
    ------
    DataError
        When a number is neither a YYYYMMDD day nor Unix milliseconds.
    """
    import pandas as pd

    numbers = pd.to_numeric(series, errors="coerce").dropna()
    out = naive_utc(series)
    if numbers.empty:
        return out
    stamps = numbers >= MIN_UNIX_MS
    days = numbers[~stamps]
    read = pd.to_datetime(days.map("{:.0f}".format), format="%Y%m%d", errors="coerce")
    wrong = days[read.isna() | ~days.between(*YYYYMMDD) | (days % 1 != 0)]
    if not wrong.empty:
        raise DataError(
            f"{wrong.iloc[0]:.15g} in the date column is no date. Write the dates as YYYY-MM-DD",
            code="E201",
        )
    out.loc[days.index] = read
    out.loc[numbers[stamps].index] = pd.to_datetime(numbers[stamps], unit="ms")
    return out


# %% reading a table, line by line
def read_table(path: Path, wanted: Sequence[str], text: Sequence[str] = ()):
    """A CSV or a Parquet file as a frame, whose index is the line of each row.

    The empty lines and the ones that start with `#` at the top of a CSV are skipped. A file that is not UTF-8 is
    read in cp1252, the encoding of a spreadsheet on Windows.

    Parameters
    ----------
    path : Path
        File with one of the suffixes `TABLES`.
    wanted : Sequence[str]
        Columns the caller reads, which tell the separator.
    text : Sequence[str], optional
        Columns kept as they are written, such as the ids (`001` is a name).

    Returns
    -------
    frame : pandas.DataFrame
        The table. A wanted column it does not hold is left to the caller.
    decimal : str | None
        "," when the separator is not the comma, which leaves it to the decimals, else None.

    Raises
    ------
    DataError
        When the file is empty.
    """
    import pandas as pd

    if path.suffix.lower() == ".parquet":
        frame = pd.read_parquet(path)
        if any(name is not None for name in frame.index.names):  # the dates are often the index
            frame = frame.reset_index()
        for name in {*text} & {*frame.columns}:
            frame[name] = frame[name].astype("string").astype(object)
        frame.index = pd.RangeIndex(1, len(frame) + 1)
        return frame, None
    raw = path.read_bytes()
    try:
        raw.decode("utf-8")
        encoding = "utf-8"
    except UnicodeDecodeError:
        encoding = "cp1252"
    lines = raw.decode(encoding, errors="replace").lstrip("\ufeff").splitlines()
    if not any(line.strip() for line in lines):
        raise DataError(f"{path.name} is empty. Fix the path or the file", code="E201")
    skipped = next(
        (i for i, line in enumerate(lines) if line.strip() and not line.startswith("#")), 0
    )
    header = lines[skipped]
    held = {s: len({c.strip().strip('"') for c in header.split(s)} & {*wanted}) for s in SEPARATORS}
    separator = max(SEPARATORS, key=lambda s: (held[s], header.count(s)))
    frame = pd.read_csv(
        path,
        sep=separator,
        encoding=encoding,
        encoding_errors="replace",
        skiprows=skipped,
        dtype=dict.fromkeys(text, str),
        skip_blank_lines=False,
    )
    frame = frame.rename(columns=str.strip)
    frame.index = pd.RangeIndex(skipped + 2, skipped + 2 + len(frame))
    return frame.dropna(how="all"), None if separator == "," else ","


def _refuse(path: Path, line: object, what: str) -> DataError:
    """The refusal of one line of a table.

    Parameters
    ----------
    path : Path
        File read.
    line : object
        Line of the row, from the index of the frame.
    what : str
        What is wrong and what to do.

    Returns
    -------
    DataError
        Error to raise.
    """
    return DataError(f"{path.name}, line {line}: {what}", code="E201")


def read_numbers(column, path: Path, *, decimal: str | None = None, nodata: object = None):
    """The numbers of a column, NaN where it is empty or holds `nodata`.

    Parameters
    ----------
    column : pandas.Series
        Column of the table, from `data.tables.read_table`.
    path : Path
        File read, for the messages.
    decimal : str | None, optional
        Decimal mark, None to find it.
    nodata : object, optional
        Number or text of a missing value, None when none is declared.

    Returns
    -------
    pandas.Series
        Floats on the index of the column.

    Raises
    ------
    DataError
        When a text is no number, reads two ways, or a number is an undeclared missing code.
    """
    import pandas as pd

    if not pd.api.types.is_numeric_dtype(column):
        text = column.astype("string").str.strip()
        text = text.mask((text == "") | (text == str(nodata)))
        commas = text[text.str.contains(",", regex=False, na=False)]
        if decimal is None and len(commas):
            if commas.map(lambda t: THOUSANDS.fullmatch(t) is not None).all():
                raise _refuse(
                    path,
                    commas.index[0],
                    f"{commas.iloc[0]!r} reads as a decimal or as thousands. Set decimal",
                )
            decimal = ","
        if decimal == ",":
            text = text.map(
                lambda t: t.replace(",", ".") if DECIMAL_COMMA.fullmatch(t) else t,
                na_action="ignore",
            )
        numbers = pd.to_numeric(text, errors="coerce").astype(float)
        wrong = text[text.notna() & numbers.isna()]
        if len(wrong):
            raise _refuse(
                path,
                wrong.index[0],
                f"{wrong.iloc[0]!r} in {column.name!r} is no number. Fix it, or set nodata if it "
                "marks a missing value",
            )
        column = numbers.astype(float)
    if nodata is not None:
        code = pd.to_numeric(str(nodata), errors="coerce")
        return column.mask(column == code)
    codes = column[column.isin(MISSING_CODES)]
    if len(codes):
        raise _refuse(
            path,
            codes.index[0],
            f"{codes.iloc[0]:g} in {column.name!r} looks like a missing value. Set nodata = "
            f"{codes.iloc[0]:g}",
        )
    return column


def read_dates(column, path: Path, date_format: str | None = None):
    """The dates of a column, naive UTC.

    Read without a format: ISO dates, days written YYYYMMDD, Unix milliseconds, and `13/02/2016`
    when one row of the column says which of the two numbers is the day.

    Parameters
    ----------
    column : pandas.Series
        Column of the table, from `data.tables.read_table`.
    path : Path
        File read, for the messages.
    date_format : str | None, optional
        Format of the dates in the codes of `strptime`, such as `%d/%m/%Y`.

    Returns
    -------
    pandas.Series
        Naive datetimes on the index of the column.

    Raises
    ------
    DataError
        When a date is missing, cannot be read, or reads two ways.
    """
    import pandas as pd

    typed = pd.api.types.is_datetime64_any_dtype(column)
    if typed or (date_format is None and pd.api.types.is_numeric_dtype(column)):
        out = naive_utc(column) if typed else parse_datetime_column(column)
    else:
        text = column.astype("string").str.strip()
        parsed = text.map(lambda t: SLASHED.fullmatch(t), na_action="ignore").dropna()
        if date_format is not None:
            out = pd.to_datetime(text, format=date_format, errors="coerce", utc=True)
            out = out.dt.tz_localize(None)
        elif len(parsed):
            first = max(int(m[1]) for m in parsed)
            second = max(int(m[2]) for m in parsed)
            if first <= 12 and second <= 12:
                raise _refuse(
                    path,
                    parsed.index[0],
                    f"{text[parsed.index[0]]!r} reads as day/month or month/day. Set date_format, "
                    'such as "%d/%m/%Y"',
                )
            day_first = first > 12
            out = pd.to_datetime(
                text, format="mixed", dayfirst=day_first, errors="coerce", utc=True
            ).dt.tz_localize(None)
            swapped = [i for i, m in parsed.items() if int(m[2] if day_first else m[1]) > 12]
            out.loc[swapped] = pd.NaT  # pandas would swap back the one row that does not fit
        elif text.map(lambda t: SHORT_YEAR.fullmatch(t) is not None, na_action="ignore").any():
            raise _refuse(
                path,
                text.index[0],
                f'{text.iloc[0]!r} has a year of two digits. Set date_format, such as "%d/%m/%y"',
            )
        else:
            numeric = pd.to_numeric(text, errors="coerce").notna().any()
            out = (
                parse_datetime_column(text)
                if numeric
                else pd.to_datetime(
                    text, format="ISO8601", errors="coerce", utc=True
                ).dt.tz_localize(None)
            )
    wrong = column[out.isna()]
    if len(wrong):
        said = f"{wrong.iloc[0]!r} is no date" + (
            f" of format {date_format}" if date_format else ""
        )
        raise _refuse(path, wrong.index[0], f"{said}. Write YYYY-MM-DD, or set date_format")
    return out


def refuse_mixed_series(frame, date_column: str, value_column: str, id_column: str, path: Path):
    """Refuse a table that is read as one series and holds several.

    Its column `id_column` has several values, or its dates repeat and another column tells the
    repeated rows apart.

    Parameters
    ----------
    frame : pandas.DataFrame
        The table, from `data.tables.read_table`.
    date_column : str
        Name of the date column.
    value_column : str
        Name of the value column.
    id_column : str
        Name of the column of the station ids.
    path : Path
        File read, for the messages.

    Raises
    ------
    DataError
        When the table holds several series.
    """
    import pandas as pd

    names = [id_column] if id_column in frame and frame[id_column].nunique() > 1 else []
    if not names and frame[date_column].duplicated().any():
        names = [
            name
            for name in frame.columns
            if name not in (date_column, value_column)
            and not pd.api.types.is_float_dtype(frame[name])
            and frame[name].nunique() > 1
            and not frame.duplicated([date_column, name]).any()
        ]
    if names:
        raise DataError(
            f"{path.name} holds several series, told apart by its column {names[0]!r}. Set "
            f"station_column = {names[0]!r} if they are stations, else keep one series per file",
            code="E201",
        )
