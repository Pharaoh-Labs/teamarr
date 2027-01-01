"""Stream name normalization for matching.

Cleans up heterogeneous, poorly-formatted stream names before matching:
- Fixes mojibake (double-encoded UTF-8)
- Strips provider prefixes (ESPN+, DAZN, etc.)
- Applies city translations (München → Munich)
- Masks datetime patterns for separator detection
- Extracts date/time hints for validation
"""

import logging
import re
from dataclasses import dataclass
from datetime import date, time

from teamarr.utilities.constants import (
    BROADCAST_NETWORKS,
    LIVE_STATUS_PREFIXES,
    PROVIDER_PREFIXES,
)
from teamarr.utilities.fuzzy_match import translate_cities

logger = logging.getLogger(__name__)


@dataclass
class NormalizedStream:
    """Result of stream normalization with extracted metadata."""

    original: str
    normalized: str

    # Extracted metadata (may be None)
    extracted_date: date | None = None
    # Whether the date's format is verified (#474): True for built-in
    # extraction and for custom regex with declared (month/day/year groups)
    # or learned formats; False when the date came from blind per-string
    # format guessing. Unverified dates rank candidates instead of gating them.
    extracted_date_trusted: bool = True
    # The numbers of a slash-written date as the name writes them, first,
    # second and the year when there is one (#1429). None when the date was
    # written any other way. `slash_dates_are_day_first` reads these across a
    # source to decide which of the two is the day.
    slash_date: tuple[int, int, int | None] | None = None
    extracted_time: time | None = None
    extracted_tz: str | None = None  # IANA timezone (e.g., 'America/New_York')
    league_hint: str | None = None
    provider_prefix: str | None = None


# =============================================================================
# MOJIBAKE DETECTION AND FIXING
# =============================================================================

# Common mojibake patterns (double-encoded UTF-8)
MOJIBAKE_PATTERNS = [
    # German umlauts
    (r"Ã¼", "ü"),
    (r"Ã¶", "ö"),
    (r"Ã¤", "ä"),
    (r"Ãœ", "Ü"),
    (r"Ã–", "Ö"),
    (r"Ã„", "Ä"),
    (r"ÃŸ", "ß"),
    # Spanish/Portuguese
    (r"Ã±", "ñ"),
    (r"Ã©", "é"),
    (r"Ã¡", "á"),
    (r"Ã­", "í"),
    (r"Ã³", "ó"),
    (r"Ãº", "ú"),
    (r"Ã§", "ç"),
    # French
    (r"Ã¨", "è"),
    (r"Ãª", "ê"),
    (r"Ã«", "ë"),
    (r"Ã®", "î"),
    (r"Ã¯", "i"),
    (r"Ã´", "o"),
    (r"Ã¹", "u"),
    (r"Ã»", "u"),
]


def try_fix_double_encoded(text: str) -> str:
    """Attempt to repair double-encoded UTF-8 text via a latin-1/utf-8 round trip.

    Mojibake like "MÃ¼nchen" (for "München") typically happens when UTF-8
    bytes get mis-decoded as latin-1 somewhere upstream (latin-1 is a
    lossless 1:1 byte<->codepoint mapping, so no information is lost -- it
    can be reversed). Reversing it means re-encoding the broken text back to
    latin-1 bytes, then decoding those bytes as UTF-8.

    This is intentionally conservative and safe to call on arbitrary,
    possibly-already-correct text: if the round trip raises (the text wasn't
    actually latin-1-of-utf8, e.g. legitimate "SÃO PAULO FC") or produces a
    U+FFFD replacement character (a silently swallowed decode error), the
    original text is returned unchanged rather than mangled. It is also
    idempotent -- re-running it on already-correct text is a no-op, since
    re-encoding proper unicode text as latin-1 generally fails or decoding
    the result as UTF-8 does.

    Args:
        text: Potentially double-encoded text

    Returns:
        The repaired text, or the original text unchanged if the round trip
        wasn't safely reversible.
    """
    if not text:
        return text

    try:
        candidate = text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text

    if "�" in candidate:
        return text

    return candidate


def fix_mojibake(text: str) -> str:
    """Fix mojibake (double-encoded UTF-8) in text.

    Tries the generic, guarded latin-1/utf-8 round trip first
    (``try_fix_double_encoded``), which covers any double-encoded script
    (Nordic, Polish, etc.), not just the hard-coded patterns below. Falls
    back to the hard-coded MOJIBAKE_PATTERNS replacements when the generic
    round trip doesn't change anything, to preserve any prior behavior it
    doesn't cover.

    Args:
        text: Potentially mojibake'd text

    Returns:
        Fixed text with proper unicode characters
    """
    if not text:
        return text

    result = try_fix_double_encoded(text)
    if result == text:
        for pattern, replacement in MOJIBAKE_PATTERNS:
            result = result.replace(pattern, replacement)

    if result != text:
        logger.debug("[MOJIBAKE] Fixed: '%s' -> '%s'", text[:40], result[:40])

    return result


