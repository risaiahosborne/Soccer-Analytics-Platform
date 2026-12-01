"""Read-only reproduction of the findings for the Soccer Analytics Platform snapshot."""

from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import duckdb


COHORT = """
SELECT *, CASE
  WHEN source <> 'football-data-csv' THEN source
  WHEN starts_with(source_id, 'fdcsv_match_') THEN 'CSV: mirrored API ID'
  WHEN starts_with(home_team_source_id, '2025_') THEN 'CSV: normalized names'
  ELSE 'CSV: full names'
END AS cohort
FROM matches
"""

FIXTURE_IDS = """
SELECT DISTINCT m.canonical_id, a.canonical_id AS fixture_id
FROM matches m
JOIN matches a USING (competition, season, home_team_canonical_id, away_team_canonical_id)
WHERE m.season = '2025/2026' AND a.source = 'football-data.org'
UNION ALL SELECT 'match_88438644469b', 'match_3b0c5837c968'
"""


def show(conn, label, query):
    cursor = conn.execute(query)
    print(f"\n{label}")
    print(" | ".join(col[0] for col in cursor.description))
    for row in cursor.fetchall():
        print(" | ".join(str(x) for x in row))


def database_checks(conn):
    tables = conn.sql("""
        SELECT table_name FROM information_schema.tables
        WHERE table_schema='main' AND table_type='BASE TABLE' ORDER BY 1
    """).fetchall()
    for (table,) in tables:
        quoted = '"' + table.replace('"', '""') + '"'
        print(table, conn.sql(f"SELECT count(*) FROM {quoted}").fetchone()[0])
    show(conn, "Coverage and unresolved team IDs", """
        SELECT competition, season, source, count(*) AS observations,
               count(DISTINCT canonical_id) AS distinct_ids,
               count(*) FILTER (WHERE home_team_canonical_id IS NULL) AS missing_home,
               count(*) FILTER (WHERE away_team_canonical_id IS NULL) AS missing_away,
               count(*) FILTER (WHERE home_team_canonical_id IS NULL
                                  AND away_team_canonical_id IS NULL) AS missing_both,
               min(kickoff_utc) AS first_stored, max(kickoff_utc) AS last_stored
        FROM matches GROUP BY 1,2,3 ORDER BY 1,2,3
    """)
    show(conn, "Unresolved team source IDs", """
        WITH sides AS (
            SELECT source, season, home_team_source_id AS source_id
            FROM matches WHERE home_team_canonical_id IS NULL
            UNION ALL
            SELECT source, season, away_team_source_id
            FROM matches WHERE away_team_canonical_id IS NULL
        )
        SELECT source, season, source_id, count(*) AS missing_sides
        FROM sides GROUP BY ALL ORDER BY season, source
    """)
    show(conn, "CSV ingestion cohorts and ID-map deviations", f"""
        SELECT cohort, count(*) AS observations,
               count(DISTINCT m.canonical_id) AS distinct_ids,
               min(m.ingested_at) AS first_ingested, max(m.ingested_at) AS last_ingested,
               count(*) FILTER (WHERE i.canonical_id IS NULL) AS no_mapping,
               count(*) FILTER (WHERE i.canonical_id <> m.canonical_id) AS differing_mapping
        FROM ({COHORT}) m LEFT JOIN id_mappings i
            ON i.entity_type = 'match' AND m.source = i.source AND m.source_id = i.source_id
        WHERE m.source = 'football-data-csv' GROUP BY 1 ORDER BY 1
    """)
    show(conn, "2025/2026 fixture group sizes and agreement", f"""
        WITH grouped AS (
          SELECT count(*) AS observations, count(DISTINCT cohort) AS cohorts,
                 count(DISTINCT (home_score, away_score)) AS scorelines,
                 count(DISTINCT kickoff_utc::date) AS dates,
                 count(DISTINCT kickoff_utc) AS stored_times
          FROM ({COHORT}) m WHERE season = '2025/2026'
          GROUP BY home_team_canonical_id, away_team_canonical_id
        )
        SELECT *, count(*) AS fixtures FROM grouped GROUP BY ALL ORDER BY ALL
    """)
    show(conn, "CSV time offsets before and after London local-to-UTC conversion", f"""
        SELECT cohort, date_diff('minute', a.kickoff_utc, c.kickoff_utc) AS stored_delta,
          date_diff('minute', a.kickoff_utc,
              (c.kickoff_utc AT TIME ZONE 'Europe/London') AT TIME ZONE 'UTC') AS utc_delta,
          count(*) AS pairs
        FROM ({COHORT}) c JOIN matches a
          USING (competition, season, home_team_canonical_id, away_team_canonical_id)
        WHERE c.source = 'football-data-csv' AND a.source = 'football-data.org'
        GROUP BY ALL ORDER BY ALL
    """)
    for table in ("xg_records", "odds_snapshots", "weather_records", "player_ratings"):
        show(conn, f"{table}: source coverage and orphans", f"""
            WITH records AS (
              SELECT c.*, NOT EXISTS (
                SELECT 1 FROM matches m WHERE m.canonical_id = c.match_canonical_id
              ) AS orphan FROM {table} c
            )
            SELECT source, count(*) AS child_rows, count(DISTINCT match_canonical_id) AS ids,
                   count(*) FILTER (WHERE orphan) AS orphan_rows,
                   count(DISTINCT match_canonical_id) FILTER (WHERE orphan) AS orphan_ids
            FROM records GROUP BY source ORDER BY source
        """)
    for table, key, payload in (
        ("xg_records", "source, fixture_id, team_canonical_id",
         "(xg, npxg, xga, shots, shots_on_target, possession_pct)"),
        ("odds_snapshots", "source, fixture_id, bookmaker, market, selection, captured_at",
         "(line, price_decimal, is_opening, is_closing)"),
    ):
        show(conn, f"{table}: projected 2025/2026 collisions (no updates)", f"""
            WITH ids AS ({FIXTURE_IDS}), grouped AS (
              SELECT {key}, count(*) AS n, count(DISTINCT {payload}) AS payloads
              FROM {table} c JOIN ids ON c.match_canonical_id = ids.canonical_id
              GROUP BY {key}
            )
            SELECT sum(n) AS observations, count(*) AS projected_keys,
                   count(*) FILTER (WHERE n > 1) AS colliding_keys,
                   sum(n-1) AS redundant_rows,
                   count(*) FILTER (WHERE payloads > 1) AS conflicting_payload_keys
            FROM grouped
        """)
    show(conn, "Join cardinalities", """
        SELECT
          (SELECT count(*) FROM matches m
           LEFT JOIN teams h ON h.canonical_id = m.home_team_canonical_id
           LEFT JOIN teams a ON a.canonical_id = m.away_team_canonical_id) AS team_join_rows,
          (SELECT count(*) FROM xg_records c
           JOIN matches m ON m.canonical_id = c.match_canonical_id) AS xg_join_rows,
          (SELECT count(*) FROM odds_snapshots c
           JOIN matches m ON m.canonical_id = c.match_canonical_id) AS odds_join_rows
    """)


