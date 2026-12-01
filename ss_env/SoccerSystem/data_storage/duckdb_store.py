"""
DuckDB storage layer.

Layout philosophy:
- One DuckDB file per environment (e.g. data/soccer.duckdb).
- Tables mirror the Pydantic schemas 1:1 (snake_case table names).
- All writes go through `upsert_models`, which takes a list of validated
  Pydantic instances and a conflict key, so ingestion code never writes
  raw SQL and can't drift from the schema.
- Raw/landing data should be written to `raw_<source>_<entity>` tables by
  ingestors BEFORE normalization, so you can always replay normalization
  without re-hitting the source. This module only manages the *normalized*
  (trusted) tables; add a parallel raw-table helper later if needed.
- Match source keys and canonical fixture identities are immutable; child
  records must reference an existing match and are never reparented here.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence, Type, TypeVar

import duckdb
from pydantic import BaseModel

ModelT = TypeVar("ModelT", bound=BaseModel)

DDL_STATEMENTS = """
CREATE TABLE IF NOT EXISTS teams (
    canonical_id    VARCHAR,
    source          VARCHAR NOT NULL,
    source_id       VARCHAR NOT NULL,
    name            VARCHAR NOT NULL,
    short_name      VARCHAR,
    country         VARCHAR,
    league          VARCHAR,
    founded_year    INTEGER,
    venue_name      VARCHAR,
    venue_lat       DOUBLE,
    venue_lon       DOUBLE,
    ingested_at     TIMESTAMP,
    PRIMARY KEY (source, source_id)
);

CREATE TABLE IF NOT EXISTS players (
    canonical_id    VARCHAR,
    source          VARCHAR NOT NULL,
    source_id       VARCHAR NOT NULL,
    name            VARCHAR NOT NULL,
    team_source_id  VARCHAR,
    position        VARCHAR,
    nationality     VARCHAR,
    date_of_birth   DATE,
    height_cm       DOUBLE,
    preferred_foot  VARCHAR,
    ingested_at     TIMESTAMP,
    PRIMARY KEY (source, source_id)
);

CREATE TABLE IF NOT EXISTS matches (
    canonical_id             VARCHAR,
    source                   VARCHAR NOT NULL,
    source_id                VARCHAR NOT NULL,
    competition              VARCHAR NOT NULL,
    season                   VARCHAR NOT NULL,
    kickoff_utc              TIMESTAMP NOT NULL,
    status                   VARCHAR NOT NULL,
    home_team_source_id      VARCHAR NOT NULL,
    away_team_source_id      VARCHAR NOT NULL,
    home_team_canonical_id   VARCHAR,
    away_team_canonical_id   VARCHAR,
    home_score               INTEGER,
    away_score               INTEGER,
    venue_name               VARCHAR,
    referee                  VARCHAR,
    matchday                 INTEGER,
    ingested_at              TIMESTAMP,
    PRIMARY KEY (source, source_id)
);

CREATE TABLE IF NOT EXISTS xg_records (
    source                VARCHAR NOT NULL,
    match_canonical_id    VARCHAR NOT NULL,
    team_canonical_id     VARCHAR NOT NULL,
    xg                    DOUBLE,
    npxg                  DOUBLE,
    xga                   DOUBLE,
    shots                 INTEGER,
    shots_on_target       INTEGER,
    possession_pct        DOUBLE,
    ingested_at           TIMESTAMP,
    PRIMARY KEY (source, match_canonical_id, team_canonical_id)
);

CREATE TABLE IF NOT EXISTS odds_snapshots (
    source                VARCHAR NOT NULL,
    match_canonical_id    VARCHAR NOT NULL,
    bookmaker             VARCHAR NOT NULL,
    market                VARCHAR NOT NULL,
    selection              VARCHAR NOT NULL,
    line                   DOUBLE,
    price_decimal          DOUBLE NOT NULL,
    captured_at            TIMESTAMP NOT NULL,
    is_opening              BOOLEAN,
    is_closing               BOOLEAN,
    PRIMARY KEY (source, match_canonical_id, bookmaker, market, selection, captured_at)
);