# =============================================================================
# PROVIDER PREFIX STRIPPING
# =============================================================================


# Video-quality tags (#651). A bracketed tag is quality metadata wherever it
# sits — "[1080p] NCAAF 16: Robert Morris at Wagner", "... at Wagner 12pm [1080p]",
# "(4K)" — and a bare resolution token (1080p/1080i/720p/2160p/480p) is never a
# word in a team name: 0 hits across 8,730 corpus team strings, and the [pi]
# suffix excludes 49ers, 76ers, U20, Daytona 500. Bare HD/SD/FHD/UHD/4K are
# only stripped at the ends of a team name (`_clean_team_name`), because "SD"
# mid-string is not safely quality.
#
# Stripped from the WHOLE stream name before prefix handling: a leading tag
# used to block the league-hint/channel-number prefix strips, so team1 came
# out as "[1080p] NCAAF 16: Robert Morris"; a trailing one rode into team2 as
# "Wagner [1080p]", which scores 60 on the nose against "Wagner Seahawks" and,
# worse, "1080p" is a discriminating residual for the fixture gate — so one
# tagged source matched 0/30 while its untagged twin matched 21/30.
QUALITY_TOKEN = r"(?:\d{3,4}[pi]|4k|uhd|fhd|hd|sd)"
_BRACKETED_QUALITY_RE = re.compile(rf"\s*[\(\[]\s*{QUALITY_TOKEN}\s*[\)\]]", re.IGNORECASE)
_BARE_RESOLUTION_RE = re.compile(r"\s*\b\d{3,4}[pi]\b", re.IGNORECASE)


def strip_quality_tags(text: str) -> str:
    """Remove bracketed quality tags and bare resolution tokens anywhere (#651)."""
    if not text:
        return text
    stripped = _BRACKETED_QUALITY_RE.sub(" ", text)
    stripped = _BARE_RESOLUTION_RE.sub(" ", stripped)
    if stripped == text:
        return text
    # A tag that sat in its own pipe segment ("... at Wagner | 1080p") leaves
    # the separator dangling; drop empty segments so the pipe logic downstream
    # sees the same shape as the untagged twin.
    stripped = re.sub(r"\s*\|(?=\s*(?:\||$))", " ", stripped)
    stripped = re.sub(r"^\s*\|\s*", "", stripped)
    return " ".join(stripped.split())


# UK guide subtitles put a clock after the fixture ("England v Spain:
# Kick-off 7.45pm"). The colon otherwise wins separator selection and the
# dot-time is misread as a partial team name. Require a trailing clock so a
# genuine team/show name containing "Kick-off" remains intact (#876).
_KICKOFF_SUFFIX_RE = re.compile(
    r"\s*(?:[:.]|[-–—]|\()\s*kick[\s-]?off\s+"
    r"(?:\d{1,2}[.:]\d{2}\s*(?:[ap]\.?m\.?)?|\d{1,2}\s*[ap]\.?m\.?)"
    r"(?:\s*(?:BST|GMT|UTC))?\s*\)?\s*$",
    re.IGNORECASE,
)


def strip_kickoff_suffix(text: str) -> str:
    """Drop a trailing UK guide kick-off clock before matchup parsing (#876)."""
    return _KICKOFF_SUFFIX_RE.sub("", text) if text else text


def strip_provider_prefix(text: str) -> tuple[str, str | None]:
    """Remove provider prefix from stream name.

    Args:
        text: Stream name potentially with provider prefix

    Returns:
        Tuple of (cleaned text, removed prefix or None)
    """
    if not text:
        return text, None

    text_lower = text.lower()

    for prefix in PROVIDER_PREFIXES:
        if text_lower.startswith(prefix.lower()):
            return text[len(prefix) :].strip(), prefix.strip()

    return text, None


# Leading live-status token + any immediate separator noise (": ", " - ", "| ").
# The token requires a trailing word boundary (so a name merely starting with the
# letters is safe); the trailing class stops before a real team name, so a matchup
# separator further along ("DIRECTO España - Inglaterra") is left untouched.
_LIVE_STATUS_RE = re.compile(
    r"^(?:" + "|".join(re.escape(p) for p in LIVE_STATUS_PREFIXES) + r")\b[\s:|–—-]*",
    re.IGNORECASE,
)


