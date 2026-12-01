from datetime import datetime, timedelta, timezone
from pathlib import Path

from data_normalization.schemas import Match, OddsMarket, OddsSnapshot
from data_storage.duckdb_store import DuckDBStore
from feature_engineering.builder import FeatureBuilder
from predictions.predictions_builder import PredictionsBuilder


def _match(
    source: str,
    source_id: str,
    canonical_id: str,
    kickoff: datetime,
) -> Match:
    return Match(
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
        home_score=2,
        away_score=1,
    )


def test_fixture_views_keep_aliases_and_prefer_utc_source(tmp_path: Path) -> None:
    store = DuckDBStore(tmp_path / "fixture-view.duckdb")
    kickoff = datetime(2025, 8, 15, 19, tzinfo=timezone.utc)
    store.upsert_models(
        [
            _match("football-data.org", "api-1", "canonical-api", kickoff),
            _match(
                "football-data-csv",
                "csv-1",
                "canonical-csv-1",
                kickoff + timedelta(hours=1),
            ),
            _match(
                "football-data-csv",
                "csv-2",
                "canonical-csv-2",
                kickoff + timedelta(hours=1),
            ),
        ]
    )

    fixture = store.conn.execute(
        """
        SELECT fixture_id, representative_canonical_id, kickoff_utc,
               observation_count, source_count, canonical_id_count,
               kickoff_disagreement, kickoff_spread_minutes,
               source_key_conflict, score_conflict, status_conflict,
               feature_eligible
        FROM canonical_fixtures
        """
    ).fetchone()
    aliases = store.conn.execute(
        "SELECT canonical_id, fixture_id FROM fixture_aliases ORDER BY canonical_id"
    ).fetchall()

    assert fixture[1] == "canonical-api"
    assert fixture[2] == kickoff.replace(tzinfo=None)
    assert fixture[3:6] == (3, 2, 3)
    assert fixture[6:9] == (True, 60.0, True)
    assert fixture[9:11] == (False, False)
    assert fixture[11] is True
    assert len(aliases) == 3
    assert {row[1] for row in aliases} == {fixture[0]}
    store.close()


def test_fixture_view_excludes_ambiguous_canonical_id_aliases(tmp_path: Path) -> None:
    store = DuckDBStore(tmp_path / "ambiguous-fixture-alias.duckdb")
    kickoff = datetime(2025, 8, 15, 19, tzinfo=timezone.utc)
    store.upsert_models(
        [_match("source-a", "one", "shared-canonical-id", kickoff)]
    )
    store.conn.execute(
        """
        INSERT INTO matches (
            canonical_id, source, source_id, competition, season, kickoff_utc,
            status, home_team_source_id, away_team_source_id,
            home_team_canonical_id, away_team_canonical_id, home_score, away_score
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            "shared-canonical-id",
            "source-b",
            "two",
            "Premier League",
            "2025/2026",
            kickoff,
            "finished",
            "source-b-home",
            "source-b-away",
            "different-home",
            "different-away",
            1,
            0,
        ],
    )

    groups = store.conn.execute(
        """
        SELECT canonical_id_conflict, identity_conflict, feature_eligible
        FROM canonical_fixtures
        ORDER BY fixture_id
        """
    ).fetchall()
    aliases = store.conn.execute(
        "SELECT count(*) FROM fixture_aliases WHERE canonical_id = ?",
        ["shared-canonical-id"],
    ).fetchone()[0]

    assert groups == [(True, True, False), (True, True, False)]
    assert aliases == 0
    store.close()


def test_fixture_view_requires_a_preferred_kickoff_when_sources_disagree(
    tmp_path: Path,
) -> None:
    store = DuckDBStore(tmp_path / "unresolved-kickoff.duckdb")
    kickoff = datetime(2025, 8, 15, 19, tzinfo=timezone.utc)
    store.upsert_models(
        [
            _match("source-a", "one", "canonical-a", kickoff),
            _match(
                "source-b",
                "two",
                "canonical-b",
                kickoff + timedelta(hours=1),
            ),
        ]
    )

    row = store.conn.execute(
        "SELECT kickoff_utc, kickoff_disagreement, feature_eligible "
        "FROM canonical_fixtures"
    ).fetchone()

    assert row == (None, True, False)
    store.close()


class _FixedModel:
    def predict_proba(self, features: dict) -> tuple[float, float, float]:
        return 0.5, 0.25, 0.25


def test_feature_and_prediction_batches_return_one_row_per_fixture(
    tmp_path: Path,
) -> None:
    store = DuckDBStore(tmp_path / "fixture-model-rows.duckdb")
    kickoff = datetime(2025, 8, 15, 19, tzinfo=timezone.utc)
    store.upsert_models(
        [
            _match("football-data.org", "api-1", "canonical-api", kickoff),
            _match(
                "football-data-csv",
                "csv-1",
                "canonical-csv-1",
                kickoff + timedelta(hours=1),
            ),
            _match(
                "football-data-csv",
                "csv-2",
                "canonical-csv-2",
                kickoff + timedelta(hours=1),
            ),
        ]
    )
    store.upsert_models(
        [
            OddsSnapshot(
                source="odds-source",
                match_canonical_id=canonical_id,
                bookmaker="bookmaker",
                market=OddsMarket.MATCH_1X2,
                selection="home",
                price_decimal=2.0,
                captured_at=kickoff - timedelta(days=1),
                is_closing=True,
            )
            for canonical_id in ("canonical-api", "canonical-csv-1")
        ]
    )

    feature_builder = FeatureBuilder(store)
    fixture_id = store.conn.execute(
        "SELECT fixture_id FROM canonical_fixtures"
    ).fetchone()[0]
    feature = feature_builder.build("canonical-csv-2")
    matrix = feature_builder.build_matrix("Premier League", "2025/2026")
    predictions = PredictionsBuilder(store, _FixedModel()).predict_all(
        "Premier League", "2025/2026"
    )

    assert feature["fixture_id"] == fixture_id
    assert feature["match_canonical_id"] == "canonical-api"
    assert feature["odds_closing_1x2_home"] == 2.0
    assert len(matrix) == 1
    assert matrix["fixture_id"].nunique() == 1
    assert len(predictions) == 1
    assert predictions["fixture_id"].iloc[0] == fixture_id
    store.close()
