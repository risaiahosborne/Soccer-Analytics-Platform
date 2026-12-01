"""
football-data.co.uk historical match + odds ingestor.

Downloads a season CSV from football-data.co.uk and normalizes:
    • Match records (fixture metadata + final score)
    • Pre‑match and closing odds (Bet365 + market averages)
    • Basic shot-based proxy xG records (HS/HST/AS/AST)

This ingestor now inserts full Match rows into the normalized `matches`
table. Canonical match IDs are created and managed exclusively by the
EntityResolver (via id_mappings), ensuring cross-source consistency. The
returned canonical ID is persisted on each Match row.

CSV URL pattern:
    https://www.football-data.co.uk/mmz4281/{season}/{league}.csv

    season:  "2526" for 2025/26, "2425" for 2024/25, etc.
    league:  "E0" = EPL, "E1" = Championship, "SP1" = La Liga, etc.

Key columns used:
    HomeTeam, AwayTeam, Date, Time
    FTHG, FTAG (final score)
    HS, HST, AS, AST (shot-based proxy xG inputs)

Odds columns:
    --- opening odds ---
    B365H, B365D, B365A          Bet365 1X2
    B365>2.5, B365<2.5           Bet365 over/under 2.5
    AvgH, AvgD, AvgA             Market average 1X2
    Avg>2.5, Avg<2.5             Market average over/under 2.5

    --- closing odds ---
    B365CH, B365CD, B365CA       Bet365 closing 1X2
    B365C>2.5, B365C<2.5         Bet365 closing over/under 2.5
    AvgCH, AvgCD, AvgCA          Market average closing 1X2
    AvgC>2.5, AvgC<2.5           Market average closing over/under 2.5

Match identity:
    New fixture keys include league, season, date, and normalized teams:
        fdcsv_{league_code}_{season_code}_{YYYYMMDD}_{home}_{away}

    Existing keys are reused when the same source fixture is already stored,
    so re-ingestion updates rather than duplicates the fixture.

Odds snapshots:
    Each CSV row produces up to 16 OddsSnapshot records:
        2 bookmakers × 4 markets × 2 timings (opening/closing)

XG proxy records:
    Two XGRecord rows per match (home + away), using shot counts only.

This module produces three normalized tables:
    • matches
    • odds_snapshots
    • xg_records
"""
from __future__ import annotations

import io
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import requests
import pandas as pd

from ss_env.SoccerSystem.data_ingestion.base import Ingestor, IngestionResult
from ss_env.SoccerSystem.data_normalization.schemas import OddsSnapshot, XGRecord, Match, Team
from ss_env.SoccerSystem.data_storage.duckdb_store import DuckDBStore
from ss_env.SoccerSystem.entity_resolution.id_mapper import EntityResolver, normalize_name

logger = logging.getLogger(__name__)

LEAGUE_CSV_CODES = {
    "EPL": "E0",
    "Championship": "E1",
    "La_liga": "SP1",
    "Bundesliga": "D1",
    "Serie_A": "I1",
    "Ligue_1": "F1",
}

LEAGUE_NAMES = {
    "EPL": "Premier League",
    "Championship": "Championship",
    "La_liga": "La Liga",
    "Bundesliga": "Bundesliga",
    "Serie_A": "Serie A",
    "Ligue_1": "Ligue 1",
}

BASE_URL = "https://www.football-data.co.uk/mmz4281"

TEAM_NAME_MAP = {
    "Man United": "Manchester United FC",
    "Man City": "Manchester City FC",
    "Newcastle": "Newcastle United FC",
    "Spurs": "Tottenham Hotspur FC",
    "Tottenham": "Tottenham Hotspur FC",
    "Wolves": "Wolverhampton Wanderers FC",
    "West Ham": "West Ham United FC",
    "Nott'm Forest": "Nottingham Forest FC",
    "Brighton": "Brighton & Hove Albion FC",
    "Leicester": "Leicester City FC",
    "Leeds": "Leeds United FC",
    "Aston Villa": "Aston Villa FC",
    "Arsenal": "Arsenal FC",
    "Chelsea": "Chelsea FC",
    "Liverpool": "Liverpool FC",
    "Everton": "Everton FC",
    "Fulham": "Fulham FC",
    "Brentford": "Brentford FC",
    "Burnley": "Burnley FC",
    "Sunderland": "Sunderland AFC",
    "Bournemouth": "AFC Bournemouth",
    "Crystal Palace": "Crystal Palace FC",
    "Southampton": "Southampton FC",
    "Ipswich": "Ipswich Town FC",
    "Sheffield United": "Sheffield United FC",
    "Luton": "Luton Town FC",
}