def strip_live_status_prefix(text: str) -> tuple[str, str | None]:
    """Remove a leading live-broadcast status word from a stream name.

    "DIRECTO España - Inglaterra" -> ("España - Inglaterra", "DIRECTO")
    "Real Madrid - Barcelona"     -> ("Real Madrid - Barcelona", None)

    Args:
        text: Stream name potentially prefixed with a live-status word.

    Returns:
        Tuple of (cleaned text, removed token or None).
    """
    if not text:
        return text, None

    match = _LIVE_STATUS_RE.match(text)
    if not match:
        return text, None

    removed = text[: match.end()].strip()
    return text[match.end() :].strip(), removed


# =============================================================================
# CITY TRANSLATIONS
# =============================================================================


def apply_city_translations(text: str) -> str:
    """Apply city name translations.

    First normalizes with unidecode (München → Munchen),
    then applies manual translations (munchen → munich).

    Delegates to fuzzy_match.translate_cities, which normalize_text also runs
    on provider team names — a stream-only copy of this logic made native
    spellings the provider itself uses unmatchable (#797).

    Args:
        text: Text containing city names

    Returns:
        Text with city names translated to English
    """
    if not text:
        return text
    return translate_cities(text)


# =============================================================================
# DATETIME EXTRACTION AND MASKING
# =============================================================================

# Date patterns to extract and mask
_MONTHS = r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
# Abbrev or full month name, \b-anchored. Avoids the old `(Jan|...)[a-z]*`
# which let "Mar" swallow "Marauders" -> mis-read as "Mar 30".
_MONTH_NAMES = (
    r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
)
# The two numeric shapes whose order a stream name does not state (#1429):
# "2/1" is 1 February for a North American provider and 2 January for most
# others. Named so the extraction can tell which pattern a date came from.
_NUMERIC_DATE_WITH_YEAR = r"\b(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})\b"
_NUMERIC_DATE_NO_YEAR = r"\b(\d{1,2})[/\-](\d{1,2})\b"

DATE_PATTERNS = [
    # ISO format: 2026-01-09 (YYYY-MM-DD) - must be before MM/DD/YYYY pattern
    (r"\b(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})\b", "DATE_MASK_ISO"),
    # 12/31/25, 12/31/2025 (MM/DD/YY or MM/DD/YYYY)
    (_NUMERIC_DATE_WITH_YEAR, "DATE_MASK"),
    # 30 @ Jun - reversed day-@-month tail (some MiLB feeds). Masking removes the
    # stray "@" so it can't beat " at " as the matchup separator. Month NAME
    # required so real matchups ("LAL @ BOS") are untouched. The month must
    # NOT be followed by its own day number ("Court 12 @ Sep 01 11:00AM"):
    # there the number before "@" is a court/race/game number and the real
    # date is "Sep 01" (#689) — a following time ("Jun 06:30", "Jun 7 PM")
    # is not a day number.
    (
        rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s*@\s*(?:{_MONTH_NAMES})\b"
        rf"(?!\s+\d{{1,2}}(?:st|nd|rd|th)?\b(?!:|\s*[AaPp][Mm]\b))",
        "DATE_MASK",
    ),
    # 11.28 10:30 AM, 11.28 12:00PM, 03.10 /4PM (MM.DD written with a dot, #1313).
    # A dotted pair is a date only when a time follows it: on its own "5.1" is
    # an audio layout and "2.1" an over-the-air channel. Measured on a week of
    # one install's matches: 763 stream/event pairs carried this shape, 741 on
    # the stated day and 20 two or more days off, all 20 wrong games (a youth
    # game on an NHL fixture eleven days earlier, the same schools a month
    # away) that the date gate could not refuse because no date was read.
    # One digit either side ("5.1 8:00 PM") is left alone even with a time
    # after it: every audio layout and channel number has that form, and no
    # stream was seen writing a date that way (1,534 names, all two-digit).
    # Before the slash form below, which would take a stray "1/2" first.
    (
        r"\b(?!\d\.\d(?!\d))(0?[1-9]|1[0-2])\.(0?[1-9]|[12]\d|3[01])"
        r"(?=\s*/?\s*\d{1,2}(?::\d{2})?\s*[AaPp][Mm]\b|\s+\d{1,2}:\d{2}\b)",
        "DATE_MASK_NO_YEAR",
    ),
    # 1/17, 12/31 (MM/DD without year) - infer year based on proximity to today
    # Must come after MM/DD/YYYY to avoid partial matches
    (_NUMERIC_DATE_NO_YEAR, "DATE_MASK_NO_YEAR"),
    # A camera tag is not part of the date: "CAM 01 NOV 21 01:30PM" (#1264).
    # Recognize that shape before the day-first rule can consume "01 NOV".
    (
        rf"\bCAM\s*\d+\s+(?P<cam_date>(?:{_MONTH_NAMES})\s+"
        rf"(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?\b)(?!:|\s*[AaPp][Mm]\b)",
        "DATE_MASK",
    ),
    # 31 Dec, 31 December - check this BEFORE "Dec 31" to prefer "14 Jan" over "Jan 11".
    (rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:{_MONTH_NAMES})\b", "DATE_MASK"),
    # Dec 31, December 31 - use negative lookahead (?!:) to avoid matching "Jan 11:45pm"
    (rf"\b(?:{_MONTH_NAMES})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?!:)\b", "DATE_MASK"),
]

