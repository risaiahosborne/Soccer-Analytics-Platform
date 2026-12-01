from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from data_ingestion.csv_sources.engsoccerdata import EngSoccerDataIngestor
from data_ingestion.csv_sources.football_data_csv import (
    FootballDataCsvIngestor,
    _parse_kickoff,
)
from data_ingestion.api_sources.football_data_org import FootballDataOrgIngestor
from data_ingestion.api_sources.the_odds_api import TheOddsApiIngestor
from data_normalization.schemas import Match, XGRecord
from data_storage.duckdb_store import DuckDBStore
from entity_resolution.id_mapper import EntityResolver
from data_ingestion.web_scrapers.understat import UnderstatIngestor


def _football_data_csv_rows() -> pd.DataFrame:
    row = {
        "HomeTeam": "Arsenal",
        "AwayTeam": "Chelsea",
        "Date": "20/09/25",
        "Time": "15:00",
        "FTHG": 2,
        "FTAG": 1,
        "HS": 10,
        "HST": 5,
        "AS": 8,
        "AST": 3,
    }
    return pd.DataFrame([row, row])


def _add_ambiguous_arsenal_candidates(store: DuckDBStore) -> None:
    store.conn.executemany(
        "INSERT INTO canonical_teams "
        "(canonical_id, display_name, normalized_name) VALUES (?, ?, ?)",
        [
            ["team_arsenal_one", "Arsenal FC", "arsenal"],
            ["team_arsenal_two", "Arsenal Football Club", "arsenal"],
        ],
    )


def test_football_data_csv_ingestion_is_idempotent(tmp_path: Path) -> None:
    store = DuckDBStore(tmp_path / "fixtures.duckdb")
    resolver = EntityResolver(store)
    ingestor = FootballDataCsvIngestor(store, resolver, "EPL", 2025)
    ingestor.fetch = _football_data_csv_rows

    first = ingestor.run()
    second = ingestor.run()

    assert first.errors == []
    assert second.errors == []
    assert store.table_row_count("matches") == 1
    assert store.table_row_count("teams") == 2
    assert store.table_row_count("xg_records") == 2
    store.close()


def test_football_data_csv_blocks_fixtures_with_unresolved_teams(
    tmp_path: Path,
) -> None:
    store = DuckDBStore(tmp_path / "csv-unresolved-team.duckdb")
    resolver = EntityResolver(store)
    _add_ambiguous_arsenal_candidates(store)
    ingestor = FootballDataCsvIngestor(store, resolver, "EPL", 2025)
    ingestor.fetch = lambda: _football_data_csv_rows().iloc[[0]]

    result = ingestor.run()

    assert result.records_stored == 0
    assert "Cannot import fixtures until all teams resolve" in result.errors[0]
    assert store.table_row_count("matches") == 0
    assert store.table_row_count("teams") == 0
    store.close()


def test_football_data_csv_rejects_ambiguous_legacy_fixture_key(tmp_path: Path) -> None:
    store = DuckDBStore(tmp_path / "legacy-fixture.duckdb")
    resolver = EntityResolver(store)
    ingestor = FootballDataCsvIngestor(store, resolver, "EPL", 2025)
    row = _football_data_csv_rows().iloc[[0]]
    kickoff = _parse_kickoff(row.iloc[0])
    assert kickoff is not None

    home_source_id = "2025_Arsenal FC"
    away_source_id = "2025_Chelsea FC"
    home_id = resolver.resolve_team(
        "football-data.co.uk", home_source_id, "Arsenal FC"
    ).canonical_id
    away_id = resolver.resolve_team(
        "football-data.co.uk", away_source_id, "Chelsea FC"
    ).canonical_id
    store.upsert_models(
        [
            Match(
                canonical_id="legacy-match-id",
                source="football-data-csv",
                source_id="fdcsv_legacy_arsenal_chelsea_20250920",
                competition="Premier League",
                season="2025/2026",
                kickoff_utc=kickoff,
                status="finished",
                home_team_source_id=home_source_id,
                away_team_source_id=away_source_id,
                home_team_canonical_id=home_id,
                away_team_canonical_id=away_id,
            )
        ]
    )
    store.upsert_models(
        [
            XGRecord(
                source="understat",
                match_canonical_id="legacy-match-id",
                team_canonical_id=home_id,
                xg=1.4,
            )
        ]
    )
    ingestor.fetch = lambda: row

    result = ingestor.run()

    match = store.conn.execute(
        "SELECT source_id, canonical_id FROM matches"
    ).fetchone()
    assert "same-source key(s)" in result.errors[0]
    assert store.table_row_count("matches") == 1
    assert match == ("fdcsv_legacy_arsenal_chelsea_20250920", "legacy-match-id")
    assert store.conn.execute(
        "SELECT match_canonical_id, xg FROM xg_records"
    ).fetchone() == ("legacy-match-id", 1.4)
    store.close()