CREATE TABLE IF NOT EXISTS squad_valuations (
    source                 VARCHAR NOT NULL,
    player_canonical_id    VARCHAR NOT NULL,
    team_canonical_id      VARCHAR,
    market_value           DOUBLE NOT NULL,
    currency                VARCHAR NOT NULL,
    valuation_date          DATE NOT NULL,
    ingested_at              TIMESTAMP,
    PRIMARY KEY (source, player_canonical_id, valuation_date)
);

CREATE TABLE IF NOT EXISTS player_ratings (
    source                  VARCHAR NOT NULL,
    player_canonical_id     VARCHAR NOT NULL,
    match_canonical_id      VARCHAR NOT NULL,
    rating                   DOUBLE NOT NULL,
    minutes_played            INTEGER,
    ingested_at                TIMESTAMP,
    PRIMARY KEY (source, player_canonical_id, match_canonical_id)
);

CREATE TABLE IF NOT EXISTS injury_reports (
    source                   VARCHAR NOT NULL,
    player_canonical_id      VARCHAR NOT NULL,
    team_canonical_id        VARCHAR,
    status                     VARCHAR NOT NULL,
    description                 VARCHAR,
    start_date                   DATE,
    expected_return                DATE,
    reported_at                     TIMESTAMP,
    PRIMARY KEY (source, player_canonical_id, reported_at)
);

CREATE TABLE IF NOT EXISTS weather_records (
    source                    VARCHAR NOT NULL,
    match_canonical_id        VARCHAR NOT NULL,
    temp_c                      DOUBLE,
    precipitation_mm               DOUBLE,
    wind_kph                         DOUBLE,
    humidity_pct                       DOUBLE,
    condition                            VARCHAR,
    ingested_at                            TIMESTAMP,
    PRIMARY KEY (source, match_canonical_id)
);

CREATE TABLE IF NOT EXISTS id_mappings (
    entity_type     VARCHAR NOT NULL,
    source          VARCHAR NOT NULL,
    source_id       VARCHAR NOT NULL,
    canonical_id    VARCHAR NOT NULL,
    confidence      DOUBLE,
    mapped_at       TIMESTAMP,
    PRIMARY KEY (entity_type, source, source_id)
);

CREATE TABLE IF NOT EXISTS quality_check_results (
    check_name      VARCHAR NOT NULL,
    table_name      VARCHAR NOT NULL,
    passed          BOOLEAN NOT NULL,
    rows_checked    INTEGER,
    rows_failed     INTEGER,
    details         VARCHAR,
    run_at          TIMESTAMP NOT NULL,
);

CREATE TABLE IF NOT EXISTS future_fixtures (
    fixture_id VARCHAR,
    competition VARCHAR,
    season VARCHAR,
    kickoff_utc TIMESTAMP,
    home_team_canonical_id VARCHAR,
    away_team_canonical_id VARCHAR,
    odds_home DOUBLE,
    odds_draw DOUBLE,
    odds_away DOUBLE,
    odds_btts_yes DOUBLE,
    odds_btts_no DOUBLE,
    odds_over25 DOUBLE,
    odds_under25 DOUBLE,
    PRIMARY KEY (fixture_id)
);

CREATE TABLE IF NOT EXISTS predictions (
    fixture_id VARCHAR,
    home_team_name VARCHAR,
    away_team_name VARCHAR,
    competition VARCHAR,
    kickoff_utc TIMESTAMP,

    model_prob_home DOUBLE,
    model_prob_draw DOUBLE,
    model_prob_away DOUBLE,
    model_prob_btts_yes DOUBLE,
    model_prob_btts_no DOUBLE,
    model_prob_over25 DOUBLE,
    model_prob_under25 DOUBLE,

    ev_home DOUBLE,
    ev_draw DOUBLE,
    ev_away DOUBLE,
    ev_btts_yes DOUBLE,
    ev_btts_no DOUBLE,
    ev_over25 DOUBLE,
    ev_under25 DOUBLE,

    PRIMARY KEY (fixture_id)
);