def make_short_name(full_name: str) -> str:
    return (
        full_name.replace(" FC", "")
                 .replace("AFC", "")
                 .replace("United", "Utd")
                 .strip()
    )

def make_team_code(full_name: str) -> str:
    return normalize_name(full_name)[:3].upper()

def _season_code(year: int) -> str:
    return f"{str(year)[2:]}{str(year+1)[2:]}"


class FootballDataCsvIngestor(Ingestor):
    source_name = "football-data-csv"

    def __init__(self, store: DuckDBStore, resolver: EntityResolver, league: str, season_start_year: int):
        self.store = store
        self.resolver = resolver
        if league not in LEAGUE_CSV_CODES:
            raise ValueError(f"Unknown league '{league}'")
        self.league = league
        self.competition = LEAGUE_NAMES[league]
        self.season_start_year = season_start_year
        self.csv_code = LEAGUE_CSV_CODES[league]
        self.season_code = _season_code(season_start_year)

    # ----------------------------------------------------------
    # FETCH
    # ----------------------------------------------------------
    def fetch(self) -> pd.DataFrame:
        url = f"{BASE_URL}/{self.season_code}/{self.csv_code}.csv"
        logger.info("Downloading %s", url)
        resp = requests.get(url, timeout=30)
        resp.raise_for_status()
        df = pd.read_csv(io.StringIO(resp.content.decode("latin-1")))
        logger.info("Downloaded %d rows, %d columns", len(df), len(df.columns))
        return df

    # ----------------------------------------------------------
    # VALIDATE
    # ----------------------------------------------------------
    def validate_raw(self, raw: pd.DataFrame) -> bool:
        required = {"HomeTeam", "AwayTeam", "Date"}
        missing = required - set(raw.columns)
        if missing:
            logger.error("CSV missing required columns: %s", missing)
            return False
        return True

    # ----------------------------------------------------------
    # TRANSFORM
    # ----------------------------------------------------------
    def transform(self, raw: pd.DataFrame):
        prepared_fixtures = []
        teams_by_source_id = {}
        resolutions_by_source_id = {}
        unresolved_teams = []
        matches = []
        snapshots = []
        xg_records = []

        for row_index, row in raw.iterrows():
            kickoff_utc = _parse_kickoff(row)
            if kickoff_utc is None:
                continue

            home_name = _canonical_team_name(row["HomeTeam"])
            away_name = _canonical_team_name(row["AwayTeam"])
            if home_name is None or away_name is None:
                unresolved_teams.append(f"row {row_index}: missing home or away team name")
                continue

            home_source_id = f"{self.season_start_year}_{home_name}"
            away_source_id = f"{self.season_start_year}_{away_name}"

            for source_id, name in (
                (home_source_id, home_name),
                (away_source_id, away_name),
            ):
                if source_id in resolutions_by_source_id:
                    continue
                resolution = self.resolver.resolve_team(
                    source="football-data.co.uk",
                    source_id=source_id,
                    name=name,
                )
                resolutions_by_source_id[source_id] = resolution
                if resolution.canonical_id is None:
                    unresolved_teams.append(f"{source_id} ({name})")
                    continue
                teams_by_source_id[source_id] = Team(
                    canonical_id=resolution.canonical_id,
                    source="football-data.co.uk",
                    source_id=source_id,
                    name=name,
                )

            prepared_fixtures.append(
                (
                    row,
                    kickoff_utc,
                    home_name,
                    away_name,
                    home_source_id,
                    away_source_id,
                )
            )

        if unresolved_teams:
            raise ValueError(
                "Cannot import fixtures until all teams resolve: "
                + ", ".join(sorted(set(unresolved_teams)))
            )

        teams = list(teams_by_source_id.values())

        for (
            row,
            kickoff_utc,
            home_name,
            away_name,
            home_source_id,
            away_source_id,
        ) in prepared_fixtures:
            home_canonical = resolutions_by_source_id[home_source_id].canonical_id
            away_canonical = resolutions_by_source_id[away_source_id].canonical_id
            # ----------------------------------------------------------
            # Match creation
            # ----------------------------------------------------------
            match_source_id = _fixture_source_id(
                self.csv_code,
                self.season_code,
                kickoff_utc,
                home_name,
                away_name,
            )
            season = f"{self.season_start_year}/{self.season_start_year + 1}"
            match_canonical_id = self.resolver.resolve_match(
                source=self.source_name,
                source_id=match_source_id,
                competition=self.competition,
                season=season,
                kickoff_utc=kickoff_utc,
                home_team_canonical_id=home_canonical,
                away_team_canonical_id=away_canonical,
                home_team_source_id=home_source_id,
                away_team_source_id=away_source_id,
            )

            match = Match(
                canonical_id=match_canonical_id,
                source=self.source_name,
                source_id=match_source_id,
                competition=self.competition,
                season=season,
                kickoff_utc=kickoff_utc,
                status="finished",
                home_team_source_id=home_source_id,
                away_team_source_id=away_source_id,
                home_team_canonical_id=home_canonical,
                away_team_canonical_id=away_canonical,
                home_score=_safe_int(row.get("FTHG")),
                away_score=_safe_int(row.get("FTAG")),
                venue_name=None,
                referee=None,
                matchday=_safe_int(row.get("MW")),
                ingested_at=datetime.utcnow(),
            )

            matches.append(match)

            # ----------------------------------------------------------
            # Odds snapshots
            # ----------------------------------------------------------
            snapshots.extend(_build_snapshots(row, match_canonical_id, kickoff_utc))

            # ----------------------------------------------------------
            # XG proxy records
            # ----------------------------------------------------------
            for team_canonical_id, shots, shots_on_target in (
                (home_canonical, "HS", "HST"),
                (away_canonical, "AS", "AST"),
            ):
                if team_canonical_id is None:
                    logger.warning(
                        "Skipping shot-based xG for unresolved team in fixture %s",
                        match_source_id,
                    )
                    continue
                xg_records.append(XGRecord(
                    source=self.source_name,
                    match_canonical_id=match_canonical_id,
                    team_canonical_id=team_canonical_id,
                    xg=None, npxg=None, xga=None,
                    shots=_safe_int(row.get(shots)),
                    shots_on_target=_safe_int(row.get(shots_on_target)),
                    possession_pct=None,
                ))

        return teams, matches, snapshots, xg_records

    # ----------------------------------------------------------
    # RUN
    # ----------------------------------------------------------
    def run(self) -> IngestionResult:
        try:
            raw = self.fetch()
        except Exception as exc:
            return IngestionResult(
                source=self.source_name,
                records_fetched=0,
                records_stored=0,
                errors=[f"fetch() failed: {exc}"],
            )

        if not self.validate_raw(raw):
            return IngestionResult(
                source=self.source_name,
                records_fetched=0,
                records_stored=0,
                errors=["validate_raw() failed"],
            )

        try:
            teams, matches, snapshots, xg_records = self.transform(raw)
        except Exception as exc:
            return IngestionResult(
                source=self.source_name,
                records_fetched=0,
                records_stored=0,
                errors=[f"transform() failed: {exc}"],
            )

        errors = []
        stored = 0

        try:
            stored += self.store.upsert_models(teams)
            stored += self.store.upsert_models(matches)
            stored += self.store.upsert_models(snapshots)
            stored += self.store.upsert_models(xg_records)
        except Exception as exc:
            errors.append(f"store() failed: {exc}")

        return IngestionResult(
            source=self.source_name,
            records_fetched=len(raw),
            records_stored=stored,
            errors=errors,
        )