def test_fixture_identity_links_unique_cross_source_match_in_utc(
    tmp_path: Path,
) -> None:
    store = DuckDBStore(tmp_path / "cross-source-fixture.duckdb")
    resolver = EntityResolver(store)
    utc_kickoff = datetime(2025, 9, 20, 14, tzinfo=timezone.utc)
    store.upsert_models(
        [
            Match(
                canonical_id="canonical-fixture",
                source="source-a",
                source_id="source-a-id",
                competition="Premier League",
                season="2025/2026",
                kickoff_utc=utc_kickoff,
                status="scheduled",
                home_team_source_id="source-a-home",
                away_team_source_id="source-a-away",
                home_team_canonical_id="team-home",
                away_team_canonical_id="team-away",
            )
        ]
    )

    resolved = resolver.resolve_match(
        source="source-b",
        source_id="source-b-id",
        competition="premier league",
        season="2025/2026",
        kickoff_utc=datetime(2025, 9, 20, 10, tzinfo=timezone(timedelta(hours=-4))),
        home_team_canonical_id="team-home",
        away_team_canonical_id="team-away",
    )

    assert resolved == "canonical-fixture"
    assert store.resolve_canonical_id("match", "source-b", "source-b-id") == resolved
    store.close()


def test_ambiguous_cross_source_fixture_preserves_existing_children(
    tmp_path: Path,
) -> None:
    store = DuckDBStore(tmp_path / "ambiguous-cross-source-fixture.duckdb")
    resolver = EntityResolver(store)
    kickoff = datetime(2025, 9, 20, 14, tzinfo=timezone.utc)
    for source, source_id, canonical_id in (
        ("source-a", "a-id", "canonical-a"),
        ("source-b", "b-id", "canonical-b"),
    ):
        store.upsert_models(
            [
                Match(
                    canonical_id=canonical_id,
                    source=source,
                    source_id=source_id,
                    competition="Premier League",
                    season="2025/2026",
                    kickoff_utc=kickoff,
                    status="finished",
                    home_team_source_id=f"{source}-home",
                    away_team_source_id=f"{source}-away",
                    home_team_canonical_id="team-home",
                    away_team_canonical_id="team-away",
                )
            ]
        )
    store.upsert_models(
        [
            XGRecord(
                source="understat",
                match_canonical_id="canonical-a",
                team_canonical_id="team-home",
                xg=1.25,
            )
        ]
    )

    with pytest.raises(ValueError, match="multiple cross-source identity candidates"):
        resolver.resolve_match(
            source="source-c",
            source_id="c-id",
            competition="Premier League",
            season="2025/2026",
            kickoff_utc=kickoff,
            home_team_canonical_id="team-home",
            away_team_canonical_id="team-away",
        )

    assert store.resolve_canonical_id("match", "source-c", "c-id") is None
    assert store.conn.execute(
        "SELECT match_canonical_id, xg FROM xg_records"
    ).fetchone() == ("canonical-a", 1.25)
    store.close()