"""

FIXTURE_VIEW_DDL = """
CREATE OR REPLACE VIEW fixture_observations AS
SELECT
    m.*,
    CASE
        WHEN m.competition IS NOT NULL AND trim(m.competition) <> ''
         AND m.season IS NOT NULL
         AND m.home_team_canonical_id IS NOT NULL
         AND m.away_team_canonical_id IS NOT NULL
        THEN 'fixture_' || md5(
            lower(trim(m.competition)) || chr(31) || m.season || chr(31)
            || m.home_team_canonical_id || chr(31) || m.away_team_canonical_id
        )
        ELSE 'observation_' || md5(m.source || chr(31) || m.source_id)
    END AS fixture_id
FROM matches m;

CREATE OR REPLACE VIEW fixture_aliases AS
WITH alias_candidates AS (
    SELECT DISTINCT canonical_id, fixture_id
    FROM fixture_observations
    WHERE canonical_id IS NOT NULL
),
alias_counts AS (
    SELECT canonical_id, count(*) AS fixture_count
    FROM alias_candidates
    GROUP BY canonical_id
)
SELECT candidates.canonical_id, candidates.fixture_id
FROM alias_candidates candidates
JOIN alias_counts counts USING (canonical_id)
WHERE counts.fixture_count = 1;

CREATE OR REPLACE VIEW canonical_fixtures AS
WITH source_key_counts AS (
    SELECT fixture_id, source, count(DISTINCT source_id) AS source_key_count
    FROM fixture_observations
    GROUP BY fixture_id, source
),
source_conflicts AS (
    SELECT fixture_id,
           max(CASE WHEN source_key_count > 1 THEN 1 ELSE 0 END) > 0
               AS source_key_conflict
    FROM source_key_counts
    GROUP BY fixture_id
),
alias_candidates AS (
    SELECT DISTINCT canonical_id, fixture_id
    FROM fixture_observations
    WHERE canonical_id IS NOT NULL
),
alias_counts AS (
    SELECT canonical_id, count(*) AS fixture_count
    FROM alias_candidates
    GROUP BY canonical_id
),
alias_conflicts AS (
    SELECT candidates.fixture_id,
           max(CASE WHEN counts.fixture_count > 1 THEN 1 ELSE 0 END) > 0
               AS canonical_id_conflict
    FROM alias_candidates candidates
    JOIN alias_counts counts USING (canonical_id)
    GROUP BY candidates.fixture_id
),
aggregated AS (
    SELECT
        fixture_id,
        min(competition) AS competition,
        min(season) AS season,
        min(home_team_canonical_id) AS home_team_canonical_id,
        min(away_team_canonical_id) AS away_team_canonical_id,
        coalesce(
            min(canonical_id) FILTER (WHERE source = 'football-data.org'),
            min(canonical_id) FILTER (WHERE source = 'football-data-csv'),
            min(canonical_id)
        ) AS representative_canonical_id,
        count(*) AS observation_count,
        count(DISTINCT source) AS source_count,
        count(DISTINCT canonical_id) AS canonical_id_count,
        min(kickoff_utc) AS earliest_kickoff_utc,
        max(kickoff_utc) AS latest_kickoff_utc,
        min(kickoff_utc) FILTER (WHERE source = 'football-data.org')
            AS football_data_org_kickoff_utc,
        min(kickoff_utc) AS minimum_kickoff_utc,
        max(kickoff_utc) AS maximum_kickoff_utc,
        CASE WHEN count(DISTINCT status) = 1 THEN min(status) END AS status,
        count(DISTINCT status) > 1 AS status_conflict,
        CASE
            WHEN count(DISTINCT home_score) FILTER (WHERE home_score IS NOT NULL) = 1
            THEN min(home_score) FILTER (WHERE home_score IS NOT NULL)
        END AS home_score,
        CASE
            WHEN count(DISTINCT away_score) FILTER (WHERE away_score IS NOT NULL) = 1
            THEN min(away_score) FILTER (WHERE away_score IS NOT NULL)
        END AS away_score,
        count(DISTINCT
            CASE
                WHEN home_score IS NOT NULL AND away_score IS NOT NULL
                THEN cast(home_score AS VARCHAR) || ':' || cast(away_score AS VARCHAR)
            END
        ) > 1 AS score_conflict,
        min(matchday) AS matchday
    FROM fixture_observations
    GROUP BY fixture_id
)
SELECT
    aggregated.fixture_id,
    aggregated.representative_canonical_id,
    aggregated.competition,
    aggregated.season,
    CASE
        WHEN aggregated.football_data_org_kickoff_utc IS NOT NULL
        THEN aggregated.football_data_org_kickoff_utc
        WHEN aggregated.minimum_kickoff_utc = aggregated.maximum_kickoff_utc
        THEN aggregated.minimum_kickoff_utc
    END AS kickoff_utc,
    aggregated.status,
    aggregated.home_team_canonical_id,
    aggregated.away_team_canonical_id,
    aggregated.home_score,
    aggregated.away_score,
    aggregated.matchday,
    aggregated.observation_count,
    aggregated.source_count,
    aggregated.canonical_id_count,
    aggregated.earliest_kickoff_utc,
    aggregated.latest_kickoff_utc,
    aggregated.minimum_kickoff_utc <> aggregated.maximum_kickoff_utc
        AS kickoff_disagreement,
    date_diff(
        'second',
        aggregated.minimum_kickoff_utc,
        aggregated.maximum_kickoff_utc
    ) / 60.0 AS kickoff_spread_minutes,
    aggregated.status_conflict,
    aggregated.score_conflict,
    coalesce(source_conflicts.source_key_conflict, false) AS source_key_conflict,
    coalesce(alias_conflicts.canonical_id_conflict, false) AS canonical_id_conflict,
    (
        aggregated.home_team_canonical_id IS NULL
        OR aggregated.away_team_canonical_id IS NULL
        OR date_diff(
            'second',
            aggregated.minimum_kickoff_utc,
            aggregated.maximum_kickoff_utc
        ) > 5400
        OR coalesce(alias_conflicts.canonical_id_conflict, false)
    ) AS identity_conflict,
    (
        aggregated.home_team_canonical_id IS NOT NULL
        AND aggregated.away_team_canonical_id IS NOT NULL
        AND (
            aggregated.football_data_org_kickoff_utc IS NOT NULL
            OR aggregated.minimum_kickoff_utc = aggregated.maximum_kickoff_utc
        )
        AND date_diff(
            'second',
            aggregated.minimum_kickoff_utc,
            aggregated.maximum_kickoff_utc
        ) <= 5400
        AND NOT aggregated.status_conflict
        AND NOT aggregated.score_conflict
        AND NOT coalesce(alias_conflicts.canonical_id_conflict, false)
    ) AS feature_eligible
