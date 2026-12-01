
Project Status Audit.

Soccer Analytics Platform - Status Audit

✅ Working
⚠ Partially Working
❌ Broken
❓ Unknown

Data Layer
Component	Status	Notes
DuckDB Store	✅ Working	Core tables created
Teams Table	✅	Exists in storage layer
Players Table	✅	Exists in storage layer
Matches Table	✅	Exists in storage layer
Odds Snapshots	✅	Exists in storage layer
Future Fixtures	⚠	Schema recently changed

Entity Resolution
Component	Status	Notes
Team Resolution	✅	Canonical IDs implemented
Player Resolution	✅	Exists in project	
ID Mappings	✅	Mapping layer exists
Manual Overrides	❓	Verify implementation

Feature Engineering
Component	Status	Notes
Feature Builder	✅	Previously working
Rolling Features	✅	Implemented
Squad Values	✅	Implemented
Odds Features	✅	Implemented
Weather Features	✅	Verify still connected

Model Training
Component	Status	Note
Result Model	✅	Prediction succeeded recently
BTTS Model	✅	Prediction succeeded recently
Over/Under Model	✅	Prediction succeeded recently
Training Pipeline	⚠	Needs review after schema changes
Backtesting	?

Prediction Engine
Component	Status	Notes
Fixture Loading	⚠	Future fixture schema changing
Feature Generation	⚠	Needs audit
Prediction Generation	✅	Recently produced outputs
EV Calculation	✅	Working
Kelly Calculation	✅	Working
Predictions Table	⚠	Recently modified

Dashboard
Component	Status	NotesStreamlit App	?	
Prediction View	?	
Historical Results	?	
Backtesting View	?	


Copy and paste this into the AI that will inspect your repository:

***

# Soccer Analytics Platform: Data Integrity Audit and Repair

## Objective

Audit and repair the existing Soccer Analytics Platform before adding features, retraining models, or trusting backtest results.

Recent database checks revealed inflated match counts, duplicate fixture observations, incomplete team resolution, and possible timestamp inconsistencies. Inspect the code and database to identify the causes, implement the smallest safe fixes, and verify the result.

Do not assume the README or learning log accurately describes the current implementation. Treat the findings below as observed database output; treat the proposed causes as hypotheses until verified.

## Environment and project conventions

Working application directory:

```bash
cd /workspaces/Soccer-App-1/ss_env/SoccerSystem
```

Use:

```bash
python3
```

For application imports:

```bash
export PYTHONPATH=/workspaces/Soccer-App-1/ss_env/SoccerSystem
```

Database:

```text
data/soccer_smoketest.duckdb
```

Important conventions:

- Use `DuckDBStore.conn`, not `store.con`.
- The ingestion base class is `Ingestor`, not `BaseIngestor`.
- The match competition column is `competition`, not `league`.
- Canonical team columns are `home_team_canonical_id` and `away_team_canonical_id`.
- Locate the Git repository root with `git rev-parse --show-toplevel`.
- The requirements file is documented as being at the repository root, not necessarily the application directory.
- Do not install `understatapi`; previous attempts failed in this environment, and the project has its own scraper logic.
- Do not suppress training diagnostics with `2>/dev/null`.
- Do not upgrade dependencies as part of this repair unless a specific compatibility issue requires it.

## Safety requirements

1. Begin with read-only inspection.
2. Inspect Git status and preserve existing uncommitted changes.
3. Before any database writes, create and verify a consistent backup with database writers stopped or otherwise safely coordinated.
4. Do not delete or rebuild the database as a shortcut.
5. Do not delete duplicate match rows before tracing dependent records.
6. Do not blindly shift all timestamps by one hour.
7. Do not treat canonical IDs as proof that two records represent different fixtures.
8. Preserve source provenance when consolidating fixture identity.
9. Explain the proposed data changes and obtain approval before destructive or bulk updates.
10. Report commands, files changed, tests run, and verification output. Do not claim success without checking it.

## Current database counts

```text
matches: 3040
teams: 45
xg_records: 4948
odds_snapshots: 50208
squad_valuations: 677
weather_records: 1
player_ratings: 0
```

## Observed match coverage

| Competition | Season | Source | Rows |
|---|---|---|---:|
| Premier League | 2020/2021 | engsoccerdata | 380 |
| Premier League | 2021/2022 | engsoccerdata | 380 |
| Premier League | 2023/2024 | football-data.org | 380 |
| Premier League | 2024/2025 | football-data.org | 380 |
| Premier League | 2025/2026 | football-data-csv | 1,140 |
| Premier League | 2025/2026 | football-data.org | 380 |

All match rows have status `finished`, and none have missing home or away scores.

Interpretation:

- Five season labels are represented.
- 2022/2023 is absent.
- 2026/2027 is absent.
- 2025/2026 contains 1,520 rows, including 1,140 from the CSV source.
- Do not infer eight seasons from `3040 / 380`.
- Do not assume the other season groups are complete and unique merely because each has 380 rows.

### Observed timestamp boundaries

```text
2020/2021, engsoccerdata:
2020-09-12 15:00:00 through 2021-05-23 15:00:00

2021/2022, engsoccerdata:
2021-08-13 15:00:00 through 2022-05-22 15:00:00

2023/2024, football-data.org:
2023-08-11 19:00:00 through 2024-05-19 15:00:00

2024/2025, football-data.org:
2024-08-16 19:00:00 through 2025-05-25 15:00:00

2025/2026, football-data-csv:
2025-08-15 20:00:00 through 2026-05-24 16:00:00

2025/2026, football-data.org:
2025-08-15 19:00:00 through 2026-05-24 15:00:00
```

The one-hour differences suggest a possible timezone interpretation issue, but this is unconfirmed. Inspect individual fixtures and timestamp parsing across the season, including daylight-saving transitions.

Investigate whether historical `engsoccerdata` kickoff times are genuine times or placeholders. Do not invent precise times where the source only supplies dates.

## Observed identity problems

```text
Total match rows:                  3040
Distinct match canonical IDs:     2660
Missing match canonical IDs:         0
Missing home canonical team IDs:     57
Missing away canonical team IDs:     57
Distinct canonical teams used:       27
```

The 57 missing home IDs and 57 missing away IDs may overlap. Determine the actual number of affected rows.

Repeated canonical match IDs were found across two sources.

Some groups with identical:

```text
competition
kickoff_utc
home_team_canonical_id
away_team_canonical_id
```

contain four rows across two sources.

For example:

```text
competition: Premier League
kickoff_utc: 2025-10-26 14:00:00
home_team_canonical_id: team_acd2fcee48bf
away_team_canonical_id: team_472f8f83ce67
row_count: 4
source_count: 2
```

Therefore:

- Cross-source fixture overlap exists.
- At least one source has multiple observations within those four-row groups.
- Deduplicating only on `canonical_id` will not necessarily resolve all fixture duplication.
- The reason for the 1,140 CSV rows is not yet known.

Hypotheses to test:

1. Repeat imports generate different source IDs.
2. Repeat imports generate different canonical IDs.
3. Multiple seasons were assigned the same season label.
4. Multiple ingestion paths insert overlapping fixtures.
5. Timestamp or team-resolution differences destabilize identity generation.

Do not present any hypothesis as the confirmed cause until supported by code and row-level evidence.

## Relevant schemas

### `matches`

```text
canonical_id                 VARCHAR, nullable
source                       VARCHAR, primary key component
source_id                    VARCHAR, primary key component
competition                  VARCHAR, not null
season                       VARCHAR, not null
kickoff_utc                  TIMESTAMP, not null
status                       VARCHAR, not null
home_team_source_id          VARCHAR, not null
away_team_source_id          VARCHAR, not null
home_score                   INTEGER, nullable
away_score                   INTEGER, nullable
venue_name                   VARCHAR, nullable
referee                      VARCHAR, nullable
matchday                     INTEGER, nullable
ingested_at                  TIMESTAMP, nullable
home_team_canonical_id       VARCHAR, nullable
away_team_canonical_id       VARCHAR, nullable
```

The primary key is `(source, source_id)`, not `canonical_id`.

### `xg_records`

```text
source                       VARCHAR, primary key component
match_canonical_id           VARCHAR, primary key component
team_canonical_id            VARCHAR, primary key component
xg                           DOUBLE
npxg                         DOUBLE
xga                          DOUBLE
shots                        INTEGER
shots_on_target              INTEGER
possession_pct               DOUBLE
ingested_at                  TIMESTAMP
```

### `odds_snapshots`

```text
source                       VARCHAR, primary key component
match_canonical_id           VARCHAR, primary key component
bookmaker                    VARCHAR, primary key component
market                       VARCHAR, primary key component
selection                    VARCHAR, primary key component
line                         DOUBLE, nullable
price_decimal                DOUBLE, not null
captured_at                  TIMESTAMP, primary key component
is_opening                   BOOLEAN
is_closing                   BOOLEAN
```

### `squad_valuations`

```text
source                       VARCHAR, primary key component
player_canonical_id          VARCHAR, primary key component
team_canonical_id            VARCHAR
market_value                 DOUBLE, not null
currency                     VARCHAR, not null
valuation_date               DATE, primary key component
ingested_at                  TIMESTAMP
```

Inspect the full schema and repository for additional tables or files referencing match canonical IDs. Do not assume the tables above are the only dependencies.