# ----------------------------------------------------------
# HELPERS
# ----------------------------------------------------------
def _build_snapshots(row: pd.Series, match_canonical_id: str, kickoff_utc: datetime) -> list[OddsSnapshot]:
    snaps = []
    opening_time = kickoff_utc - timedelta(days=3)
    closing_time = kickoff_utc - timedelta(hours=1)

    # 1X2 markets
    for bookmaker, h_col, d_col, a_col, ch_col, cd_col, ca_col in [
        ("bet365",  "B365H",  "B365D",  "B365A",  "B365CH",  "B365CD",  "B365CA"),
        ("average", "AvgH",   "AvgD",   "AvgA",   "AvgCH",   "AvgCD",   "AvgCA"),
    ]:
        selections = [
            ("home", _safe_float(row.get(h_col)),  opening_time, True,  False),
            ("draw", _safe_float(row.get(d_col)),  opening_time, True,  False),
            ("away", _safe_float(row.get(a_col)),  opening_time, True,  False),
            ("home", _safe_float(row.get(ch_col)), closing_time, False, True),
            ("draw", _safe_float(row.get(cd_col)), closing_time, False, True),
            ("away", _safe_float(row.get(ca_col)), closing_time, False, True),
        ]
        snaps.extend(_extract_market_snapshots(match_canonical_id, bookmaker, "1x2", selections))

    # Over/Under 2.5 markets
    for bookmaker, o_col, u_col, co_col, cu_col in [
        ("bet365",  "B365>2.5", "B365<2.5", "B365C>2.5", "B365C<2.5"),
        ("average", "Avg>2.5",  "Avg<2.5",  "AvgC>2.5",  "AvgC<2.5"),
    ]:
        selections = [
            ("over_2.5",  _safe_float(row.get(o_col)),  opening_time, True,  False),
            ("under_2.5", _safe_float(row.get(u_col)),  opening_time, True,  False),
            ("over_2.5",  _safe_float(row.get(co_col)), closing_time, False, True),
            ("under_2.5", _safe_float(row.get(cu_col)), closing_time, False, True),
        ]
        snaps.extend(_extract_market_snapshots(match_canonical_id, bookmaker, "over_under", selections))

    return snaps