FROM aggregated
LEFT JOIN source_conflicts USING (fixture_id)
LEFT JOIN alias_conflicts USING (fixture_id);
"""

# Maps Pydantic model class name -> (table_name, conflict_key_columns)
_MODEL_TABLE_MAP = {
    "Team": ("teams", ["source", "source_id"]),
    "Player": ("players", ["source", "source_id"]),
    "Match": ("matches", ["source", "source_id"]),
    "XGRecord": ("xg_records", ["source", "match_canonical_id", "team_canonical_id"]),
    "OddsSnapshot": ("odds_snapshots", ["source", "match_canonical_id", "bookmaker", "market", "selection", "captured_at"]),
    "SquadValuation": ("squad_valuations", ["source", "player_canonical_id", "valuation_date"]),
    "PlayerRating": ("player_ratings", ["source", "player_canonical_id", "match_canonical_id"]),
    "InjuryReport": ("injury_reports", ["source", "player_canonical_id", "reported_at"]),
    "WeatherRecord": ("weather_records", ["source", "match_canonical_id"]),
    "IDMapping": ("id_mappings", ["entity_type", "source", "source_id"]),
    "QualityCheckResult": ("quality_check_results", []),  # append-only log, no upsert key
}


def _coerce_value(v):
    """Make Pydantic values DuckDB-friendly (enums -> str, leave rest)."""
    if hasattr(v, "value") and not isinstance(v, (int, float, str, bool)):
        return v.value  # Enum
    return v


def _utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


_MATCH_KICKOFF_TOLERANCE = timedelta(minutes=90)


class DuckDBStore:
    def __init__(self, db_path: str | Path = "data/soccer.duckdb"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = duckdb.connect(str(self.db_path))
        self._init_schema()

    @property
    def con(self):
        """Backward-compatible alias for the DuckDB connection object."""
        return self.conn

    def _init_schema(self) -> None:
        self.conn.execute(DDL_STATEMENTS)
        self._run_migrations()
        self.conn.execute(FIXTURE_VIEW_DDL)

    def _run_migrations(self) -> None:
        """Add columns that didn't exist in earlier schema versions."""
        existing = {
            row[0]
            for row in self.conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'matches'"
            ).fetchall()
        }
        if "home_team_canonical_id" not in existing:
            self.conn.execute(
                "ALTER TABLE matches ADD COLUMN home_team_canonical_id VARCHAR"
            )
        if "away_team_canonical_id" not in existing:
            self.conn.execute(
                "ALTER TABLE matches ADD COLUMN away_team_canonical_id VARCHAR"
            )

    def close(self) -> None:
        self.conn.close()

    # -- generic upsert -----------------------------------------------------

    def upsert_models(self, models: Sequence[ModelT]) -> int:
        """
        Upsert a homogeneous list of validated Pydantic model instances.
        Returns the number of rows written. Raises if the model type isn't
        registered in _MODEL_TABLE_MAP, or if the list is empty/mixed-type.
        """
        if not models:
            return 0

        cls_name = type(models[0]).__name__
        if any(type(m).__name__ != cls_name for m in models):
            raise ValueError("upsert_models requires a homogeneous list of one model type")
        if cls_name not in _MODEL_TABLE_MAP:
            raise ValueError(f"No table mapping registered for model '{cls_name}'")

        table, conflict_cols = _MODEL_TABLE_MAP[cls_name]
        rows = [
            {k: _coerce_value(v) for k, v in m.model_dump().items()}
            for m in models
        ]
        if cls_name == "Match":
            self._validate_match_rows(rows)
        if cls_name in {"XGRecord", "OddsSnapshot", "PlayerRating", "WeatherRecord"}:
            self._validate_child_match_references(rows)
        columns = list(rows[0].keys())

        if not conflict_cols:
            # append-only table (e.g. quality_check_results)
            self.conn.executemany(
                f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                [[r[c] for c in columns] for r in rows],
            )
            return len(rows)

        update_cols = [c for c in columns if c not in conflict_cols]
        set_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in update_cols)
        sql = (
            f"INSERT INTO {table} ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' * len(columns))}) "
            f"ON CONFLICT ({', '.join(conflict_cols)}) DO UPDATE SET {set_clause}"
        )
        self.conn.executemany(sql, [[r[c] for c in columns] for r in rows])
        return len(rows)

    def _validate_match_rows(self, rows: list[dict]) -> None:
        seen: dict[tuple[str, str], dict] = {}
        seen_canonical: dict[str, dict] = {}
        for row in rows:
            key = (row["source"], row["source_id"])
            prior = seen.get(key)
            if prior:
                self._assert_match_identity_unchanged(prior, row, key)
            else:
                seen[key] = row

            existing = self.conn.execute(
                """
                SELECT canonical_id, competition, season, home_team_source_id,
                       away_team_source_id, home_team_canonical_id,
                       away_team_canonical_id
                FROM matches
                WHERE source = ? AND source_id = ?
                """,
                list(key),
            ).fetchone()
            if not existing:
                old = None
            else:
                old = dict(zip(
                    (
                        "canonical_id",
                        "competition",
                        "season",
                        "home_team_source_id",
                        "away_team_source_id",
                        "home_team_canonical_id",
                        "away_team_canonical_id",
                    ),
                    existing,
                ))
                self._assert_match_identity_unchanged(old, row, key)
                for column in ("canonical_id", "home_team_canonical_id", "away_team_canonical_id"):
                    if row[column] is None:
                        row[column] = old[column]

            canonical_id = row["canonical_id"]
            if not canonical_id:
                continue
            prior_canonical = seen_canonical.get(canonical_id)
            if prior_canonical:
                self._assert_canonical_fixture(prior_canonical, row, check_kickoff=True)
            else:
                seen_canonical[canonical_id] = row

            existing_canonical = self.conn.execute(
                """
                SELECT source, source_id, competition, season, kickoff_utc,
                       home_team_canonical_id, away_team_canonical_id
                FROM matches
                WHERE canonical_id = ? AND NOT (source = ? AND source_id = ?)
                """,
                [canonical_id, *key],
            ).fetchall()
            for source, source_id, competition, season, kickoff, home_id, away_id in existing_canonical:
                self._assert_canonical_fixture(
                    {
                        "source": source,
                        "source_id": source_id,
                        "competition": competition,
                        "season": season,
                        "kickoff_utc": kickoff,
                        "home_team_canonical_id": home_id,
                        "away_team_canonical_id": away_id,
                    },
                    row,
                    check_kickoff=old is None,
                )

    @staticmethod
    def _assert_match_identity_unchanged(
        existing: dict, incoming: dict, key: tuple[str, str]
    ) -> None:
        changed = []
        for column in ("competition", "season", "home_team_source_id", "away_team_source_id"):
            if existing[column] != incoming[column]:
                changed.append(column)
        for column in ("canonical_id", "home_team_canonical_id", "away_team_canonical_id"):
            if existing[column] is not None and incoming[column] is not None:
                if existing[column] != incoming[column]:
                    changed.append(column)
        if changed:
            raise ValueError(
                f"Immutable fixture identity conflict for {key[0]}/{key[1]}: "
                + ", ".join(changed)
            )

    @staticmethod
    def _assert_canonical_fixture(existing: dict, incoming: dict, check_kickoff: bool) -> None:
        same_key = (
            existing["source"] == incoming["source"]
            and existing["source_id"] == incoming["source_id"]
        )
        if (
            existing["source"] == incoming["source"]
            and existing["source_id"] != incoming["source_id"]
        ):
            raise ValueError(
                f"Canonical match {incoming['canonical_id']} already contains a "
                f"different key from source {incoming['source']}"
            )
        if not same_key and (
            existing["home_team_canonical_id"] is None
            or existing["away_team_canonical_id"] is None
            or incoming["home_team_canonical_id"] is None
            or incoming["away_team_canonical_id"] is None
        ):
            raise ValueError(
                f"Canonical match {incoming['canonical_id']} cannot be shared "
                "without resolved teams"
            )
        if (
            existing["competition"].strip().casefold()
            != incoming["competition"].strip().casefold()
            or existing["season"] != incoming["season"]
            or existing["home_team_canonical_id"] != incoming["home_team_canonical_id"]
            or existing["away_team_canonical_id"] != incoming["away_team_canonical_id"]
        ):
            raise ValueError(
                f"Canonical match {incoming['canonical_id']} has conflicting fixture identity"
            )
        if check_kickoff and abs(
            _utc_naive(existing["kickoff_utc"]) - _utc_naive(incoming["kickoff_utc"])
        ) > _MATCH_KICKOFF_TOLERANCE:
            raise ValueError(
                f"Canonical match {incoming['canonical_id']} has conflicting kickoff times"
            )

    def _validate_child_match_references(self, rows: list[dict]) -> None:
        match_ids = {row["match_canonical_id"] for row in rows}
        placeholders = ", ".join("?" for _ in match_ids)
        existing = {
            row[0]
            for row in self.conn.execute(
                f"SELECT DISTINCT canonical_id FROM matches "
                f"WHERE canonical_id IN ({placeholders})",
                list(match_ids),
            ).fetchall()
        }
        missing = sorted(match_ids - existing)
        if missing:
            raise ValueError(
                "Child records reference missing canonical matches: "
                + ", ".join(missing)
            )

    # -- convenience reads ----------------------------------------------------

    def query(self, sql: str, params: Sequence | None = None):
        """Run arbitrary SQL and return a DuckDB relation (use .df() / .fetchall())."""
        return self.conn.execute(sql, params or [])

    def table_row_count(self, table: str) -> int:
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def resolve_canonical_id(self, entity_type: str, source: str, source_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT canonical_id FROM id_mappings WHERE entity_type = ? AND source = ? AND source_id = ?",
            [entity_type, source, source_id],
        ).fetchone()
        return row[0] if row else None


if __name__ == "__main__":
    # smoke test
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from data_normalization.schemas import Team

    store = DuckDBStore("ss_env/SoccerSystem/data/soccer_smoketest.duckdb")
    t = Team(source="football-data.org", source_id="57", name="Arsenal FC",
             short_name="Arsenal", country="England", league="Premier League")
    n = store.upsert_models([t])
    print(f"Upserted {n} team row(s). Total teams: {store.table_row_count('teams')}")
    store.close()