# Time patterns to extract and mask (with optional TZ suffix)
# TZ pattern captures timezone abbreviations - comprehensive list for sports broadcasting
# Grouped by region for maintainability
_TZ_ABBREVS = (
    r"E[SD]?T|P[SD]?T|C[SD]?T|M[SD]?T"  # US/Canada main zones
    r"|AK[SD]?T|H[AS]T|A[SD]T|N[SD]?T"  # Alaska, Hawaii, Atlantic, Newfoundland
    r"|GMT|UTC|Z"  # Universal
    r"|BST|WET|WEST|IST|CET|CEST|MET|MEST|EET|EEST|MSK"  # Europe
    r"|AE[SD]T|AC[SD]T|AW[SD]?T|AET|ACT|AWT"  # Australia
    r"|JST|KST|HKT|SGT|MYT|GST"  # Asia
    r"|BRT|BRST|ART"  # South America
    r"|NZ[SD]?T|NZT"  # New Zealand
    r"|SAST"  # Africa
)
TIME_PATTERNS = [
    # 7:00 PM ET, 7:00PM EST, 19:00 GMT - time with optional TZ
    (rf"\b(\d{{1,2}}):(\d{{2}})(?::(\d{{2}}))?\s*(AM|PM|am|pm)?\s*({_TZ_ABBREVS})?\b", "TIME_MASK"),
    # 7PM ET, 7 PM EST
    (rf"\b(\d{{1,2}})\s*(AM|PM|am|pm)\s*({_TZ_ABBREVS})?\b", "TIME_MASK"),
]

# Standalone TZ pattern (after time has been masked, e.g., "@ ET" at end)
# \b guards the abbreviation: without it "Gomez", "Budapest" and "Stuttgart"
# lost their Z/EST/ART tails as a phantom timezone (#283).
TZ_STANDALONE_PATTERN = rf"\s*@?\s*\b({_TZ_ABBREVS})\s*$"

# Catchup/timeshift metadata some providers append to stream names (#495):
#   "Dodgers x Yankees start:2026-07-19 17:35:00 stop:2026-07-20 00:48:20"
# The start timestamp doubles as the stream's date/time, but the WHOLE tail has
# to go before separator/team detection: generic masking replaces only the
# first date+time, so the stop timestamp would survive and corrupt team
# extraction ("Yankees start:" reads as a show-name prefix, leaving
# team2="stop:2026-07-20 00:48:20").
CATCHUP_START_PATTERN = re.compile(
    r"\bstart\s*[:=]\s*(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})(?::\d{2})?",
    re.IGNORECASE,
)
# Stop timestamp may be truncated by provider name-length limits ("stop:20"),
# so accept any digit-led date/time fragment after the label.
CATCHUP_STOP_PATTERN = re.compile(
    r"\bstop\s*[:=]\s*\d[\d/\-]*(?:[ T]\d{1,2}(?::\d{2}){0,2})?",
    re.IGNORECASE,
)

