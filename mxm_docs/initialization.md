
# MXM PySystemTrade — Data Initialisation

**Status:** In progress  
**Environment:** `mxm-dev`  
**Repository:** `moneyexmachina/mxm-pysystemtrade`  
**Initialisation started:** 23 November 2026

This document records the initialisation of PySystemTrade's data stores for MXM, including authoritative sources, import procedures, validation, and reproducibility.

Infrastructure and application installation prerequisites are documented separately in [prerequisites.md](prerequisites.md).

## 1. Instrument specifications and spread costs

**Status: Complete — 23 November 2026**

### 1.1 Architecture and data authority

PySystemTrade distinguishes between two categories of instrument-related data:

1. **Instrument specifications:** Static instrument metadata, read directly from a version-controlled CSV file in both simulation and production.
2. **Spread costs:** Initial estimates supplied by a CSV file and imported into MongoDB for production use.

The resulting data flow is:

```text
instrumentconfig.csv
    └── csvFuturesInstrumentData
            ├── Simulation
            └── Production

spreadcosts.csv
    ├── csvSpreadCostData
    │       └── CSV simulation
    │
    └── repocsv_spread_costs.py
            └── MongoDB: spread_costs
                    ├── Database simulation
                    └── Production
```

Importantly, **instrument specifications are not migrated into MongoDB**. Their CSV file remains the authoritative source.

This is confirmed in:

- [`sysproduction/data/production_data_objects.py`](../sysproduction/data/production_data_objects.py)
- [`sysdata/sim/db_futures_sim_data.py`](../sysdata/sim/db_futures_sim_data.py)

Both register `csvFuturesInstrumentData` for instrument metadata and `mongoSpreadCostData` for database-backed spread costs.

### 1.2 Instrument specifications

**Authoritative source:**

[`data/futures/csvconfig/instrumentconfig.csv`](../data/futures/csvconfig/instrumentconfig.csv)

