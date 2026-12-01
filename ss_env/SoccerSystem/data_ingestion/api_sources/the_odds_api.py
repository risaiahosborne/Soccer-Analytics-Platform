"""
The Odds API ingestor.

Docs: https://the-odds-api.com/liveapi/guides/v4/
Auth: query param apiKey=<key>
Free tier: ~500 credits/month. Cost per call = (# markets) x (# regions).
A single h2h-only, single-region call costs 1 credit. If no events are
returned, the call does NOT count against quota (per their docs), so
testing during an off-season window is "free" even if it comes back empty.

SECURITY: same pattern as the football-data.org ingestor — the API key
is read from an environment variable (ODDS_API_KEY), never hardcoded.

IMPORTANT CAVEAT: this endpoint only returns upcoming/in-play events,
not historical/finished ones. If you query a league that's between
seasons, you'll legitimately get zero events back — that's expected,
not a bug (see the football-data.org off-season issue we hit earlier).
The smoke test below defaults to the World Cup, which should have live
fixtures right now (June 2026) regardless of domestic league season
timing.

CROSS-SOURCE MATCH LINKING: event IDs remain source-local. Odds are linked
only to a unique existing fixture with matching competition, season,
ordered canonical teams, and kickoff within 90 minutes. Unmatched events
are skipped rather than creating orphan odds rows.

CLOSING LINE HEURISTIC: if a snapshot is captured within 1 hour of
kickoff, it's flagged is_closing=True. This is approximate — true CLV
analysis wants the actual last line before kickoff, which means running
this ingestor repeatedly (e.g. via a scheduler) and keeping the last
snapshot per match, not just running it once.

Dependencies: pip install requests
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

import requests

from ss_env.SoccerSystem.data_ingestion.base import Ingestor, IngestionResult
from ss_env.SoccerSystem.data_normalization.schemas import OddsSnapshot, OddsMarket
from ss_env.SoccerSystem.entity_resolution.id_mapper import EntityResolver

logger = logging.getLogger(__name__)

BASE_URL = "https://api.the-odds-api.com/v4"

_MARKET_MAP = {
    "h2h": OddsMarket.MATCH_1X2,
    "totals": OddsMarket.OVER_UNDER,
    "spreads": OddsMarket.ASIAN_HANDICAP,
    "btts": OddsMarket.BTTS,
}

_COMPETITION_MAP = {
    "soccer_epl": "Premier League",
    "soccer_england_championship": "Championship",
    "soccer_spain_la_liga": "La Liga",
    "soccer_germany_bundesliga": "Bundesliga",
    "soccer_italy_serie_a": "Serie A",
    "soccer_france_ligue_one": "Ligue 1",
}
_SUPPORTED_COMPETITIONS = set(_COMPETITION_MAP.values())


def _competition_for_event(event: dict[str, Any]) -> str | None:
    sport_key = event.get("_sport_key")
    if sport_key in _COMPETITION_MAP:
        return _COMPETITION_MAP[sport_key]
    title = event.get("sport_title")
    if not title:
        return None
    aliases = {
        "epl": "Premier League",
        "english premier league": "Premier League",
        "english championship": "Championship",
        "la liga": "La Liga",
        "serie a": "Serie A",
        "ligue 1": "Ligue 1",
    }
    competition = aliases.get(title.strip().casefold(), title.strip())
    return competition if competition in _SUPPORTED_COMPETITIONS else None


def _season_for_kickoff(kickoff: datetime) -> str:
    kickoff_utc = (
        kickoff.astimezone(timezone.utc)
        if kickoff.tzinfo is not None
        else kickoff.replace(tzinfo=timezone.utc)
    )
    start_year = kickoff_utc.year if kickoff_utc.month >= 7 else kickoff_utc.year - 1
    return f"{start_year}/{start_year + 1}"


def _map_selection(market_key: str, outcome_name: str, home_team: str, away_team: str) -> str:
    if market_key == "h2h":
        if outcome_name == home_team:
            return "home"
        if outcome_name == away_team:
            return "away"
        return "draw"
    if market_key == "totals":
        return outcome_name.lower()  # "over" / "under"
    if market_key == "spreads":
        return "home" if outcome_name == home_team else "away"
    return outcome_name.lower()


class TheOddsApiIngestor(Ingestor):
    source_name = "the-odds-api"

    def __init__(self, api_key: str, resolver: EntityResolver):
        if not api_key:
            raise ValueError("api_key is required (set ODDS_API_KEY)")
        self.api_key = api_key
        self.resolver = resolver
        self._skipped_event_ids: list[str] = []

    def fetch(
        self,
        sport_keys: list[str],
        regions: str = "uk",
        markets: str = "h2h",
    ) -> list[dict[str, Any]]:
        all_events: list[dict[str, Any]] = []
        for sport_key in sport_keys:
            url = f"{BASE_URL}/sports/{sport_key}/odds"
            params = {
                "apiKey": self.api_key,
                "regions": regions,
                "markets": markets,
                "oddsFormat": "decimal",
            }
            resp = requests.get(url, params=params, timeout=20)
            resp.raise_for_status()
            events = resp.json()
            for e in events:
                e["_sport_key"] = sport_key
            all_events.extend(events)
        return all_events

    def transform(self, raw_records: list[dict[str, Any]], store=None) -> list[OddsSnapshot]:
        out: list[OddsSnapshot] = []
        self._skipped_event_ids = []
        now = datetime.now(timezone.utc)

        for event in raw_records:
            home_team = event.get("home_team", "")
            away_team = event.get("away_team", "")
            commence_time = datetime.fromisoformat(event["commence_time"].replace("Z", "+00:00"))

            home_canonical = self.resolver.resolve_team(
                source=self.source_name, source_id=home_team, name=home_team,
            ).canonical_id
            away_canonical = self.resolver.resolve_team(
                source=self.source_name, source_id=away_team, name=away_team,
            ).canonical_id
            competition = _competition_for_event(event)
            season = _season_for_kickoff(commence_time)

            match_canonical_id = self._resolve_match_canonical_id(
                store,
                home_canonical,
                away_canonical,
                commence_time,
                event["id"],
                competition,
                season,
            )
            if match_canonical_id is None:
                event_id = str(event.get("id", "<unknown>"))
                self._skipped_event_ids.append(event_id)
                logger.warning(
                    "Skipping odds event %s: no unique existing fixture match",
                    event_id,
                )
                continue

            hours_to_kickoff = abs((commence_time - now).total_seconds()) / 3600.0
            is_closing = hours_to_kickoff <= 1.0

            for bookmaker in event.get("bookmakers", []):
                last_update = bookmaker.get("last_update")
                captured_at = (
                    datetime.fromisoformat(last_update.replace("Z", "+00:00"))
                    if last_update else now
                )
                for market in bookmaker.get("markets", []):
                    market_key = market.get("key", "h2h")
                    odds_market = _MARKET_MAP.get(market_key)
                    if odds_market is None:
                        continue  # unmapped market type; skip rather than guess
                    for outcome in market.get("outcomes", []):
                        out.append(OddsSnapshot(
                            source=self.source_name,
                            match_canonical_id=match_canonical_id,
                            bookmaker=bookmaker.get("key", "unknown"),
                            market=odds_market,
                            selection=_map_selection(market_key, outcome.get("name", ""), home_team, away_team),
                            line=outcome.get("point"),
                            price_decimal=outcome["price"],
                            captured_at=captured_at,
                            is_closing=is_closing,
                        ))
        return out

    def _resolve_match_canonical_id(
        self,
        store,
        home_canonical,
        away_canonical,
        kickoff,
        event_id,
        competition,
        season,
    ) -> Optional[str]:
        if (
            store is None
            or home_canonical is None
            or away_canonical is None
            or competition is None
            or season is None
        ):
            return None

        match_canonical_id = self.resolver.resolve_match(
            source=self.source_name,
            source_id=str(event_id),
            competition=competition,
            season=season,
            kickoff_utc=kickoff,
            home_team_canonical_id=home_canonical,
            away_team_canonical_id=away_canonical,
            create_if_missing=False,
        )
        if match_canonical_id is None:
            return None
        exists = store.conn.execute(
            "SELECT EXISTS(SELECT 1 FROM matches WHERE canonical_id = ?)",
            [match_canonical_id],
        ).fetchone()[0]
        return match_canonical_id if exists else None

    def run(self, store, **kwargs) -> IngestionResult:
        """Overridden: transform() needs `store` for the cross-source match lookup."""
        try:
            raw = self.fetch(**kwargs)
        except Exception as e:
            logger.exception("fetch failed for %s", self.source_name)
            return IngestionResult(source=self.source_name, records_fetched=0,
                                    records_stored=0, errors=[f"fetch: {e}"])

        raw = self.validate_raw(raw)

        try:
            snapshots = self.transform(raw, store=store)
        except Exception as e:
            logger.exception("transform failed for %s", self.source_name)
            return IngestionResult(source=self.source_name, records_fetched=len(raw),
                                    records_stored=0, errors=[f"transform: {e}"])

        stored = 0
        errors: list[str] = []
        if self._skipped_event_ids:
            errors.append(
                "Skipped odds events without a unique existing fixture: "
                + ", ".join(self._skipped_event_ids)
            )
        if snapshots:
            try:
                stored = store.upsert_models(snapshots)
            except Exception as e:
                logger.exception("store failed for %s", self.source_name)
                errors.append(f"store: {e}")

        return IngestionResult(
            source=self.source_name,
            records_fetched=len(raw),
            records_stored=stored,
            errors=errors,
        )


if __name__ == "__main__":
    import os
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from data_storage.duckdb_store import DuckDBStore

    api_key = os.environ.get("ODDS_API_KEY")
    if not api_key:
        print("Set ODDS_API_KEY as an environment variable first, e.g.:")
        print(r"  set ODDS_API_KEY=your_key_here   (Command Prompt)")
        sys.exit(1)

    store = DuckDBStore("ss_env/SoccerSystem/data/soccer_smoketest.duckdb")
    resolver = EntityResolver(store)
    ingestor = TheOddsApiIngestor(api_key=api_key, resolver=resolver)

    # World Cup, h2h, one region -> cheapest possible test call (1 credit if
    # events exist, 0 credits if the call returns empty)
    result = ingestor.run(store, sport_keys=["soccer_epl"], regions="uk", markets="h2h,totals,btts")
    print(result)

    print("Total odds snapshots in store:", store.table_row_count("odds_snapshots"))
    store.close()