def test_match_upsert_rejects_immutable_identity_changes(
    tmp_path: Path,
) -> None:
    store = DuckDBStore(tmp_path / "immutable-match-identity.duckdb")
    original = Match(
        canonical_id="canonical-fixture",
        source="source-a",
        source_id="source-a-id",
        competition="Premier League",
        season="2025/2026",
        kickoff_utc=datetime(2025, 9, 20, 14, tzinfo=timezone.utc),
        status="finished",
        home_team_source_id="home-id",
        away_team_source_id="away-id",
        home_team_canonical_id="team-home",
        away_team_canonical_id="team-away",
    )
    store.upsert_models([original])

    with pytest.raises(ValueError, match="Immutable fixture identity conflict"):
        store.upsert_models(
            [
                original.model_copy(
                    update={"competition": "Championship", "canonical_id": "other-id"}
                )
            ]
        )

    assert store.conn.execute(
        "SELECT canonical_id, competition FROM matches"
    ).fetchone() == ("canonical-fixture", "Premier League")
    store.close()


def test_child_records_cannot_reference_missing_matches(tmp_path: Path) -> None:
    store = DuckDBStore(tmp_path / "orphan-child.duckdb")

    with pytest.raises(ValueError, match="missing canonical matches"):
        store.upsert_models(
            [
                XGRecord(
                    source="understat",
                    match_canonical_id="missing-fixture",
                    team_canonical_id="team-home",
                    xg=1.1,
                )
            ]
        )

    assert store.table_row_count("xg_records") == 0
    store.close()


def test_understat_requires_a_unique_fixture_candidate(tmp_path: Path) -> None:
    store = DuckDBStore(tmp_path / "understat-identity.duckdb")
    ingestor = UnderstatIngestor(store, EntityResolver(store), "EPL", 2025)
    kickoff = datetime(2025, 9, 20, 14, tzinfo=timezone.utc)
    store.upsert_models(
        [
            Match(
                canonical_id="canonical-fixture",
                source="football-data.csv",
                source_id="fixture-1",
                competition="Premier League",
                season="2025/2026",
                kickoff_utc=kickoff,
                status="finished",
                home_team_source_id="home-1",
                away_team_source_id="away-1",
                home_team_canonical_id="team-home",
                away_team_canonical_id="team-away",
            )
        ]
    )
    entry = {"date": "2025-09-20 15:00:00", "h_a": "h"}

    assert ingestor._resolve_match("team-home", "Home", entry) == "canonical-fixture"

    store.upsert_models(
        [
            Match(
                canonical_id="duplicate-candidate",
                source="another-feed",
                source_id="fixture-2",
                competition="Premier League",
                season="2025/2026",
                kickoff_utc=kickoff + timedelta(minutes=30),
                status="finished",
                home_team_source_id="home-2",
                away_team_source_id="away-2",
                home_team_canonical_id="team-home",
                away_team_canonical_id="another-away",
            )
        ]
    )
    assert ingestor._resolve_match("team-home", "Home", entry) is None
    store.close()


def test_odds_api_skips_unmatched_events_without_creating_mapping(
    tmp_path: Path,
) -> None:
    store = DuckDBStore(tmp_path / "unmatched-odds-event.duckdb")
    resolver = EntityResolver(store)
    ingestor = TheOddsApiIngestor("test-key", resolver)
    ingestor.fetch = lambda **kwargs: [
        {
            "id": "odds-event-1",
            "_sport_key": "soccer_epl",
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "commence_time": "2025-09-20T14:00:00Z",
            "bookmakers": [],
        }
    ]

    result = ingestor.run(store)

    assert result.records_stored == 0
    assert "odds-event-1" in result.errors[0]
    assert store.resolve_canonical_id(
        "match", "the-odds-api", "odds-event-1"
    ) is None
    assert store.table_row_count("odds_snapshots") == 0
    store.close()