[Upstream PySystemTrade source](https://github.com/pst-group/pysystemtrade/blob/develop/data/futures/csvconfig/instrumentconfig.csv)

This file defines the superset of instruments supported by PySystemTrade. Its presence does not imply that an instrument is currently traded, has historical prices, or has valid broker mappings.

The CSV fields are:

| Field | Meaning |
|---|---|
| `Instrument` | Unique PySystemTrade instrument code |
| `Description` | Human-readable instrument description |
| `Pointsize` | Futures contract price multiplier |
| `Currency` | Contract currency |
| `AssetClass` | Asset-class classification |
| `PerBlock` | Commission per contract |
| `Percentage` | Proportional commission |
| `PerTrade` | Fixed commission per trade |
| `Region` | Geographic classification |

The instrument specification therefore includes both contract metadata and commission assumptions.

**Runtime implementation:**

[`sysdata/csv/csv_instrument_data.py`](../sysdata/csv/csv_instrument_data.py)

Class: `csvFuturesInstrumentData`

**MXM initialisation:**

No database migration is necessary.

The checked-out CSV is retained as the authoritative instrument-specification source, with changes governed through Git.

The initial inventory contains **586 unique instrument codes**.

Validation:

```bash
cd ~/mxm-pysystemtrade

.venv/bin/python - <<'PY'
from sysdata.csv.csv_instrument_data import csvFuturesInstrumentData

data = csvFuturesInstrumentData()
instruments = data.get_all_instrument_data_as_df()

assert instruments.index.is_unique

print(f"OK: {len(instruments)} unique instrument specifications")
print("Example:", instruments.loc["BUND"].to_dict())
PY
```

**Result:** Instrument specifications are accessible through PySystemTrade's native CSV data-access class.

### 1.3 Spread costs

**Initial source:**

[`data/futures/csvconfig/spreadcosts.csv`](../data/futures/csvconfig/spreadcosts.csv)

[Upstream PySystemTrade source](https://github.com/pst-group/pysystemtrade/blob/develop/data/futures/csvconfig/spreadcosts.csv)

The CSV contains:

| Field | Meaning |
|---|---|
| `Instrument` | PySystemTrade instrument code |
| `SpreadCost` | Expected slippage in futures price units |

`SpreadCost` generally represents the expected cost of crossing half the bid-ask spread, expressed in the instrument's price units.

For a transaction of `n` contracts with point-value multiplier `M`:

```text
Slippage cost = abs(n) × SpreadCost × M
```

This is distinct from the commissions specified in `instrumentconfig.csv`.

Unlike contract specifications, spread costs are mutable estimates of market execution conditions. They should be periodically reviewed and updated using more recent observations.

**Production storage:**

- MongoDB database: `mxm_pysystemtrade`
- Collection: `spread_costs`
- Instrument identifier: `instrument_code`
- Cost field: `cost_price_units`

Example logical document:

```json
{
  "instrument_code": "BUND",
  "cost_price_units": 0.0052
}
```

MongoDB also assigns an internal `_id`.

**Runtime implementation:**

[`sysdata/mongodb/mongo_spread_costs.py`](../sysdata/mongodb/mongo_spread_costs.py)

Class: `mongoSpreadCostData`

### 1.4 Initial data audit

Before seeding MongoDB, the two CSV files were inspected through PySystemTrade's own data-access classes.

Results:

| Measure | Count |
|---|---:|
| Unique instrument specifications | 586 |
| Unique spread-cost records | 581 |
| Spread costs equal to zero | 269 |
| Instruments without spread-cost entries | 7 |
| Spread-cost entries without instrument specifications | 2 |

Instruments missing spread-cost entries:

```text
30YRCONF
30YRJUMBO
BONO10
BONO3
CETES
IRON-HK
USIRS5ERIS_SOFR
```

Unmatched spread-cost entries:

```text
ETHRR
STERLING3
```

These discrepancies were retained unchanged to preserve upstream data semantics.

Zero spread costs are not necessarily economically realistic. Missing spread costs default to zero in PySystemTrade's MongoDB data-access implementation, with a warning.

The database's `spread_costs` collection was confirmed empty before initialisation.

### 1.5 MongoDB initialisation

**Initialisation script:**

[`sysinit/futures/repocsv_spread_costs.py`](../sysinit/futures/repocsv_spread_costs.py)

The script reads from `csvSpreadCostData` and writes to `mongoSpreadCostData`.

It distinguishes three cases:

1. New instruments: insert their spread costs.
2. Existing instruments: compare values and optionally update them.
3. Removed instruments: optionally delete records absent from the CSV.

Consequently, this is an interactive reconciliation utility, not merely a one-time import script.

For the initial empty database, only the first case applied.

**Execution on `mxm-dev`:**

```bash
cd ~/mxm-pysystemtrade

.venv/bin/python -m sysinit.futures.repocsv_spread_costs
```

At the bulk-addition prompt:

```text
Check when adding new instruments? (say no if doing in bulk)
```

Answer:

```text
n
```

This imports the initial CSV values without individual confirmation.

**Result:**

All **581 spread-cost records** were imported successfully into the `mxm_pysystemtrade.spread_costs` collection.

No existing spread-cost records were overwritten or deleted.

### 1.6 Post-initialisation verification

The initialisation was verified by reading the persisted data through the native MongoDB data-access class and comparing it with the original CSV values.

Verification command:

```bash
cd ~/mxm-pysystemtrade

.venv/bin/python - <<'PY'
from sysdata.csv.csv_spread_costs import csvSpreadCostData
from sysdata.mongodb.mongo_spread_costs import mongoSpreadCostData

source = csvSpreadCostData().get_spread_costs_as_series()
target = mongoSpreadCostData().get_spread_costs_as_series()

assert set(source.index) == set(target.index)

for instrument in source.index:
    assert float(source.loc[instrument]) == float(target.loc[instrument]), instrument

print(f"OK: All {len(source)} spread costs match the CSV source")
print("OK: Production MongoDB spread-cost initialisation verified")
PY
```

**Verified result:**

```text
OK: All 581 spread costs match the CSV source
OK: Production MongoDB spread-cost initialisation verified
```

The migration and verification completed successfully on 23 November 2026.

### 1.7 Ongoing authority and reproducibility

The following authority model applies after initialisation:

| Data | Authoritative source |
|---|---|
| Instrument specifications | Version-controlled `instrumentconfig.csv` |
| Initial spread-cost estimates | Version-controlled `spreadcosts.csv` |
| Operational production spread costs | MongoDB `spread_costs` collection |

The CSV spread-cost file is a **bootstrap source**, not a continuously authoritative replica of production values.

Re-running `repocsv_spread_costs.py` against an established production database may propose overwriting more recent spread-cost estimates or deleting records.

Therefore:

- Use the CSV for initial database commissioning.
- Verify the import against the source.
- Subsequently maintain production spread costs through explicit updates.
- Do not automatically reconcile MongoDB spread costs against the original CSV.

For disaster recovery, the current production spread-cost database must be backed up or reconstructed from an explicitly selected authoritative snapshot. Reimporting the original CSV restores only the initial baseline.

### 1.8 MXM architectural observations

PySystemTrade's instrument configuration is intentionally simple.

It does not constitute the comprehensive reference-data architecture required by MXM.

In particular, it does not cleanly separate:

- Product and exchange specifications.
- Individual futures contract construction.
- Contract lifecycle and expiry management.
- Trading sessions and calendars.
- Broker instrument mappings.
- Versioned observational transaction-cost estimates.

These concerns are addressed separately by `mxm-refdata` and the broader MXM architecture.

**Decision:** Preserve PySystemTrade's existing implementation for initial paper-trading deployment. Do not modify its reference-data architecture during this commissioning phase.

---

## 2. Roll parameter configuration

**Status: Not yet initialised**

Next stage: inspect and initialise `data/futures/csvconfig/rollconfig.csv`, including priced/held contract cycles, roll offsets, expiry offsets and carry offsets.