## Phase 1: Diagnose before modifying

Inspect:

- CSV and historical-data ingestors.
- Football-data.org ingestor.
- Match canonical-ID generation.
- Source-ID generation.
- Entity resolution and team alias mapping.
- Database insertion/upsert logic and migrations.
- Timestamp parsing and timezone handling.
- Feature-builder joins.
- Trainer dataset construction and chronological splitting.

Produce a concise diagnosis supported by representative rows and code locations.

Answer:

1. Why does the CSV source contain 1,140 rows under 2025/2026?
2. How many distinct real fixtures can be established per season?
3. Which records represent the same fixture, and which are conflicting or uncertain?
4. Which source team identifiers are unresolved?
5. Are different match IDs used for the same fixture in related tables?
6. Are any xG or odds records orphaned?
7. Are joins multiplying match or feature rows?
8. Is re-running ingestion idempotent?
9. Do model inputs currently contain repeated fixtures?

## Phase 2: Propose and implement a safe repair

Use the existing architecture where practical. Avoid an unnecessary rewrite.

The intended outcome is:

```text
Raw source observations
        ↓
Verified source-to-fixture identity mapping
        ↓
One authoritative fixture record per modeling example
        ↓
Features, training, predictions, and backtesting
```

This may be implemented through existing tables, an identity mapping, a verified view, or another minimal design consistent with the repository.

Requirements:

- Preserve provenance.
- Define explicit conflict-resolution rules.
- Resolve missing team identities through verified aliases or mappings.
- Normalize timestamps according to each source’s actual semantics.
- Keep uncertain matches separate for review rather than forcing merges.
- Trace and remap related records when fixture IDs change.
- Resolve child-record key collisions explicitly; do not silently overwrite or discard them.
- Fix ingestion so the problem does not recur.
- Make migrations repeatable and reviewable.
- Provide before-and-after counts and an audit trail for merged identities.

## Phase 3: Verify data integrity and regression behavior

Add or update tests for:

- Re-ingesting the same input without increasing logical fixture counts.
- Stable source and canonical identity generation.
- Cross-source fixture matching.
- Season-label correctness.
- Timestamp normalization, including daylight-saving cases where applicable.
- Missing canonical team-ID detection.
- Child-record referential checks.
- One modeling row per intended fixture.
- Joins that do not unexpectedly multiply rows.

A legitimate new odds observation may increase snapshot counts. Distinguish new observations from accidental replay duplication when defining idempotency.

Report:

- Raw source-observation counts.
- Authoritative fixture counts by season.
- Unresolved and conflicting records.
- Missing team-ID counts.
- Orphan counts.
- Related-data coverage.
- Test results.
- Any remaining limitations.

## Phase 4: Re-audit modeling after data repair

The old learning log contains conflicting model conclusions:

- One entry says LightGBM wins all three targets.
- Another says LogisticRegression performs best.

Do not choose a winner from those notes. Reproduce the comparison.

The previous chronology fix changed:

```python
sort_values("kickoff_hour")
```

to:

```python
sort_values("matchday")
```

Inspect this carefully. Round numbers can repeat between seasons. Use verified chronological ordering and explicit evaluation boundaries.

Check that:

- Rolling features exclude the target match.
- The target match’s final shots or scores are not prediction inputs.
- Preprocessing and calibration are fitted only on permitted training data.
- Valuations and odds are available at the simulated prediction time.
- Historical weather observations are not represented as pre-match forecasts.
- Duplicate fixtures cannot cross training and evaluation boundaries.
- Existing exposure to 2025/2026 during model development is disclosed rather than calling it an untouched holdout.

The project uses shots-based proxies from CSV data. Clearly distinguish these from genuine provider-supplied xG.

Treat prior accuracy, ROI, and betting conclusions as provisional until data integrity and evaluation are verified. Do not recommend live betting from the previous three-bet result.

## Phase 5: Update documentation

After verification, update the README and learning log to reflect:

- Actual source status.
- Verified season and fixture coverage.
- Correct environment/setup commands.
- Actual models and dependencies.
- Dashboard status and real entry point, if implemented.
- Existing quality checks.
- Reproducible evaluation procedure.
- Known timestamp and data-availability limitations.
- Date and Git commit of the verified run.

The old documentation says the dashboard is available, while the learning log says it has not started. Verify the code before deciding which is accurate.

## Required final report

Provide:

1. Confirmed root causes, with evidence.
2. Files changed and the purpose of each change.
3. Backup and migration details.
4. Before-and-after database counts.
5. Tests and exact verification commands.
6. Unresolved issues and quarantined records.
7. Whether the dataset is ready for chronological model evaluation.
8. Whether current-season ingestion remains necessary.

Start with read-only inspection and report the diagnosis before proposing database modifications.

---