def feature_checks(conn):
    from ss_env.SoccerSystem.feature_engineering.builder import FeatureBuilder

    frame = FeatureBuilder(SimpleNamespace(conn=conn)).build_matrix("Premier League", "2025/2026")
    frame = frame.dropna(subset=["target_result", "target_btts", "target_over25"])
    ordered = frame.sort_values("matchday").reset_index(drop=True)
    split = int(len(ordered) * 0.80)
    train, test = ordered.iloc[:split], ordered.iloc[split:]
    meta = {
        mid: (k, (h, a)) for mid, k, h, a in conn.sql("""
          SELECT canonical_id, min(kickoff_utc), any_value(home_team_canonical_id),
                 any_value(away_team_canonical_id)
          FROM matches WHERE season='2025/2026' GROUP BY canonical_id
        """).fetchall()
    }

    def pairs(rows):
        return {meta[mid][1] for mid in rows.match_canonical_id}

    for name, rows in (("Train", train), ("Evaluation", test)):
        times = [meta[mid][0] for mid in rows.match_canonical_id]
        print(name, len(rows), min(times), max(times))
    print("Matrix shape", frame.shape, "null matchday", frame.matchday.isna().sum())
    print("Fixture observation multiplicities",
          Counter(Counter(meta[mid][1] for mid in frame.match_canonical_id).values()))
    print("Shared canonical IDs", len(set(train.match_canonical_id) & set(test.match_canonical_id)))
    print("Shared real fixtures", len(pairs(train) & pairs(test)))