def test_football_data_kickoff_uses_uk_daylight_saving_time() -> None:
    summer = pd.Series({"Date": "20/09/25", "Time": "15:00"})
    winter = pd.Series({"Date": "20/12/25", "Time": "15:00"})

    assert _parse_kickoff(summer) == datetime(2025, 9, 20, 14, tzinfo=timezone.utc)
    assert _parse_kickoff(winter) == datetime(2025, 12, 20, 15, tzinfo=timezone.utc)


def test_team_resolution_avoids_city_only_false_match_and_reuses_mapping(
    tmp_path: Path,
) -> None:
    store = DuckDBStore(tmp_path / "team-resolution.duckdb")
    resolver = EntityResolver(store)
    store.conn.execute(
        "INSERT INTO canonical_teams "
        "(canonical_id, display_name, normalized_name) VALUES (?, ?, ?)",
        ["team_manchester_city", "Manchester City FC", "manchester city"],
    )

    first = resolver.resolve_team(
        "football-data.co.uk", "2025_Leicester City FC", "Leicester City FC"
    )
    second = resolver.resolve_team(
        "football-data.co.uk", "2025_Leicester City FC", "Leicester City FC"
    )

    assert first.status == "new"
    assert first.canonical_id != "team_manchester_city"
    assert second.status == "exact"
    assert store.table_row_count("canonical_teams") == 2
    assert store.conn.execute(
        "SELECT COUNT(*) FROM entity_review_queue WHERE status = 'pending'"
    ).fetchone()[0] == 0
    store.close()


def test_team_resolution_uses_exact_normalized_name(tmp_path: Path) -> None:
    store = DuckDBStore(tmp_path / "exact-team-resolution.duckdb")
    resolver = EntityResolver(store)
    store.conn.execute(
        "INSERT INTO canonical_teams "
        "(canonical_id, display_name, normalized_name, country, league) "
        "VALUES (?, ?, ?, ?, ?)",
        ["team_arsenal", "Arsenal FC", "arsenal", "England", "Premier League"],
    )

    result = resolver.resolve_team(
        "feed", "arsenal-id", "Arsenal FC", "England", "Premier League"
    )

    assert result.status == "exact"
    assert result.canonical_id == "team_arsenal"
    store.close()


def test_team_resolution_rejects_mappings_to_missing_canonical_teams(
    tmp_path: Path,
) -> None:
    store = DuckDBStore(tmp_path / "dangling-team-mapping.duckdb")
    resolver = EntityResolver(store)
    store.conn.execute(
        "INSERT INTO id_mappings (entity_type, source, source_id, canonical_id) "
        "VALUES ('team', 'feed', 'unknown-team', 'missing-canonical-team')"
    )

    with pytest.raises(ValueError, match="references missing canonical team"):
        resolver.resolve_team("feed", "unknown-team", "Arsenal FC")
    store.close()


def test_repeated_team_review_is_not_queued_twice(tmp_path: Path) -> None:
    store = DuckDBStore(tmp_path / "team-review.duckdb")
    resolver = EntityResolver(store)
    store.conn.execute(
        "INSERT INTO canonical_teams "
        "(canonical_id, display_name, normalized_name, country, league) "
        "VALUES (?, ?, ?, ?, ?)",
        ["team_man_utd", "Man Utd", "man utd", "England", "Premier League"],
    )

    first = resolver.resolve_team(
        "feed", "man-united", "Man United", "England", "Premier League"
    )
    second = resolver.resolve_team(
        "feed", "man-united", "Man United", "England", "Premier League"
    )

    assert first.status == "queued_for_review"
    assert second.status == "queued_for_review"
    assert store.conn.execute(
        "SELECT COUNT(*) FROM entity_review_queue WHERE status = 'pending'"
    ).fetchone()[0] == 1
    store.conn.execute(
        """
        INSERT INTO entity_review_queue
            (review_id, entity_type, source, source_id, candidate_name,
             candidate_canonical_id, candidate_display_name, match_score)
        SELECT 'duplicate-review', entity_type, source, source_id, candidate_name,
               candidate_canonical_id, candidate_display_name, match_score
        FROM entity_review_queue
        WHERE entity_type = 'team' AND source = 'feed' AND source_id = 'man-united'
          AND status = 'pending'
        LIMIT 1
        """
    )
    resolver.resolve_team(
        "feed", "man-united", "Man United", "England", "Premier League"
    )
    assert store.conn.execute(
        "SELECT status, COUNT(*) FROM entity_review_queue "
        "WHERE source = 'feed' AND source_id = 'man-united' GROUP BY status ORDER BY status"
    ).fetchall() == [("pending", 1), ("superseded", 1)]
    store.close()


