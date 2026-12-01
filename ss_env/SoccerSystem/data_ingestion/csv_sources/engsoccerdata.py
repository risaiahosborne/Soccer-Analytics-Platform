from __future__ import annotations

import io
import logging
from datetime import datetime, timezone
from typing import Any

import pandas as pd
import requests

from ss_env.SoccerSystem.data_ingestion.base import Ingestor, IngestionResult
from ss_env.SoccerSystem.data_normalization.schemas import Match, MatchStatus, Team
from ss_env.SoccerSystem.data_storage.duckdb_store import DuckDBStore
from ss_env.SoccerSystem.entity_resolution.id_mapper import EntityResolver, normalize_name

logger = logging.getLogger(__name__)

CSV_URL = "https://raw.githubusercontent.com/jalapic/engsoccerdata/master/data-raw/england.csv"

# Map jalapic team names → canonical full names
TEAM_NAME_MAP: dict[str, str] = {
    "Manchester United":        "Manchester United FC",
    "Manchester City":          "Manchester City FC",
    "Arsenal":                  "Arsenal FC",
    "Chelsea":                  "Chelsea FC",
    "Liverpool":                "Liverpool FC",
    "Tottenham Hotspur":        "Tottenham Hotspur FC",
    "Everton":                  "Everton FC",
    "Leicester City":           "Leicester City FC",
    "West Ham United":          "West Ham United FC",
    "Aston Villa":              "Aston Villa FC",
    "Leeds United":             "Leeds United FC",
    "Newcastle United":         "Newcastle United FC",
    "Wolverhampton Wanderers":  "Wolverhampton Wanderers FC",
    "Crystal Palace":           "Crystal Palace FC",
    "Southampton":              "Southampton FC",
    "Brighton & Hove Albion":   "Brighton & Hove Albion FC",
    "Burnley":                  "Burnley FC",
    "Fulham":                   "Fulham FC",
    "Brentford":                "Brentford FC",
    "Nottingham Forest":        "Nottingham Forest FC",
    "Bournemouth":              "AFC Bournemouth",
    "West Bromwich Albion":     "West Bromwich Albion FC",
    "Sheffield United":         "Sheffield United FC",
    "Norwich City":             "Norwich City FC",
    "Watford":                  "Watford FC",
    "Luton Town":               "Luton Town FC",
    "Ipswich Town":             "Ipswich Town FC",
    "Sunderland":               "Sunderland AFC",
}

STATUS_MAP = {
    "H": MatchStatus.FINISHED,
    "D": MatchStatus.FINISHED,
    "A": MatchStatus.FINISHED,
}

def make_short_name(full_name: str) -> str:
    """Generate a readable short name."""
    return (
        full_name.replace(" FC", "")
                 .replace("AFC", "")
                 .replace("United", "Utd")
                 .strip()
    )