def source_checks(conn):
    import pandas as pd
    import requests
    from pydantic import ValidationError

    from ss_env.SoccerSystem.data_ingestion.csv_sources.engsoccerdata import EngSoccerDataIngestor
    from ss_env.SoccerSystem.data_ingestion.csv_sources.engsoccerdata import TEAM_NAME_MAP as ENG_MAP
    from ss_env.SoccerSystem.data_ingestion.csv_sources.football_data_csv import FootballDataCsvIngestor
    from ss_env.SoccerSystem.data_ingestion.csv_sources.football_data_csv import TEAM_NAME_MAP as CSV_MAP
    from ss_env.SoccerSystem.entity_resolution.id_mapper import normalize_name

    csv_names = {**CSV_MAP, "West Brom": "West Bromwich Albion FC", "Norwich": "Norwich City FC"}
    base = "https://www.football-data.co.uk/mmz4281"
    urls = ["https://raw.githubusercontent.com/jalapic/engsoccerdata/master/data-raw/england.csv"]
    urls += [f"{base}/{y}/E0.csv" for y in ("2021", "2122", "2324", "2425", "2526", "2627")]

    def fetch_csv(url):
        response = requests.get(url, timeout=45)
        response.raise_for_status()
        return pd.read_csv(BytesIO(response.content), encoding="latin-1", low_memory=False)

    def key(h, a, date, hs, aw, aliases=None):
        aliases = aliases or {}
        return (normalize_name(aliases.get(h, h)), normalize_name(aliases.get(a, a)),
                pd.to_datetime(date, dayfirst="/" in str(date)).date(), int(hs), int(aw))

    with ThreadPoolExecutor(max_workers=len(urls)) as pool:
        eng, *csv_files = list(pool.map(fetch_csv, urls))
    print("engsoccerdata fields", list(eng))
    print("Current provider CSV rows (not ingested)", len(csv_files[-1]))
    for year, reference in zip((2020, 2021, 2023, 2024, 2025), csv_files):
        season = f"{year}/{year+1}"
        source = "engsoccerdata" if year < 2023 else "football-data.org"
        rows = conn.execute("""
          SELECT coalesce(h.display_name, CASE
                     WHEN m.home_team_source_id IN ('338', 'engs_leicester_city_fc')
                     THEN 'Leicester City FC' END),
                 coalesce(a.display_name, CASE
                     WHEN m.away_team_source_id IN ('338', 'engs_leicester_city_fc')
                     THEN 'Leicester City FC' END),
                 kickoff_utc::date, home_score, away_score
          FROM matches m
          LEFT JOIN canonical_teams h ON m.home_team_canonical_id = h.canonical_id
          LEFT JOIN canonical_teams a ON m.away_team_canonical_id = a.canonical_id
          WHERE season = ? AND source = ?
        """, [season, source]).fetchall()
        stored = Counter(key(*row) for row in rows)
        fields = ["HomeTeam", "AwayTeam", "Date", "FTHG", "FTAG"]
        csv_keys = Counter(key(*row, aliases=csv_names) for row in
                           reference[fields].dropna().itertuples(index=False, name=None))
        print(season, sum(stored.values()), "DB rows;", sum(csv_keys.values()), "CSV rows;",
              sum((stored & csv_keys).values()), "teams/date/score matches")
        if year < 2023:
            fields = ["home", "visitor", "Date", "hgoal", "vgoal"]
            eng_keys = Counter(key(*row, aliases=ENG_MAP) for row in
                eng.loc[(eng["tier"] == 1) & (eng["Season"] == year), fields]
                .itertuples(index=False, name=None))
            print("Matches original historical source exactly:", stored == eng_keys)

    class LookupOnly:
        def lookup(self, entity_type, source, source_id):
            row = conn.execute("""
                SELECT canonical_id FROM id_mappings
                WHERE entity_type=? AND source=? AND source_id=?
            """, [entity_type, source, source_id]).fetchone()
            if row is None:
                raise KeyError((entity_type, source, source_id))
            return row[0]

        def resolve_match(self, source, source_id):
            return self.lookup("match", source, source_id)

        def resolve_team(self, source, source_id, **_):
            return SimpleNamespace(canonical_id=self.lookup("team", source, source_id))

    reader = SimpleNamespace(conn=conn)
    csv_ingestor = FootballDataCsvIngestor(reader, LookupOnly(), "EPL", 2025)

    def replay_keys():
        _, matches, odds, shots = csv_ingestor.transform(csv_files[-2])
        return (
            {(v.source, v.source_id, v.canonical_id) for v in matches},
            {(v.source, v.match_canonical_id, v.bookmaker, v.market.value, v.selection,
              v.captured_at.replace(tzinfo=None)) for v in odds},
            {(v.source, v.match_canonical_id, v.team_canonical_id) for v in shots},
        )

    comparisons = (
        "SELECT source, source_id, canonical_id FROM matches",
        "SELECT source, match_canonical_id, bookmaker, market, selection, captured_at FROM odds_snapshots",
        "SELECT source, match_canonical_id, team_canonical_id FROM xg_records",
    )
    for query, first, second in zip(comparisons, replay_keys(), replay_keys()):
        print("CSV replay keys", len(first), "replays equal", first == second,
              "missing in database", len(first - set(conn.sql(query).fetchall())))

    class StubTeams:
        def resolve_team(self, **_):
            return SimpleNamespace(canonical_id="test_team")

    historical_ingestor = EngSoccerDataIngestor(reader, StubTeams(), [2020])
    try:
        historical_ingestor.transform(eng.loc[(eng["tier"] == 1) & (eng["Season"] == 2020)].head(1))
    except ValidationError as exc:
        print("Current historical Team schema errors",
              [(item["loc"], item["type"]) for item in exc.errors()])


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--features", action="store_true")
    parser.add_argument("--verify-sources", action="store_true")
    args = parser.parse_args()
    with duckdb.connect(str(args.database.resolve(strict=True)), read_only=True) as conn:
        database_checks(conn)
        if args.features:
            feature_checks(conn)
        if args.verify_sources:
            source_checks(conn)


if __name__ == "__main__":
    main()