def test_engsoccerdata_ingestion_upserts_teams_and_matches(
    tmp_path: Path,
) -> None:
    store = DuckDBStore(tmp_path / "engsoccerdata.duckdb")
    ingestor = EngSoccerDataIngestor(
        store,
        EntityResolver(store),
        seasons=[2020],
    )
    raw = pd.DataFrame(
        [
            {
                "Date": "2020-09-12",
                "Season": 2020,
                "home": "Leicester City",
                "visitor": "Manchester United",
                "hgoal": 2,
                "vgoal": 1,
                "result": "H",
            },
            {
                "Date": "2020-09-19",
                "Season": 2020,
                "home": "Manchester United",
                "visitor": "Leicester City",
                "hgoal": 1,
                "vgoal": 1,
                "result": "D",
            },
        ]
    )
    ingestor.fetch = lambda: raw

    first = ingestor.run()
    second = ingestor.run()

    assert first.errors == []
    assert second.errors == []
    assert store.table_row_count("matches") == 2
    assert store.table_row_count("teams") == 2
    assert {
        row[0]
        for row in store.conn.execute("SELECT source_id FROM matches").fetchall()
    } == {
        "Leicester_City_Manchester_United_2020-09-12",
        "Manchester_United_Leicester_City_2020-09-19",
    }
    store.close()


def test_engsoccerdata_blocks_fixtures_with_unresolved_teams(
    tmp_path: Path,
) -> None:
    store = DuckDBStore(tmp_path / "engsoccerdata-unresolved-team.duckdb")
    resolver = EntityResolver(store)
    _add_ambiguous_arsenal_candidates(store)
    ingestor = EngSoccerDataIngestor(store, resolver, seasons=[2020])
    raw = pd.DataFrame(
        [
            {
                "Date": "2020-09-12",
                "Season": 2020,
                "home": "Arsenal",
                "visitor": "Chelsea",
                "hgoal": 2,
                "vgoal": 1,
                "result": "H",
            }
        ]
    )
    ingestor.fetch = lambda: raw

    result = ingestor.run()

    assert result.records_stored == 0
    assert "Cannot import fixtures until all teams resolve" in result.errors[0]
    assert store.table_row_count("matches") == 0
    assert store.table_row_count("teams") == 0
    store.close()


def test_football_data_org_blocks_fixtures_with_unresolved_teams(
    tmp_path: Path,
) -> None:
    store = DuckDBStore(tmp_path / "football-data-org-unresolved-team.duckdb")
    resolver = EntityResolver(store)
    _add_ambiguous_arsenal_candidates(store)
    ingestor = FootballDataOrgIngestor("test-token", resolver)
    ingestor.fetch = lambda **kwargs: [
        {
            "id": 123,
            "utcDate": "2025-09-20T14:00:00Z",
            "status": "SCHEDULED",
            "competition": {"name": "Premier League"},
            "season": {"startDate": "2025-08-01", "endDate": "2026-05-31"},
            "homeTeam": {"id": 1, "name": "Arsenal FC"},
            "awayTeam": {"id": 2, "name": "Chelsea FC"},
        }
    ]

    result = ingestor.run(store, competition_codes=["PL"])

    assert result.records_stored == 0
    assert "Cannot import fixtures until all teams resolve" in result.errors[0]
    assert store.table_row_count("matches") == 0
    assert store.table_row_count("teams") == 0
    store.close()