# Map timezone abbreviations to IANA timezone names
TZ_ABBREVIATION_MAP = {
    # === North America ===
    # US/Canada Eastern
    "ET": "America/New_York",
    "EST": "America/New_York",
    "EDT": "America/New_York",
    # US/Canada Central
    "CT": "America/Chicago",
    "CST": "America/Chicago",
    "CDT": "America/Chicago",
    # US/Canada Mountain
    "MT": "America/Denver",
    "MST": "America/Denver",
    "MDT": "America/Denver",
    # US/Canada Pacific
    "PT": "America/Los_Angeles",
    "PST": "America/Los_Angeles",
    "PDT": "America/Los_Angeles",
    # Alaska
    "AKT": "America/Anchorage",
    "AKST": "America/Anchorage",
    "AKDT": "America/Anchorage",
    # Hawaii
    "HST": "Pacific/Honolulu",
    "HAT": "Pacific/Honolulu",
    # Atlantic (Canada)
    "AT": "America/Halifax",
    "AST": "America/Halifax",
    "ADT": "America/Halifax",
    # Newfoundland
    "NT": "America/St_Johns",
    "NST": "America/St_Johns",
    "NDT": "America/St_Johns",
    # === UTC/GMT ===
    "UTC": "UTC",
    "GMT": "UTC",
    "Z": "UTC",
    # === Europe ===
    # UK/Ireland
    "BST": "Europe/London",
    "WET": "Europe/London",
    "WEST": "Europe/London",
    "IST": "Europe/Dublin",  # Irish Standard Time (also India, context needed)
    # Central European
    "CET": "Europe/Paris",
    "CEST": "Europe/Paris",
    "MET": "Europe/Paris",
    "MEST": "Europe/Paris",
    # Eastern European
    "EET": "Europe/Athens",
    "EEST": "Europe/Athens",
    # Moscow
    "MSK": "Europe/Moscow",
    # === Australia ===
    # Eastern Australia
    "AET": "Australia/Sydney",
    "AEST": "Australia/Sydney",
    "AEDT": "Australia/Sydney",
    # Central Australia
    "ACT": "Australia/Adelaide",
    "ACST": "Australia/Adelaide",
    "ACDT": "Australia/Adelaide",
    # Western Australia
    "AWT": "Australia/Perth",
    "AWST": "Australia/Perth",
    # === Asia ===
    # Japan
    "JST": "Asia/Tokyo",
    # Korea
    "KST": "Asia/Seoul",
    # China
    "CST_CN": "Asia/Shanghai",  # Differentiate from US Central
    "HKT": "Asia/Hong_Kong",
    # Singapore/Malaysia
    "SGT": "Asia/Singapore",
    "MYT": "Asia/Kuala_Lumpur",
    # India
    "IST_IN": "Asia/Kolkata",  # Differentiate from Irish
    # Middle East
    "GST": "Asia/Dubai",  # Gulf Standard Time
    # === South America ===
    # Brazil
    "BRT": "America/Sao_Paulo",
    "BRST": "America/Sao_Paulo",
    # Argentina
    "ART": "America/Buenos_Aires",
    # === New Zealand ===
    "NZT": "Pacific/Auckland",
    "NZST": "Pacific/Auckland",
    "NZDT": "Pacific/Auckland",
    # === South Africa ===
    "SAST": "Africa/Johannesburg",
}


def is_datetime_tail(text: str) -> bool:
    """True when `text` carries no team/venue material — only date/time (#787).

    Separator selection uses this to reject an ``@ <date>`` tail as a matchup
    separator: ``"Court 8 @ Sep 10 10:00AM ET"`` has no second team, so the
    ``@`` must not win the separator scan and hand a show title to the
    single-team matcher as junk. Accepts both raw datetime atoms and their
    DATE_MASK/TIME_MASK placeholders — ``extract_and_mask_datetime`` masks
    only the first date+time, so a second timestamp can still be raw here.
    Anything that survives (a venue like "London", a team word) makes the
    tail real matchup material and the separator stays valid.
    """
    if not text or not text.strip():
        # Empty right side: no second team there either — treat like a
        # datetime tail so a dangling separator is never "accepted".
        return True
    result = text.replace("—", " ").replace("–", " ")
    result = re.sub(r"\b(?:DATE|TIME)_MASK\b", " ", result, flags=re.IGNORECASE)
    for pattern, _mask in DATE_PATTERNS:
        result = re.sub(pattern, " ", result, flags=re.IGNORECASE)
    for pattern, _mask in TIME_PATTERNS:
        result = re.sub(pattern, " ", result, flags=re.IGNORECASE)
    result = re.sub(rf"\b(?:{_TZ_ABBREVS})\b", " ", result, flags=re.IGNORECASE)
    # Team/venue material is any surviving alphanumeric content; leftover
    # punctuation/brackets around a masked timestamp are not.
    return not re.search(r"[a-z0-9]", result, flags=re.IGNORECASE)


def extract_and_mask_datetime(
    text: str, day_first: bool = False
) -> tuple[str, date | None, time | None, str | None]:
    """Extract date/time/timezone from stream name and mask for separator detection.

    Masking prevents date components like "12/31" from being mistaken
    for score patterns or other separators.

    Args:
        text: Stream name
        day_first: Read a slash-written date as day/month (#1429)

    Returns:
        Tuple of (masked text, extracted date, extracted time, extracted tz as IANA name)
    """
    return _extract_datetime(text, day_first)[:4]