def _extract_market_snapshots(
    match_canonical_id: str,
    bookmaker: str,
    market: str,
    selections: list[tuple[str, float, datetime, bool, bool]],
) -> list[OddsSnapshot]:
    out = []
    for sel_name, price, captured_at, is_open, is_close in selections:
        if price is None or price <= 1.0:
            continue
        out.append(OddsSnapshot(
            source="football-data-csv",
            match_canonical_id=match_canonical_id,
            bookmaker=bookmaker,
            market=market,
            selection=sel_name,
            price_decimal=price,
            captured_at=captured_at,
            is_opening=is_open,
            is_closing=is_close,
        ))
    return out


def _parse_kickoff(row: pd.Series) -> datetime | None:
    date_value = row.get("Date")
    if pd.isna(date_value):
        return None
    date_str = str(date_value).strip()
    time_value = row.get("Time", "00:00")
    time_str = "00:00" if pd.isna(time_value) else str(time_value).strip()
    try:
        dt = datetime.strptime(f"{date_str} {time_str}", "%d/%m/%y %H:%M")
    except ValueError:
        try:
            dt = datetime.strptime(f"{date_str} {time_str}", "%d/%m/%Y %H:%M")
        except ValueError:
            return None
    return dt.replace(tzinfo=ZoneInfo("Europe/London")).astimezone(timezone.utc)


def _canonical_team_name(value: Any) -> str | None:
    if pd.isna(value):
        return None
    name = str(value).strip()
    if not name:
        return None
    return TEAM_NAME_MAP.get(name, name)


def _fixture_source_id(
    league_code: str,
    season_code: str,
    kickoff_utc: datetime,
    home_name: str,
    away_name: str,
) -> str:
    home_key = normalize_name(home_name).replace(" ", "_")
    away_key = normalize_name(away_name).replace(" ", "_")
    return (
        f"fdcsv_{league_code}_{season_code}_{kickoff_utc:%Y%m%d}_"
        f"{home_key}_{away_key}"
    )


def _safe_int(value: Any) -> int | None:
    try:
        f = float(value)
        return None if pd.isna(f) else int(f)
    except Exception:
        return None


def _safe_float(value: Any) -> float | None:
    try:
        f = float(value)
        return f if not pd.isna(f) else None
    except Exception:
        return None

if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.INFO)

    store = DuckDBStore("ss_env/SoccerSystem/data/soccer_smoketest.duckdb")
    resolver = EntityResolver(store)

    ingestor = FootballDataCsvIngestor(
        store=store,
        resolver=resolver,
        league="EPL",
        season_start_year=2025,
    )

    result = ingestor.run()
    print(result)
    print("Total odds snapshots:", store.table_row_count("odds_snapshots"))
    print("Total xG records:", store.table_row_count("xg_records"))
    print("Total matches:", store.table_row_count("matches"))

    store.close()