class EngSoccerDataIngestor(Ingestor):
    """
    Ingests historical EPL match results from jalapic/engsoccerdata.
    Stores Match records AND enriched Team metadata (Option A).
    """

    source_name = "engsoccerdata"

    def __init__(
        self,
        store: DuckDBStore,
        resolver: EntityResolver,
        seasons: list[int],
    ) -> None:
        self.store = store
        self.resolver = resolver
        self.seasons = seasons

    # ------------------------------------------------------------
    # FETCH
    # ------------------------------------------------------------
    def fetch(self) -> pd.DataFrame:
        logger.info("Downloading engsoccerdata from GitHub...")
        resp = requests.get(CSV_URL, timeout=60)
        resp.raise_for_status()
        df = pd.read_csv(io.StringIO(resp.text), low_memory=False)

        df = df[(df["tier"] == 1) & (df["Season"].isin(self.seasons))].copy()
        logger.info("Filtered to %d matches for seasons %s", len(df), self.seasons)
        return df

    # ------------------------------------------------------------
    # VALIDATE
    # ------------------------------------------------------------
    def validate_raw(self, raw: pd.DataFrame) -> bool:
        required = {"Date", "Season", "home", "visitor", "hgoal", "vgoal", "result"}
        missing = required - set(raw.columns)
        if missing:
            logger.error("Missing columns: %s", missing)
            return False
        return True

    # ------------------------------------------------------------
    # TRANSFORM
    # ------------------------------------------------------------
    def transform(self, raw: pd.DataFrame) -> list[Any]:
        prepared_fixtures = []
        resolutions_by_source_id = {}
        teams_by_source_id = {}
        unresolved_teams = []

        for row_index, row in raw.iterrows():
            # Parse date
            try:
                date_str = str(row["Date"]).strip()
                kickoff = datetime.strptime(date_str, "%Y-%m-%d").replace(
                    hour=15, minute=0, tzinfo=timezone.utc
                )
            except ValueError:
                logger.debug("Could not parse date: %s", row.get("Date"))
                continue

            season_year = int(row["Season"])
            season_str = f"{season_year}/{season_year + 1}"

            # Resolve team names
            if pd.isna(row["home"]) or pd.isna(row["visitor"]):
                unresolved_teams.append(f"row {row_index}: missing home or away team name")
                continue
            home_raw = str(row["home"]).strip()
            away_raw = str(row["visitor"]).strip()

            home_name = TEAM_NAME_MAP.get(home_raw, home_raw)
            away_name = TEAM_NAME_MAP.get(away_raw, away_raw)

            for name in (home_name, away_name):
                source_id = f"engs_{normalize_name(name)}"
                if source_id in resolutions_by_source_id:
                    continue
                resolution = self.resolver.resolve_team(
                    source=self.source_name,
                    source_id=source_id,
                    name=name,
                    country="England",
                    league="Premier League",
                )
                resolutions_by_source_id[source_id] = resolution
                if resolution.canonical_id is None:
                    unresolved_teams.append(f"{source_id} ({name})")
                    continue
                teams_by_source_id[source_id] = Team(
                    canonical_id=resolution.canonical_id,
                    source=self.source_name,
                    source_id=source_id,
                    name=name,
                    short_name=make_short_name(name),
                    country="England",
                    league="Premier League",
                )

            prepared_fixtures.append(
                (
                    row,
                    kickoff,
                    date_str,
                    season_str,
                    home_raw,
                    away_raw,
                    home_name,
                    away_name,
                )
            )

        if unresolved_teams:
            raise ValueError(
                "Cannot import fixtures until all teams resolve: "
                + ", ".join(sorted(set(unresolved_teams)))
            )

        out: list[Any] = list(teams_by_source_id.values())
        for (
            row,
            kickoff,
            fixture_date,
            season_str,
            home_raw,
            away_raw,
            home_name,
            away_name,
        ) in prepared_fixtures:
            home_source_id = f"engs_{normalize_name(home_name)}"
            away_source_id = f"engs_{normalize_name(away_name)}"
            home_res = resolutions_by_source_id[home_source_id]
            away_res = resolutions_by_source_id[away_source_id]
            # ------------------------------------------------------------
            # Match creation
            # ------------------------------------------------------------
            source_id = f"{home_raw}_{away_raw}_{fixture_date}".replace(" ", "_")

            match_canonical_id = self.resolver.resolve_match(
                source=self.source_name,
                source_id=source_id,
                competition="Premier League",
                season=season_str,
                kickoff_utc=kickoff,
                home_team_canonical_id=home_res.canonical_id,
                away_team_canonical_id=away_res.canonical_id,
                home_team_source_id=home_source_id,
                away_team_source_id=away_source_id,
            )

            home_score = int(row["hgoal"]) if pd.notna(row["hgoal"]) else None
            away_score = int(row["vgoal"]) if pd.notna(row["vgoal"]) else None

            match = Match(
                canonical_id=match_canonical_id,
                source=self.source_name,
                source_id=source_id,
                competition="Premier League",
                season=season_str,
                kickoff_utc=kickoff,
                status=MatchStatus.FINISHED,
                home_team_source_id=f"engs_{normalize_name(home_name)}",
                away_team_source_id=f"engs_{normalize_name(away_name)}",
                home_team_canonical_id=home_res.canonical_id,
                away_team_canonical_id=away_res.canonical_id,
                home_score=home_score,
                away_score=away_score,
                matchday=None,
            )

            out.append(match)

        return out

    # ------------------------------------------------------------
    # RUN
    # ------------------------------------------------------------
    def run(self) -> IngestionResult:
        try:
            raw = self.fetch()
        except Exception as exc:
            msg = f"fetch() failed: {exc}"
            logger.error(msg)
            return IngestionResult(
                source=self.source_name,
                records_fetched=0,
                records_stored=0,
                errors=[msg],
            )

        if not self.validate_raw(raw):
            return IngestionResult(
                source=self.source_name,
                records_fetched=0,
                records_stored=0,
                errors=["validate_raw() failed"],
            )

        try:
            models = self.transform(raw)
        except Exception as exc:
            msg = f"transform() failed: {exc}"
            logger.error(msg)
            return IngestionResult(
                source=self.source_name,
                records_fetched=len(raw),
                records_stored=0,
                errors=[msg],
            )

        teams = [model for model in models if isinstance(model, Team)]
        matches = [model for model in models if isinstance(model, Match)]
        stored = 0
        errors: list[str] = []
        try:
            stored += self.store.upsert_models(teams)
            stored += self.store.upsert_models(matches)
        except Exception as exc:
            msg = f"store() failed: {exc}"
            logger.error(msg)
            errors.append(msg)

        return IngestionResult(
            source=self.source_name,
            records_fetched=len(raw),
            records_stored=stored,
            errors=errors,
        )

if __name__ == "__main__":
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    import logging
    logging.basicConfig(level=logging.INFO)

    from data_storage.duckdb_store import DuckDBStore
    from entity_resolution.id_mapper import EntityResolver

    store = DuckDBStore("ss_env/SoccerSystem/data/soccer_smoketest.duckdb")
    resolver = EntityResolver(store)
    ingestor = EngSoccerDataIngestor(store, resolver, seasons=[2020, 2021])
    result = ingestor.run()
    print(result)
    rows = store.conn.execute(
        "SELECT season, COUNT(*) FROM matches GROUP BY season ORDER BY season"
    ).fetchall()
    for r in rows:
        print(f"  {r[0]}: {r[1]} matches")
    store.close()