def _extract_datetime(
    text: str, day_first: bool = False
) -> tuple[str, date | None, time | None, str | None, tuple[int, int, int | None] | None]:
    """`extract_and_mask_datetime`, plus the raw numbers of a slash-written date."""
    if not text:
        return text, None, None, None, None

    result = text

    # Normalize em dashes (—) and en dashes (–) to spaces for pattern matching
    result = result.replace("\u2014", " ").replace("\u2013", " ")

    extracted_date = None
    extracted_time = None
    extracted_tz = None
    slash_date = None

    # Catchup metadata (#495): take date/time from the start timestamp, then
    # strip both start and stop labels entirely.
    catchup_match = CATCHUP_START_PATTERN.search(result)
    if catchup_match:
        try:
            year, month, day, hour, minute = (int(g) for g in catchup_match.groups())
            extracted_date = date(year, month, day)
            extracted_time = time(hour, minute)
        except ValueError:
            pass
        result = CATCHUP_START_PATTERN.sub(" ", result)
    result = CATCHUP_STOP_PATTERN.sub(" ", result)

    # Extract and mask dates
    for pattern, mask in DATE_PATTERNS:
        match = re.search(pattern, result, re.IGNORECASE)
        if match:
            is_iso = mask == "DATE_MASK_ISO"
            no_year = mask == "DATE_MASK_NO_YEAR"
            if extracted_date is None:
                slash_date = _slash_date_numbers(pattern, match)
                extracted_date = _parse_date_match(
                    match,
                    is_iso=is_iso,
                    no_year=no_year,
                    day_first=day_first and slash_date is not None,
                )
            result = re.sub(pattern, " DATE_MASK ", result, count=1, flags=re.IGNORECASE)
            break

    # Extract and mask times (with optional TZ)
    for pattern, mask in TIME_PATTERNS:
        match = re.search(pattern, result, re.IGNORECASE)
        if match:
            parsed_time, parsed_tz = _parse_time_match(match)
            if extracted_time is None:
                extracted_time = parsed_time
            extracted_tz = extracted_tz or parsed_tz
            result = re.sub(pattern, f" {mask} ", result, count=1, flags=re.IGNORECASE)
            break

    # If no TZ from time, check for standalone TZ (e.g., "@ ET" at end)
    if not extracted_tz:
        tz_match = re.search(TZ_STANDALONE_PATTERN, result, re.IGNORECASE)
        if tz_match:
            tz_abbrev = tz_match.group(1).upper()
            extracted_tz = TZ_ABBREVIATION_MAP.get(tz_abbrev)
            # Remove the standalone TZ from result
            result = re.sub(TZ_STANDALONE_PATTERN, "", result, flags=re.IGNORECASE)

    # Clean up multiple spaces
    result = " ".join(result.split())

    return result, extracted_date, extracted_time, extracted_tz, slash_date


def _slash_date_numbers(pattern: str, match: re.Match) -> tuple[int, int, int | None] | None:
    """The numbers of a date written with slashes, in the order written (#1429).

    Only the slash form: the same patterns also take "2-1", which is a score
    far more often than a date, and no provider was seen writing a day-first
    date with dashes.
    """
    if pattern not in (_NUMERIC_DATE_WITH_YEAR, _NUMERIC_DATE_NO_YEAR) or "-" in match.group(0):
        return None
    year = int(match.group(3)) if pattern == _NUMERIC_DATE_WITH_YEAR else None
    return int(match.group(1)), int(match.group(2)), year


def _parse_date_match(
    match: re.Match, is_iso: bool = False, no_year: bool = False, day_first: bool = False
) -> date | None:
    """Parse a date from regex match.

    Args:
        match: Regex match object
        is_iso: True if pattern matched ISO format (YYYY-MM-DD)
        no_year: True if pattern matched MM/DD without year (infer year)
        day_first: True when the source writes its slash dates day/month
            (#1429). The source has one order: a date that is impossible in
            it is not read the other way.
    """
    try:
        groups = match.groups()
        text = match.groupdict().get("cam_date") or match.group(0)

        # Check if it's a month name pattern
        month_names = {
            "jan": 1,
            "feb": 2,
            "mar": 3,
            "apr": 4,
            "may": 5,
            "jun": 6,
            "jul": 7,
            "aug": 8,
            "sep": 9,
            "oct": 10,
            "nov": 11,
            "dec": 12,
        }

        for month_abbr, month_num in month_names.items():
            if month_abbr in text.lower():
                # Extract day number
                day_match = re.search(r"(\d{1,2})", text)
                if day_match:
                    day = int(day_match.group(1))
                    return _infer_year_for_date(month_num, day)
                return None

        # MM/DD without year - infer year based on proximity to today
        if no_year and len(groups) >= 2:
            month = int(groups[0])
            day = int(groups[1])
            if day_first:
                month, day = day, month
            return _infer_year_for_date(month, day)

        # Numeric date patterns with year
        if len(groups) >= 3:
            if is_iso:
                # ISO format: YYYY-MM-DD
                year = int(groups[0])
                month = int(groups[1])
                day = int(groups[2])
            else:
                # US format: MM/DD/YY or MM/DD/YYYY
                month = int(groups[0])
                day = int(groups[1])
                year = int(groups[2])
                if day_first:
                    month, day = day, month

                # Handle 2-digit year
                if year < 100:
                    year += 2000 if year < 50 else 1900

            return date(year, month, day)

    except (ValueError, IndexError, TypeError):
        pass

    return None


def _infer_year_for_date(month: int, day: int, today: date | None = None) -> date | None:
    """Infer the year for a MM/DD date based on proximity to today.

    For sports streams, prefer dates in the near future over past.
    If the date in current year is more than 6 months ago, assume next year.
    `today` overrides the reference date; production leaves it None.
    """
    from datetime import datetime

    if today is None:
        today = datetime.now().date()
    current_year = today.year

    try:
        # Try current year first
        candidate = date(current_year, month, day)

        # If more than 6 months in the past, try next year
        days_ago = (today - candidate).days
        if days_ago > 180:
            candidate = date(current_year + 1, month, day)
        # If more than 6 months in the future, try previous year
        elif days_ago < -180:
            candidate = date(current_year - 1, month, day)

        return candidate
    except ValueError:
        # Invalid date (e.g., Feb 30)
        return None


def _parse_time_match(match: re.Match) -> tuple[time | None, str | None]:
    """Parse a time and optional timezone from regex match.

    Returns:
        Tuple of (time, tz_iana_name)
    """
    try:
        groups = match.groups()

        hour = int(groups[0])

        # Check for minutes
        minute = 0
        if len(groups) > 1 and groups[1] and groups[1].isdigit():
            minute = int(groups[1])

        # Check for AM/PM and TZ
        am_pm = None
        tz_abbrev = None
        for g in groups:
            if not g:
                continue
            g_upper = g.upper()
            if g_upper in ("AM", "PM"):
                am_pm = g_upper
            elif g_upper in TZ_ABBREVIATION_MAP:
                tz_abbrev = g_upper

        # Convert to 24-hour
        if am_pm == "PM" and hour < 12:
            hour += 12
        elif am_pm == "AM" and hour == 12:
            hour = 0

        # Convert TZ abbreviation to IANA name
        tz_iana = TZ_ABBREVIATION_MAP.get(tz_abbrev) if tz_abbrev else None

        return time(hour, minute), tz_iana

    except (ValueError, IndexError, TypeError):
        pass

    return None, None


# =============================================================================
# MAIN NORMALIZATION PIPELINE
# =============================================================================


_LANGUAGE_PREFIX = re.compile(r"\ben\s+espa[ñn]ol\s*[-–:]\s*", re.IGNORECASE)


# Cheap test for a name that could carry a slash-written date at all.
_SLASH_PAIR = re.compile(r"\d/\d")

# A stream's date is evidence of the order only this close to today. The span
# (21 days) is shorter than the least distance between a date and its swapped
# reading (27 days: 2 March and 3 February), so one written date can sit in
# the window under one order only.
_DAY_FIRST_DAYS_BACK = 7
_DAY_FIRST_DAYS_AHEAD = 14


def slash_date_order(stream_names, today: date | None = None) -> bool | None:
    """What a source's stream names say about its slash dates (#1429).

    True = day/month, False = month/day, None = the names do not say.

    A name does not say which of "2/1" is the day, but a source writes every
    date the same way and its streams are for the days around today. Each
    distinct slash date the source's names carry is read both ways; a date
    that falls between a week back and two weeks ahead under one order, and
    not under the other, is a vote for that order. No day above 12 is needed:
    on 1 January a day-first source shows 2/1 and 3/1, which month-first are
    1 February and 1 March.

    One vote for month-first settles it: False. Day-first needs two dates
    voting for it, or one that cannot be a month-first date at all (21/12),
    and nothing voting against. Everything else is None: one ambiguous date,
    dates far from today, a date that reads the same both ways, no slash
    dates. "24/7" is never a date. The caller decides what None means; the
    matcher keeps the order the source last showed.

    `today` overrides the reference date; production leaves it None.
    """
    from datetime import datetime

    samples: set[tuple[int, int, int | None]] = set()
    for name in stream_names:
        if not isinstance(name, str) or not _SLASH_PAIR.search(name):
            continue
        numbers = normalize_stream(name).slash_date
        if numbers and numbers[0] != numbers[1] and numbers[:2] != (24, 7):
            samples.add(numbers)
    if not samples:
        return None

    if today is None:
        today = datetime.now().date()

    def near_today(month: int, day: int, year: int | None) -> bool:
        if year is None:
            parsed = _infer_year_for_date(month, day, today)
        else:
            if year < 100:
                year += 2000 if year < 50 else 1900
            try:
                parsed = date(year, month, day)
            except ValueError:
                parsed = None
        if parsed is None:
            return False
        return -_DAY_FIRST_DAYS_BACK <= (parsed - today).days <= _DAY_FIRST_DAYS_AHEAD

    day_votes = 0
    proven = False
    for first, second, year in samples:
        as_day_first = near_today(second, first, year)
        as_month_first = near_today(first, second, year)
        if as_month_first and not as_day_first:
            return False
        if as_day_first and not as_month_first:
            day_votes += 1
            proven = proven or first > 12
    return True if day_votes >= 2 or proven else None


def slash_dates_are_day_first(stream_names, today: date | None = None) -> bool:
    """True when the names alone show the source writes day/month (#1429)."""
    return slash_date_order(stream_names, today) is True


def normalize_stream(stream_name: str, day_first: bool = False) -> NormalizedStream:
    """Full normalization pipeline for stream names.

    Applies all normalization steps in order:
    1. Fix mojibake (double-encoded UTF-8)
    2. Strip provider and live-status prefixes
    3. Apply city translations (with unidecode)
    4. Extract and mask datetime
    5. Clean whitespace

    Args:
        stream_name: Raw stream name from M3U
        day_first: The source writes its slash dates day/month (#1429)

    Returns:
        NormalizedStream with cleaned text and extracted metadata
    """
    if not stream_name:
        return NormalizedStream(
            original=stream_name or "",
            normalized="",
        )

    original = stream_name

    # Step 0: Normalize newlines to spaces (some streams have literal newlines)
    text = re.sub(r"[\r\n]+", " ", stream_name)

    # Step 1: Fix mojibake
    text = fix_mojibake(text)

    # Step 2: Strip leading provider and live-status prefixes. Loop because they
    # stack in either order ("DIRECTO DAZN ...", "DAZN EN DIRECTO ..."); keep the
    # first provider seen for metadata.
    provider_prefix: str | None = None
    for _ in range(3):
        text, found_provider = strip_provider_prefix(text)
        if found_provider and provider_prefix is None:
            provider_prefix = found_provider
        text, found_live = strip_live_status_prefix(text)
        if not found_provider and not found_live:
            break

    # Step 2.5: Drop video-quality tags before anything looks at prefixes (#651)
    text = strip_quality_tags(text)

    # Step 2.55: A language marker glued to the first team (#925): ESPN+ writes
    # "En Español-Burgos vs. Eldense". Only the dash/colon form — a trailing
    # "(Español)" is handled as a parenthetical downstream.
    text = _LANGUAGE_PREFIX.sub("", text)

    # Step 2.6: A trailing guide kick-off clock is not part of either team.
    text = strip_kickoff_suffix(text)

    # Step 3: Apply city translations (includes unidecode)
    text = apply_city_translations(text)

    # Step 4: Extract and mask datetime (including timezone)
    text, extracted_date, extracted_time, extracted_tz, slash_date = _extract_datetime(
        text, day_first
    )

    # Step 5: Clean whitespace and normalize
    text = " ".join(text.split())
    text = text.strip()

    # No log line here (#1344): classify_stream writes one line per stream and
    # carries the date, time and zone read above.
    return NormalizedStream(
        original=original,
        normalized=text,
        extracted_date=extracted_date,
        extracted_time=extracted_time,
        extracted_tz=extracted_tz,
        provider_prefix=provider_prefix,
        slash_date=slash_date,
    )


def normalize_for_matching(text: str) -> str:
    """Quick normalization for matching (no metadata extraction).

    Use this for normalizing team names or event names before comparison.
    Applies: unidecode, city translations, lowercase, strip punctuation,
    and removes broadcast network names that add noise to fuzzy matching.

    Args:
        text: Text to normalize

    Returns:
        Normalized lowercase text
    """
    if not text:
        return ""

    # Unidecode and city translations
    text = apply_city_translations(text)

    # Lowercase
    text = text.lower()

    # Remove broadcast network names (ESPN, FOX, etc.) that add noise
    # These appear in streams like "MIL Bucks ( ESPN Feed )"
    for network in BROADCAST_NETWORKS:
        text = re.sub(rf"\b{re.escape(network.lower())}\b", " ", text)

    # Remove apostrophes/backticks WITHOUT adding a space, exactly as
    # normalize_text does (#653). These two normalizers run in sequence —
    # _match_against_events calls this one, then _score_teams_against_event
    # calls normalize_text on the result — so a disagreement here is
    # unrecoverable downstream. Turning the apostrophe into a space split
    # "Hawai'i" into "hawai i", which shares no token with "hawaii rainbow
    # warriors": 46.7 against the 100.0 a single normalizer scores, below
    # BOTH_TEAMS_THRESHOLD, so the whole event was rejected. Same for
    # "American Int'l" and "G'town Col". unidecode has already run via
    # apply_city_translations, so a curly ’ is a plain \x27 by now.
    # Hex escapes avoid source-encoding ambiguity: \x27=apostrophe, \x60=backtick.
    text = re.sub("[\x27\x60]", "", text)

    # Remove punctuation except spaces (hyphens become spaces for matching)
    text = re.sub(r"[^\w\s]", " ", text)

    # Normalize whitespace
    text = " ".join(text.split())

    return text.strip()
