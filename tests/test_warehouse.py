"""Offline test for the medallion warehouse: build from a seeded source DB."""

import sqlite3

import pytest

from src import model, warehouse


def _seed_source(path):
    con = sqlite3.connect(path)
    model._ensure_schema(con)
    model._ensure_details_schema(con)
    # doc A: two versions -> must collapse to the current version (v2, grand_total 150)
    con.executemany(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, "
        "start_date, acquisition_type_sub_type, acquisition_method, supplier_id, supplier_name, "
        "buyer_name, buyer_email, status, department_name, associated_pos) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "8660",
                "A",
                "1",
                100.0,
                "2021-02-18",
                "IT Services_Software",
                "Formal - COMPETITIVE",
                "S1",
                "Acme",
                "Bob",
                "b@x",
                "Active",
                "PUC",
                None,
            ),
            (
                "8660",
                "A",
                "2",
                150.0,
                "2021-02-18",
                "IT Services_Software",
                "Formal - COMPETITIVE",
                "S1",
                "Acme",
                "Bob",
                "b@x",
                "Active",
                "PUC",
                None,
            ),
            # doc B: enriched contract with an associated PO
            (
                "8660",
                "B",
                "1",
                5000.0,
                "2021-03-01",
                "NON-IT Services_Consulting",
                "NON-COMPETITIVELY BID (NCB)",
                "S2",
                "Beta",
                "Sue",
                "s@x",
                "Active",
                "PUC",
                "0000009",
            ),
        ],
    )
    con.execute(
        "INSERT INTO document_details (business_unit, purchase_document, version, bill_code, "
        "merchandise_amount, freight_tax_misc, grand_total, start_date, acquisition_type, "
        "acquisition_method, supplier_name, buyer_name) "
        "VALUES ('8660','B','1','059000',5000.0,0.0,5000.0,'2021-03-01','NON-IT Services',"
        "'NON-COMPETITIVELY BID (NCB)','Beta','Sue')"
    )
    con.executemany(
        "INSERT INTO document_lines (business_unit, purchase_document, document_version, "
        "line_number, item_description, unspsc, unspsc_description, quantity, unit_price, "
        "line_status) VALUES ('8660','B','1',?,?,?,?,?,?,'Active')",
        [
            ("1", "Dell laptop", "43230000", "Software", 1.0, 2000.0),
            ("2", "Consulting hours", "81111508", "Services", 3.0, 1000.0),
        ],
    )
    con.execute(
        "INSERT INTO document_pos (business_unit, purchase_document, document_version, po_id, "
        "buyer, start_date, po_total, po_status) "
        "VALUES ('8660','B','1','P1','Sue','2021-03-02',5000.0,'Closed')"
    )
    con.commit()
    con.close()


def test_warehouse_build(tmp_path):
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    result = warehouse.build_all(
        wh_path=wh, source_path=src, enrichment_db=tmp_path / "no_enrich.db", log=lambda *a: None
    )

    # Per-stage timings ship with every build (duration-erosion observability).
    assert set(result["timings"]) == {"bronze", "history", "silver", "gold", "dq"}

    con = sqlite3.connect(wh)
    try:
        # Silver document grain: one row per document (A's two versions collapsed)
        assert con.execute("SELECT COUNT(*) FROM silver_document").fetchone()[0] == 2
        assert (
            con.execute(
                "SELECT grand_total FROM silver_document WHERE purchase_document='A'"
            ).fetchone()[0]
            == 150.0
        )  # current version won
        # acquisition string parsed into type/sub_type
        assert con.execute(
            "SELECT acquisition_type, acquisition_sub_type FROM silver_document "
            "WHERE purchase_document='A'"
        ).fetchone() == ("IT Services", "Software")

        # dim_date spine populated (more than just the Unknown member)
        assert con.execute("SELECT COUNT(*) FROM dim_date").fetchone()[0] > 1

        # California fiscal year (Jul-Jun, labelled by the year it ends in) holds
        # for every real date; gold_line_item carries it for time+category queries.
        # Physical dim_date cols are abbreviated: full_date->full_dt, year->yr, etc.
        assert (
            con.execute(
                "SELECT COUNT(*) FROM dim_date WHERE full_dt IS NOT NULL AND "
                "fiscal_yr <> yr + (CASE WHEN mth >= 7 THEN 1 ELSE 0 END)"
            ).fetchone()[0]
            == 0
        )
        li_cols = {r[1] for r in con.execute("PRAGMA table_info(gold_line_item)")}
        assert "fiscal_year" in li_cols
        # Curated acquisition taxonomy on the line mart + its crosswalk to UNSPSC.
        assert {"acquisition_type", "acquisition_sub_type"} <= li_cols
        assert con.execute("SELECT COUNT(*) FROM gold_acquisition_unspsc").fetchone()[0] >= 1
        # gold_document is the COMPLETE document-grain mart (dated + canonical +
        # acquisition taxonomy): one row per document, unlike sparse gold_line_item.
        doc_cols = {r[1] for r in con.execute("PRAGMA table_info(gold_document)")}
        assert {"canonical_name", "acquisition_type", "fiscal_year", "grand_total"} <= doc_cols
        assert (
            con.execute("SELECT COUNT(*) FROM gold_document").fetchone()[0]
            == con.execute("SELECT COUNT(*) FROM fact_document").fetchone()[0]
        )

        # Star integrity: no orphan foreign keys (physical cols are abbreviated)
        assert (
            con.execute(
                "SELECT COUNT(*) FROM fact_document WHERE dept_key IS NULL OR sup_key IS NULL "
                "OR acq_key IS NULL"
            ).fetchone()[0]
            == 0
        )
        assert (
            con.execute("SELECT COUNT(*) FROM fact_line WHERE unspsc_key IS NULL").fetchone()[0]
            == 0
        )

        # fact_line reconciles to merchandise amount (1*2000 + 3*1000 = 5000)
        assert (
            con.execute("SELECT ROUND(SUM(ln_amt), 2) FROM fact_line WHERE pur_doc='B'").fetchone()[
                0
            ]
            == 5000.0
        )

        # line-item free-text description carried into gold as a degenerate attribute
        # (physical col abbreviated to item_desc; gold_line_item exposes it friendly)
        assert "item_desc" in {r[1] for r in con.execute("PRAGMA table_info(fact_line)")}
        assert (
            con.execute(
                "SELECT item_description FROM gold_line_item "
                "WHERE purchase_document='B' AND unit_price=2000.0"
            ).fetchone()[0]
            == "Dell laptop"
        )

        # Gold mart: B classified as a contract (has associated POs)
        contract = con.execute(
            "SELECT document_count FROM gold_contract_vs_standalone "
            "WHERE document_type LIKE 'contract%'"
        ).fetchone()[0]
        assert contract == 1

        # Competitive-intelligence marts: B was NON-COMPETITIVELY BID -> 100%
        ncb = con.execute(
            "SELECT pct_noncompetitive_value FROM gold_supplier_profile WHERE supplier_id='S2'"
        ).fetchone()[0]
        assert ncb == 100.0
        # concentration mart computes an HHI per market
        assert (
            con.execute(
                "SELECT COUNT(*) FROM gold_market_concentration WHERE hhi IS NOT NULL"
            ).fetchone()[0]
            >= 1
        )
        # supplier category profile: S2's two enriched lines span two UNSPSC categories
        assert (
            con.execute(
                "SELECT category_count FROM gold_supplier_specialization WHERE supplier_id='S2'"
            ).fetchone()[0]
            == 2
        )
        # canonical layer wired in: unmapped suppliers are their own canonical entity
        # (physical dim_supplier columns are abbreviated: supplier_id->sup_id, etc.)
        assert (
            con.execute("SELECT canon_id FROM dim_supplier WHERE sup_id='S1'").fetchone()[0] == "S1"
        )
        assert (
            con.execute(
                "SELECT registration_count FROM gold_canonical_supplier_spend "
                "WHERE canonical_name='Acme'"
            ).fetchone()[0]
            == 1
        )

        # Abbreviation layer: physical columns abbreviated, lv_ view exposes logical
        # names, marts keep friendly output names, and the mapping is recorded.
        phys = {r[1] for r in con.execute("PRAGMA table_info(dim_supplier)")}
        assert {"sup_id", "sup_nm", "grand_tot"} & phys == {"sup_id", "sup_nm"}
        assert "supplier_id" not in phys  # logical name is gone from physical storage
        lv = {r[1] for r in con.execute("PRAGMA table_info(lv_dim_supplier)")}
        assert {"supplier_id", "supplier_name", "canonical_id"} <= lv  # friendly view
        mart = {r[1] for r in con.execute("PRAGMA table_info(gold_supplier_profile)")}
        assert "supplier_id" in mart and "total_value" in mart  # marts stay friendly
        assert (
            con.execute(
                "SELECT physical_name FROM gold_data_dictionary "
                "WHERE table_name='fact_document' AND logical_name='grand_total'"
            ).fetchone()[0]
            == "grand_tot"
        )

        # Schema standard: surrogate PK + audit columns + CLOB long-text.
        fl = {r[1]: r[2] for r in con.execute("PRAGMA table_info(fact_line)")}  # name -> type
        assert fl["item_desc"] == "CLOB"  # long free-text declared CLOB
        assert "dw_batch_id" in fl and "dw_loaded_at" in fl  # audit columns
        assert fl["ln_amt"] != "TEXT"  # numeric affinity preserved (not forced to TEXT)
        assert [r[1] for r in con.execute("PRAGMA table_info(fact_line)") if r[5]] == ["ln_sk"]
        # silver keeps logical names; long text is CLOB there too
        sl = {r[1]: r[2] for r in con.execute("PRAGMA table_info(silver_line)")}
        assert sl["item_description"] == "CLOB" and "line_sk" in sl and "dw_batch_id" in sl
        # dim_unspsc category label declared CLOB; append-only history has a surrogate key
        assert (
            dict((r[1], r[2]) for r in con.execute("PRAGMA table_info(dim_unspsc)"))["unspsc_desc"]
            == "CLOB"
        )
        assert "history_sk" in {r[1] for r in con.execute("PRAGMA table_info(dw_document_history)")}
    finally:
        con.close()

    # No error-severity data-quality failures
    errors = [d for d in result["dq"] if not d["passed"] and d["severity"] == "error"]
    assert errors == []


def test_build_gated_on_dq_error(tmp_path, monkeypatch):
    import pytest

    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    real_dq = warehouse.run_dq

    def fake_dq(con, batch, ts):  # inject an error-severity failure
        res = real_dq(con, batch, ts)
        res.append(
            {"check": "forced", "scope": "t", "passed": False, "failed": 1, "severity": "error"}
        )
        return res

    monkeypatch.setattr(warehouse, "run_dq", fake_dq)
    with pytest.raises(warehouse.DwBuildError):
        warehouse.build_all(
            wh_path=wh, source_path=src, enrichment_db=tmp_path / "n.db", log=lambda *a: None
        )
    # The batch is recorded as failed, not "ok", so downstream export/publish refuses it.
    con = sqlite3.connect(wh)
    status = con.execute("SELECT status FROM dw_batch ORDER BY started_at DESC LIMIT 1").fetchone()[
        0
    ]
    con.close()
    assert status == "error"


def test_export_serve_db_is_slim_and_self_contained(tmp_path):
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    serve = tmp_path / "warehouse-serve.db"
    _seed_source(src)
    warehouse.build_all(
        wh_path=wh, source_path=src, enrichment_db=tmp_path / "no_enrich.db", log=lambda *a: None
    )
    stats = warehouse.export_serve_db(wh_path=wh, serve_path=serve, log=lambda *a: None)
    assert stats["bytes_after"] < stats["bytes_before"]

    full = sqlite3.connect(wh)
    s = sqlite3.connect(serve)
    try:
        objs = {r[0]: r[1] for r in s.execute("SELECT name, type FROM sqlite_master")}
        # Dropped layers are gone; serving objects remain.
        assert not any(
            n.startswith(("bronze_", "silver_")) or n == "dw_document_history" for n in objs
        )
        assert any(n.startswith("gold_") for n in objs)
        assert any(n.startswith("dim_") for n in objs) and any(n.startswith("fact_") for n in objs)
        # No surviving view still points at a dropped layer (would dangle at query time).
        dropped = ("bronze_", "silver_", "dw_document_history")
        for name, sql in s.execute("SELECT name, sql FROM sqlite_master WHERE type='view'"):
            assert not any(m in (sql or "") for m in dropped), name
        # A gold view over the history layer got materialized into a table.
        assert objs.get("gold_contract_change_log") == "table"
        # Identical results for a mart and a materialized mart.
        for q in (
            "SELECT COUNT(*) FROM gold_document",
            "SELECT COUNT(*) FROM gold_supplier_master",
        ):  # noqa: E501
            assert s.execute(q).fetchone() == full.execute(q).fetchone()
        # Row counts are precomputed for the front ends' schema listings.
        stored = dict(s.execute("SELECT name, row_count FROM serve_row_counts"))
        assert (
            stored["gold_document"] == s.execute("SELECT COUNT(*) FROM gold_document").fetchone()[0]
        )
        assert not any(n.startswith(("bronze_", "silver_")) for n in stored)
    finally:
        s.close()
        full.close()


def test_dq_flags_uncurated_duplicate_supplier_names(tmp_path):
    """Crosswalk decay watch: the same name under two supplier_ids that the
    crosswalk does NOT unify must surface as a warn (never a gate)."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    con = sqlite3.connect(src)
    # A second registration of "Acme" (S1 already exists) with no crosswalk row.
    con.execute(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, "
        "start_date, acquisition_type_sub_type, acquisition_method, supplier_id, supplier_name, "
        "buyer_name, buyer_email, status, department_name, associated_pos) "
        "VALUES ('8660','C','1',10.0,'2021-04-01','IT Goods','Formal - COMPETITIVE',"
        "'S9','Acme','Bob','b@x','Active','PUC',NULL)"
    )
    con.commit()
    con.close()
    result = warehouse.build_all(
        wh_path=wh, source_path=src, enrichment_db=tmp_path / "no_enrich.db", log=lambda *a: None
    )
    gaps = [d for d in result["dq"] if d["check"] == "canonical_crosswalk_gaps"]
    assert gaps and gaps[0]["severity"] == "warn"
    assert gaps[0]["failed"] >= 1  # Acme spans S1+S9 with two canonical ids
    assert not result["errors"]  # warn tier never gates the build


def test_export_mart_csvs_from_serve_db(tmp_path):
    """Every curated BI export runs against the slim serve DB and writes a CSV
    with a header row — a mart renamed/dropped in gold must fail HERE, not in a
    Power BI refresh."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    serve = tmp_path / "warehouse-serve.db"
    _seed_source(src)
    warehouse.build_all(
        wh_path=wh, source_path=src, enrichment_db=tmp_path / "no_enrich.db", log=lambda *a: None
    )
    warehouse.export_serve_db(wh_path=wh, serve_path=serve, log=lambda *a: None)
    marts_dir = tmp_path / "marts"
    counts = warehouse.export_mart_csvs(serve_path=serve, marts_dir=marts_dir, log=lambda *a: None)
    assert set(counts) == set(warehouse._MART_CSV_EXPORTS)
    for name in counts:
        lines = (marts_dir / f"{name}.csv").read_text(encoding="utf-8").splitlines()
        assert len(lines) == counts[name] + 1  # header + data rows
    # The seeded source has documents, so the export-only aggregates carry data.
    assert counts["department_fiscal_year_spend"] > 0


def test_export_star_parquet_is_join_ready(tmp_path):
    """The star exports carry the shared surrogate keys BI relationships bind on
    — a renamed key breaks here, not in a Power BI refresh."""
    import pandas as pd

    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    serve = tmp_path / "warehouse-serve.db"
    _seed_source(src)
    warehouse.build_all(
        wh_path=wh, source_path=src, enrichment_db=tmp_path / "no_enrich.db", log=lambda *a: None
    )
    warehouse.export_serve_db(wh_path=wh, serve_path=serve, log=lambda *a: None)
    star_dir = tmp_path / "star"
    counts = warehouse.export_star_parquet(serve_path=serve, star_dir=star_dir, log=lambda *a: None)
    assert set(counts) == {v.removeprefix("lv_") for v in warehouse._STAR_EXPORTS}
    fact = pd.read_parquet(star_dir / "fact_document.parquet")
    sup = pd.read_parquet(star_dir / "dim_supplier.parquet")
    dates = pd.read_parquet(star_dir / "dim_date.parquet")
    # Friendly (un-abbreviated) shared keys, and every fact key resolves.
    assert "supplier_key" in fact.columns and "supplier_key" in sup.columns
    assert "grand_total" in fact.columns  # measures keep logical names too
    assert fact["supplier_key"].isin(sup["supplier_key"]).all()
    assert fact["start_date_key"].isin(dates["date_key"]).all()
    assert counts["fact_document"] == len(fact) > 0


def test_contract_change_capture(tmp_path):
    """Append-only history records amendments; the change-log derives the transition."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    no_enrich = tmp_path / "no_enrich.db"

    con = sqlite3.connect(src)
    model._ensure_schema(con)
    con.execute(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, status, "
        "start_date, end_date, supplier_id, supplier_name, acquisition_type_sub_type, "
        "acquisition_method, department_name) VALUES ('8660','D','1',100000.0,'Active',"
        "'2021-01-01','2022-01-01','S1','Acme','IT Services','Formal - COMPETITIVE','PUC')"
    )
    con.commit()
    con.close()

    warehouse.build_all(wh_path=wh, source_path=src, enrichment_db=no_enrich, log=lambda *a: None)
    con = sqlite3.connect(wh)
    assert con.execute("SELECT COUNT(*) FROM dw_document_history").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM gold_contract_change_log").fetchone()[0] == 0
    con.close()

    # Amend the contract: value up, status changed, term extended, version bumped.
    con = sqlite3.connect(src)
    con.execute(
        "UPDATE purchases SET version='2', grand_total=150000.0, status='Expired', "
        "end_date='2023-01-01' WHERE purchase_document='D'"
    )
    con.commit()
    con.close()

    warehouse.build_all(wh_path=wh, source_path=src, enrichment_db=no_enrich, log=lambda *a: None)
    con = sqlite3.connect(wh)
    # history appended (append-only: the original v1 snapshot is retained)
    assert con.execute("SELECT COUNT(*) FROM dw_document_history").fetchone()[0] == 2
    row = con.execute(
        "SELECT from_version, to_version, value_delta, from_status, to_status, change_summary "
        "FROM gold_contract_change_log WHERE purchase_document='D'"
    ).fetchone()
    assert row[0] == 1 and row[1] == 2  # v1 -> v2
    assert row[2] == 50000.0  # value delta
    assert (row[3], row[4]) == ("Active", "Expired")
    assert "value +50000" in row[5] and "term extended" in row[5]
    # amendment rollup: current version 2 = 2 amendments, value growth captured
    amend = con.execute(
        "SELECT amendment_count, value_growth FROM gold_contract_amendments "
        "WHERE purchase_document='D'"
    ).fetchone()
    assert amend == (2, 50000.0)
    con.close()

    # Idempotent: rebuilding with no source change appends nothing.
    warehouse.build_all(wh_path=wh, source_path=src, enrichment_db=no_enrich, log=lambda *a: None)
    con = sqlite3.connect(wh)
    assert con.execute("SELECT COUNT(*) FROM dw_document_history").fetchone()[0] == 2
    con.close()

    # A change WITHOUT a version bump (value + status) is still recorded.
    con = sqlite3.connect(src)
    con.execute(
        "UPDATE purchases SET grand_total=160000.0, status='Closed' WHERE purchase_document='D'"
    )
    con.commit()
    con.close()
    warehouse.build_all(wh_path=wh, source_path=src, enrichment_db=no_enrich, log=lambda *a: None)
    con = sqlite3.connect(wh)
    assert con.execute("SELECT COUNT(*) FROM dw_document_history").fetchone()[0] == 3
    con.close()


def _one_doc_source(path, total):
    con = sqlite3.connect(path)
    model._ensure_schema(con)
    con.execute("DELETE FROM purchases")
    con.execute(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, status, "
        "start_date, end_date, supplier_id, supplier_name, acquisition_type_sub_type, "
        "acquisition_method, department_name) VALUES ('8660','D','1',?,'Active',"
        "'2021-01-01','2022-01-01','S1','Acme','IT Services','Formal - COMPETITIVE','PUC')",
        (total,),
    )
    con.commit()
    con.close()


def test_history_persists_across_fresh_rebuilds(tmp_path):
    """CI rebuilds warehouse.db from nothing: export -> seed carries the history
    over, so a later build appends only the change and keeps the earlier row."""
    src, hist = tmp_path / "scprs.db", tmp_path / "warehouse-history.db"
    no_enrich = tmp_path / "no_enrich.db"
    quiet = lambda *a: None  # noqa: E731

    _one_doc_source(src, 100.0)
    wh1 = tmp_path / "run1.db"
    warehouse.build_all(
        wh_path=wh1, source_path=src, enrichment_db=no_enrich, seed_history_db=hist, log=quiet
    )  # absent seed = fresh start
    assert warehouse.export_history(wh1, hist, log=quiet) == 1
    first = (
        sqlite3.connect(wh1)
        .execute("SELECT history_sk, observed_at FROM dw_document_history")
        .fetchone()
    )

    # the export holds ONLY the history table (+ its index)
    con = sqlite3.connect(hist)
    objs = {
        r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")
    }
    con.close()
    assert objs == {"dw_document_history", "ix_doc_history"}

    # run 2: fresh warehouse, unchanged source -> nothing appended, row carried over
    wh2 = tmp_path / "run2.db"
    warehouse.build_all(
        wh_path=wh2, source_path=src, enrichment_db=no_enrich, seed_history_db=hist, log=quiet
    )
    rows = (
        sqlite3.connect(wh2)
        .execute("SELECT history_sk, observed_at FROM dw_document_history")
        .fetchall()
    )
    assert rows == [first]
    warehouse.export_history(wh2, hist, log=quiet)

    # run 3: value changed -> exactly one new row; the original survives untouched
    _one_doc_source(src, 150.0)
    wh3 = tmp_path / "run3.db"
    warehouse.build_all(
        wh_path=wh3, source_path=src, enrichment_db=no_enrich, seed_history_db=hist, log=quiet
    )
    con = sqlite3.connect(wh3)
    rows = con.execute(
        "SELECT history_sk, observed_at, grand_total FROM dw_document_history ORDER BY history_sk"
    ).fetchall()
    assert len(rows) == 2 and rows[0][:2] == first and rows[1][2] == 150.0
    assert con.execute("SELECT COUNT(*) FROM gold_contract_change_log").fetchone()[0] == 1
    con.close()


def test_export_history_refuses_to_shrink(tmp_path):
    src, hist = tmp_path / "scprs.db", tmp_path / "warehouse-history.db"
    no_enrich = tmp_path / "no_enrich.db"
    quiet = lambda *a: None  # noqa: E731
    _one_doc_source(src, 100.0)
    big = tmp_path / "big.db"
    warehouse.build_all(wh_path=big, source_path=src, enrichment_db=no_enrich, log=quiet)
    _one_doc_source(src, 150.0)
    warehouse.build_all(wh_path=big, source_path=src, enrichment_db=no_enrich, log=quiet)
    assert warehouse.export_history(big, hist, log=quiet) == 2

    # an unseeded rebuild has only the current snapshot -> must not overwrite
    small = tmp_path / "small.db"
    warehouse.build_all(wh_path=small, source_path=src, enrichment_db=no_enrich, log=quiet)
    with pytest.raises(warehouse.HistoryError, match="append-only"):
        warehouse.export_history(small, hist, log=quiet)
    assert warehouse._history_rows(hist) == 2  # existing file left untouched


def test_history_null_version_is_not_reappended(tmp_path):
    """35 real summary rows have no version; `=` never matches NULL, so they were
    re-appended on every build — unbounded growth once history persists."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    no_enrich = tmp_path / "no_enrich.db"
    con = sqlite3.connect(src)
    model._ensure_schema(con)
    con.execute(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, "
        "start_date, department_name) VALUES ('8660','N',NULL,10.0,'2023-08-01','PUC')"
    )
    con.commit()
    con.close()
    for _ in range(2):
        warehouse.build_all(
            wh_path=wh, source_path=src, enrichment_db=no_enrich, log=lambda *a: None
        )
    con = sqlite3.connect(wh)
    assert con.execute("SELECT COUNT(*) FROM dw_document_history").fetchone()[0] == 1
    con.close()


def test_seed_history_rejects_a_file_without_the_table(tmp_path):
    bogus = tmp_path / "warehouse-history.db"
    sqlite3.connect(bogus).close()
    con = sqlite3.connect(tmp_path / "wh.db")
    with pytest.raises(warehouse.HistoryError):
        warehouse.seed_history(con, bogus, log=lambda *a: None)
    con.close()


def test_abbreviate():
    abbr = {"amount": "amt", "supplier": "sup", "name": "nm", "business_unit": "bu", "total": "tot"}
    # token-by-token replacement, unknown tokens pass through
    assert warehouse.abbreviate("merchandise_amount", abbr) == "merchandise_amt"
    assert warehouse.abbreviate("supplier_name", abbr) == "sup_nm"
    assert warehouse.abbreviate("grand_total", abbr) == "grand_tot"
    # full-name (phrase) match wins over token replacement
    assert warehouse.abbreviate("business_unit", abbr) == "bu"
    # nothing to abbreviate -> unchanged
    assert warehouse.abbreviate("po_id", abbr) == "po_id"


def test_load_abbreviations():
    abbr = warehouse.load_abbreviations()  # the real references/abbreviations.csv
    assert abbr["amount"] == "amt"
    assert abbr["supplier"] == "sup"
    assert warehouse.abbreviate("unit_price", abbr) == "unt_prc"


# --------------------------------------------------------------------------- #
# CMAS integration
# --------------------------------------------------------------------------- #
def _seed_cmas(path, agreements):
    """Minimal CMAS store: an Approved_Applications table with the source columns
    the warehouse reads. `agreements` is a list of (agreement_no, supplier_name,
    business_enterprise_type, term_end_date) tuples; other columns are stubbed."""
    con = sqlite3.connect(path)
    cols = list(warehouse._CMAS_SOURCE.values())
    coldefs = ", ".join(f'"{c}" TEXT' for c in cols)
    con.execute(f'CREATE TABLE "Approved_Applications" ({coldefs})')  # noqa: S608 - test constant
    ph = ", ".join("?" * len(cols))
    for agr, name, bet, term_end in agreements:
        vals = {c: None for c in cols}
        vals["CMAS Agreement Number"] = agr
        vals["CMAS Supplier Name"] = name
        vals["Business Enterprise Type"] = bet
        vals["base_schedule_term_end_date"] = term_end
        con.execute(
            f'INSERT INTO "Approved_Applications" VALUES ({ph})',  # noqa: S608 - fixed arity
            [vals[c] for c in cols],
        )
    con.commit()
    con.close()


def test_cmas_integration_matches_suppliers_by_normalized_name(tmp_path):
    """CMAS agreements attach to warehouse canonical suppliers by normalized name,
    matching punctuation/suffix variants the UPPER()-only joins would miss."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    cmas = tmp_path / "cmas.db"
    _seed_source(src)  # suppliers "Acme" (S1) and "Beta" (S2)
    _seed_cmas(
        cmas,
        [
            # normalizes to ACME -> matches supplier "Acme" despite ", Inc."
            ("3-01-01-1001", "Acme, Inc.", "SB", "2030-01-01"),
            ("3-01-01-1002", "Beta LLC", "DVBE and SB", "2031-06-30"),
            ("3-01-01-1003", "Zeta Unrelated Corp.", "NA", "2029-01-01"),  # no match
        ],
    )
    warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=cmas,
        log=lambda *a: None,
    )
    con = sqlite3.connect(wh)
    try:
        # All three agreements land in bronze/gold; two match a warehouse supplier.
        assert con.execute("SELECT COUNT(*) FROM bronze_cmas").fetchone()[0] == 3
        assert con.execute("SELECT COUNT(*) FROM gold_cmas_agreement").fetchone()[0] == 3
        assert (
            con.execute(
                "SELECT COUNT(*) FROM gold_cmas_agreement WHERE matched_to_supplier = 1"
            ).fetchone()[0]
            == 2
        )
        # The punctuation/suffix variant resolved to the canonical warehouse name.
        assert (
            con.execute(
                "SELECT matched_canonical_name FROM gold_cmas_agreement "
                "WHERE agreement_number = '3-01-01-1001'"
            ).fetchone()[0]
            == "Acme"
        )
        # gold_supplier_cmas: our matched suppliers, with SCPRS spend beside CMAS.
        rows = {
            r[0]: r
            for r in con.execute(
                "SELECT canonical_name, scprs_total_value, cmas_agreement_count, "
                "cmas_small_business, cmas_dvbe FROM gold_supplier_cmas"
            )
        }
        assert set(rows) == {"Acme", "Beta"}
        assert rows["Acme"][1] == 150.0  # current-version SCPRS spend for doc A
        assert rows["Acme"][3] == 1 and rows["Acme"][4] == 0  # SB, not DVBE
        assert rows["Beta"][3] == 1 and rows["Beta"][4] == 1  # "DVBE and SB" -> both
    finally:
        con.close()


def test_cmas_absent_is_a_clean_noop(tmp_path):
    """No cmas.db => empty bronze_cmas and empty CMAS marts; build still succeeds."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=tmp_path / "missing_cmas.db",
        log=lambda *a: None,
    )
    con = sqlite3.connect(wh)
    try:
        assert con.execute("SELECT COUNT(*) FROM bronze_cmas").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM gold_cmas_agreement").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM gold_supplier_cmas").fetchone()[0] == 0
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# eProcure SB/DVBE registry integration
# --------------------------------------------------------------------------- #
def _seed_eprocure(path, certs, events=None):
    """Minimal eProcure store: a registry table with the source columns the
    warehouse reads. `certs` is a list of (cert_id, legal_name, cert_type,
    start_date, end_date) tuples; other columns are stubbed. `events`, when
    given, seeds the extract-events table with (event_id, event_name,
    department_name, published_date, end_date, status, sb_only, dvbe_only,
    search_status, search_year) tuples — omit it to model a pre-events store."""
    con = sqlite3.connect(path)
    cols = list(warehouse._EPROCURE_SOURCE.values())
    coldefs = ", ".join(f'"{c}" TEXT' for c in cols)
    con.execute(f'CREATE TABLE "registry" ({coldefs})')  # noqa: S608 - test constant
    ph = ", ".join("?" * len(cols))
    for cert_id, name, ctype, start, end in certs:
        vals = {c: None for c in cols}
        vals["Certification ID"] = cert_id
        vals["Legal Business Name"] = name
        vals["Certification Type"] = ctype
        vals["Start Date"] = start
        vals["End Date"] = end
        con.execute(
            f'INSERT INTO "registry" VALUES ({ph})',  # noqa: S608 - fixed arity
            [vals[c] for c in cols],
        )
    if events is not None:
        # Real extractor schema (src/eprocure.py): parsed columns plus the raw
        # display strings and per-slice lineage the warehouse doesn't read.
        con.execute(
            "CREATE TABLE events (event_id, event_name, department_name, "
            "published_raw, published_date, end_raw, end_date, status, "
            "sb_only, dvbe_only, search_status, search_year, "
            "slice_key TEXT, extracted_at TEXT)"
        )
        for eid, name, dept, pub, end, status, sb, dvbe, sstatus, syear in events:
            con.execute(
                "INSERT INTO events VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    eid,
                    name,
                    dept,
                    pub,
                    f"{end} 5:00PM PST",
                    end,
                    status,
                    sb,
                    dvbe,
                    sstatus,
                    syear,
                    sstatus if syear is None else f"{sstatus}:{syear}",
                    "2026-07-25T00:00:00+00:00",
                ),
            )
    con.commit()
    con.close()


def test_eprocure_integration_matches_suppliers_by_normalized_name(tmp_path):
    """eProcure certifications attach to warehouse canonical suppliers by
    normalized name, and per-supplier flags aggregate a firm's multiple
    certification records (e.g. separate SB and DVBE rows under one cert_id)."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    epr = tmp_path / "eprocure.db"
    _seed_source(src)  # suppliers "Acme" (S1) and "Beta" (S2)
    _seed_eprocure(
        epr,
        [
            # one firm, two certification records -> flags aggregate to one row
            ("100", "Acme, Inc.", "SB(Micro),SB-PW", "2025-01-01", "2027-01-31"),
            ("100", "Acme, Inc.", "DVBE", "2025-06-01", "2027-06-30"),
            ("200", "Beta LLC", "SB", "2024-03-01", "2026-03-31"),
            ("300", "Zeta Unrelated Corp.", "DVBE", "2025-01-01", "2027-01-01"),  # no match
        ],
    )
    warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=tmp_path / "missing_cmas.db",
        eprocure_db=epr,
        log=lambda *a: None,
    )
    con = sqlite3.connect(wh)
    try:
        assert con.execute("SELECT COUNT(*) FROM bronze_eprocure").fetchone()[0] == 4
        assert con.execute("SELECT COUNT(*) FROM gold_eprocure_certification").fetchone()[0] == 4
        assert (
            con.execute(
                "SELECT COUNT(*) FROM gold_eprocure_certification WHERE matched_to_supplier = 1"
            ).fetchone()[0]
            == 3
        )
        # The punctuation/suffix variant resolved to the canonical warehouse name.
        assert con.execute(
            "SELECT DISTINCT matched_canonical_name FROM gold_eprocure_certification "
            "WHERE cert_id = '100'"
        ).fetchall() == [("Acme",)]
        # gold_supplier_certification: one row per matched supplier, flags OR-ed
        # across that firm's certification records, SCPRS spend beside them.
        rows = {
            r[0]: r
            for r in con.execute(
                "SELECT canonical_name, scprs_total_value, cert_record_count, "
                "cert_small_business, cert_micro_business, cert_dvbe "
                "FROM gold_supplier_certification"
            )
        }
        assert set(rows) == {"Acme", "Beta"}
        assert rows["Acme"][1] == 150.0  # current-version SCPRS spend for doc A
        assert rows["Acme"][2] == 2  # both certification records counted
        assert rows["Acme"][3:] == (1, 1, 1)  # SB + micro + DVBE across the two rows
        assert rows["Beta"][3:] == (1, 0, 0)  # plain SB only
    finally:
        con.close()


def test_eprocure_absent_is_a_clean_noop(tmp_path):
    """No eprocure.db => empty bronze_eprocure and empty marts; build succeeds."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=tmp_path / "missing_cmas.db",
        eprocure_db=tmp_path / "missing_eprocure.db",
        log=lambda *a: None,
    )
    con = sqlite3.connect(wh)
    try:
        assert con.execute("SELECT COUNT(*) FROM bronze_eprocure").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM gold_eprocure_certification").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM gold_supplier_certification").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM bronze_eprocure_events").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM gold_eprocure_event").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM gold_eprocure_event_demand").fetchone()[0] == 0
    finally:
        con.close()


def test_eprocure_events_fold(tmp_path):
    """CSCR events land in bronze, dedupe to (department, event_id) with the
    completed capture winning over the live one, match departments to BUs by
    exact unambiguous name, and feed the opportunity + demand marts."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    epr = tmp_path / "eprocure.db"
    _seed_source(src)
    _seed_eprocure(
        epr,
        [("100", "Acme, Inc.", "SB", "2025-01-01", "2027-01-31")],
        events=[
            # live opportunity, SB-only set-aside, department in references/
            (
                "26-001",
                "Road Work SB ONLY",
                "Department of Transportation",
                None,
                "2026-08-01",
                "Posted",
                1,
                0,
                "posted",
                None,
            ),
            # completed, DVBE-only
            (
                "25-001",
                "Janitorial DVBE ONLY",
                "Department of Transportation",
                "2025-01-05",
                "2025-02-01",
                "Event Completed",
                0,
                1,
                "historical",
                2025,
            ),
            # department absent from the FI$Cal reference -> no BU match
            (
                "25-002",
                "Fair Services",
                "22nd DAA",
                "2025-03-01",
                "2025-04-01",
                "Event Completed",
                0,
                0,
                "historical",
                2025,
            ),
            # same (dept, event_id) captured live AND completed -> completed wins
            (
                "25-003",
                "Bridge Repair",
                "Department of Transportation",
                None,
                "2026-09-01",
                "Posted",
                0,
                0,
                "posted",
                None,
            ),
            (
                "25-003",
                "Bridge Repair",
                "Department of Transportation",
                "2025-05-01",
                "2025-06-01",
                "Event Completed",
                0,
                0,
                "historical",
                2025,
            ),
        ],
    )
    warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=tmp_path / "missing_cmas.db",
        eprocure_db=epr,
        log=lambda *a: None,
    )
    con = sqlite3.connect(wh)
    try:
        assert con.execute("SELECT COUNT(*) FROM bronze_eprocure_events").fetchone()[0] == 5
        # mart grain: one row per (department, event_id); the lifecycle dupe collapsed
        assert con.execute("SELECT COUNT(*) FROM gold_eprocure_event").fetchone()[0] == 4
        assert con.execute(
            "SELECT status FROM gold_eprocure_event WHERE event_id = '25-003'"
        ).fetchall() == [("Event Completed",)]
        # department match: exact reference name -> BU 2660; unknown name -> NULL
        assert con.execute(
            "SELECT DISTINCT business_unit, matched_to_department FROM gold_eprocure_event "
            "WHERE department_name = 'Department of Transportation'"
        ).fetchall() == [("2660", 1)]
        assert con.execute(
            "SELECT business_unit, matched_to_department FROM gold_eprocure_event "
            "WHERE department_name = '22nd DAA'"
        ).fetchall() == [(None, 0)]
        # live opportunities: only the Posted survivor
        assert con.execute(
            "SELECT event_id, bid_close_date, bid_close_raw, sb_only "
            "FROM gold_eprocure_posted_opportunity"
        ).fetchall() == [("26-001", "2026-08-01", "2026-08-01 5:00PM PST", 1)]
        # demand: per department x bid-close year, set-aside counts are a floor
        demand = {
            (r[0], r[1]): r[2:]
            for r in con.execute(
                "SELECT department_name, event_year, event_count, sb_only_count, "
                "dvbe_only_count, set_aside_pct FROM gold_eprocure_event_demand"
            )
        }
        assert demand[("Department of Transportation", 2025)] == (2, 0, 1, 50.0)
        assert demand[("Department of Transportation", 2026)] == (1, 1, 0, 100.0)
        assert demand[("22nd DAA", 2025)] == (1, 0, 0, 0.0)
    finally:
        con.close()


def test_eprocure_pre_events_store_is_tolerated(tmp_path):
    """A registry-only eprocure.db (no events table, as written before
    extract-events existed) still builds: registry folds in, event marts empty."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    epr = tmp_path / "eprocure.db"
    _seed_source(src)
    _seed_eprocure(epr, [("100", "Acme, Inc.", "SB", "2025-01-01", "2027-01-31")])
    warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=tmp_path / "missing_cmas.db",
        eprocure_db=epr,
        log=lambda *a: None,
    )
    con = sqlite3.connect(wh)
    try:
        assert con.execute("SELECT COUNT(*) FROM bronze_eprocure").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM bronze_eprocure_events").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM gold_eprocure_event").fetchone()[0] == 0
        assert (
            con.execute("SELECT COUNT(*) FROM gold_eprocure_posted_opportunity").fetchone()[0] == 0
        )
    finally:
        con.close()


def test_silver_merge_splits_types_drops_sentinels_and_ignores_stale_drills(tmp_path):
    """Regression for the 2026-10 drill-down audit bugs B1-B3."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    con = sqlite3.connect(src)
    con.executemany(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, "
        "start_date, end_date, acquisition_type_sub_type, acquisition_method, supplier_id, "
        "supplier_name, buyer_name, status, department_name) "
        "VALUES ('8660', ?, ?, ?, '2021-04-01', ?, ?, 'Formal - COMPETITIVE', 'S3', 'Gamma', "
        "'Ann', ?, 'PUC')",
        [
            # C: amended after it was drilled (summary v2, drill v1)
            ("C", 2, 900.0, "2023-06-30", "NON-IT Goods", "Active"),
            # D: current drill whose type arrives combined, with "N/A" placeholders
            ("D", 1, 700.0, None, "NON-IT Services_Public Works", "Active"),
        ],
    )
    con.executemany(
        "INSERT INTO document_details (business_unit, purchase_document, version, bill_code, "
        "merchandise_amount, grand_total, start_date, end_date, acquisition_type, "
        "acquisition_method, lpa_contract_id, supplier_name, buyer_name, status) "
        "VALUES ('8660', ?, ?, '059000', ?, ?, '2021-04-01', 'N/A', ?, "
        "'Formal - COMPETITIVE', 'N/A', 'Gamma', 'N/A', ?)",
        [
            ("C", "1", 500.0, 500.0, "NON-IT Goods", "Closed"),
            ("D", "1", 700.0, 700.0, "NON-IT Services_Public Works", "Active"),
        ],
    )
    con.commit()
    con.close()
    result = warehouse.build_all(
        wh_path=wh, source_path=src, enrichment_db=tmp_path / "no_enrich.db", log=lambda *a: None
    )
    con = sqlite3.connect(wh)
    try:

        def row(doc):
            return con.execute(
                "SELECT acquisition_type, acquisition_sub_type, grand_total, version, status, "
                "end_date, lpa_contract_id, buyer_name, merchandise_amount, is_enriched, "
                "detail_is_stale FROM silver_document WHERE purchase_document = ?",
                (doc,),
            ).fetchone()

        # B2: the newer summary wins over a stale drill; drill-only fields stay.
        assert row("C") == (
            "NON-IT Goods",
            "N/A",
            900.0,
            2,
            "Active",
            "2023-06-30",
            None,
            "Ann",
            500.0,
            1,
            1,
        )
        # B1 + B3: combined drill type split; "N/A" never shadows the summary.
        assert row("D") == (
            "NON-IT Services",
            "Public Works",
            700.0,
            1,
            "Active",
            None,
            None,
            "Ann",
            700.0,
            1,
            0,
        )
        # An unenriched doc keeps the summary split and is never "stale".
        assert row("A")[:2] == ("IT Services", "Software") and row("A")[10] == 0
    finally:
        con.close()
    checks = {d["check"]: d for d in result["dq"]}
    assert checks["acquisition_type_split"]["passed"]
    assert checks["no_na_sentinels"]["passed"]
    assert checks["stale_drilldowns"]["failed"] == 1


def _add_drill(con, doc, merchandise, lines, supplier=("S7", "Gamma"), version="1"):
    """One summary + drilled document with `lines` = [(line_no, desc, qty, price), ...]
    inserted in load order (repeats included verbatim)."""
    con.execute(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, "
        "start_date, acquisition_type_sub_type, acquisition_method, supplier_id, supplier_name, "
        "buyer_name, buyer_email, status, department_name, associated_pos) "
        "VALUES ('8660', ?, ?, ?, '2021-05-01', 'IT Goods', 'Formal - COMPETITIVE', ?, ?, "
        "'Bob', 'b@x', 'Active', 'PUC', NULL)",
        (doc, version, merchandise, *supplier),
    )
    con.execute(
        "INSERT INTO document_details (business_unit, purchase_document, version, "
        "merchandise_amount, freight_tax_misc, grand_total) VALUES ('8660', ?, ?, ?, 0, ?)",
        (doc, version, merchandise, merchandise),
    )
    con.executemany(
        "INSERT INTO document_lines (business_unit, purchase_document, document_version, "
        "line_number, item_description, unspsc, unspsc_description, quantity, unit_price, "
        "line_status) VALUES ('8660', ?, ?, ?, ?, '43230000', 'Software', ?, ?, 'Active')",
        [(doc, version, *ln) for ln in lines],
    )


def test_silver_line_keeps_repeated_schedules_and_collapses_repeat_drills(tmp_path):
    """Identical drill rows mean two different things: the page listing a line
    on several schedules (keep every row) or the same document drilled twice
    into one load (the whole line set appended again -- collapse it). A
    content DISTINCT got the first wrong ($8.46M on the 2026-10 snapshot)."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    con = sqlite3.connect(src)
    # R: line 1 really appears twice (two schedules) -> 3 rows, $300 = merchandise
    _add_drill(con, "R", 300.0, [("1", "Widget", 1, 100), ("1", "Widget", 1, 100),
                                 ("2", "Gadget", 1, 100)])  # fmt: skip
    # D: a 2-line drill appended twice in one load -> 2 rows, $75
    _add_drill(con, "D", 75.0, [("1", "Widget", 1, 50), ("2", "Gadget", 1, 25),
                                ("1", "Widget", 1, 50), ("2", "Gadget", 1, 25)])  # fmt: skip
    # S: one line on three schedules; the header says all three count -> keep 3
    _add_drill(con, "S", 30.0, [("1", "Bolt", 1, 10)] * 3)
    # T: one line drilled twice; the header counts it once -> 1 row
    _add_drill(con, "T", 10.0, [("1", "Nut", 1, 10)] * 2)
    # H: page lists "Shipping" twice but the header counts it once, and the
    # other lines are distinct -> not a repeat drill; only DISTINCT reconciles
    _add_drill(con, "H", 30.0, [("1", "Tent", 1, 20), ("2", "Shipping", 1, 10),
                                ("2", "Shipping", 1, 10)])  # fmt: skip
    # Z: no header amount to reconcile against -> structure alone decides
    _add_drill(con, "Z", 0.0, [("1", "Cap", 1, 5), ("1", "Cap", 1, 5), ("2", "Hat", 1, 5)])
    con.commit()
    con.close()
    result = warehouse.build_all(
        wh_path=wh, source_path=src, enrichment_db=tmp_path / "no_enrich.db", log=lambda *a: None
    )
    assert not result["errors"]
    con = sqlite3.connect(wh)
    try:
        got = dict(
            con.execute(
                "SELECT purchase_document, COUNT(*) || ':' || SUM(line_amount) FROM silver_line "
                "GROUP BY purchase_document"
            ).fetchall()
        )
        assert got["R"] == "3:300.0"
        assert got["D"] == "2:75.0"
        assert got["S"] == "3:30.0"
        assert got["T"] == "1:10.0"
        assert got["H"] == "2:30.0"
        assert got["Z"] == "3:15.0"
        assert got["B"] == "2:5000.0"  # the plain seeded doc is untouched
        # every doc with a header amount now reconciles
        assert (
            con.execute(
                "SELECT COUNT(*) FROM silver_document WHERE dq_line_reconciles = 0"
            ).fetchone()[0]
            == 0
        )
        # line_count follows the deduped lines; the load order survives
        assert con.execute(
            "SELECT line_count FROM silver_document WHERE purchase_document = 'R'"
        ).fetchone() == (3,)
        assert [
            r[0]
            for r in con.execute(
                "SELECT line_number FROM silver_line WHERE purchase_document = 'D' ORDER BY line_sk"
            )
        ] == [1, 2]
    finally:
        con.close()


def test_orphan_drill_rows_are_counted_and_facts_agree(tmp_path):
    """Drill lines / POs whose document left the summary are dropped from BOTH
    facts (fact_associated_po used to keep them) and surface as a warn."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    con = sqlite3.connect(src)
    con.execute(
        "INSERT INTO document_lines (business_unit, purchase_document, document_version, "
        "line_number, item_description, quantity, unit_price) "
        "VALUES ('8660', 'GONE', '1', '1', 'x', 1, 99)"
    )
    con.execute(
        "INSERT INTO document_pos (business_unit, purchase_document, document_version, po_id, "
        "po_total) VALUES ('8660', 'GONE', '1', 'P9', 99)"
    )
    con.commit()
    con.close()
    result = warehouse.build_all(
        wh_path=wh, source_path=src, enrichment_db=tmp_path / "no_enrich.db", log=lambda *a: None
    )
    checks = {d["check"]: d for d in result["dq"]}
    assert checks["orphan_drill_rows"]["severity"] == "warn"
    assert checks["orphan_drill_rows"]["failed"] == 2
    assert checks["document_grain_parity"]["passed"]
    assert "fact_line_document_subset" not in checks
    con = sqlite3.connect(wh)
    try:
        for t in ("lv_fact_line", "lv_fact_associated_po"):
            assert (
                con.execute(
                    f"SELECT COUNT(*) FROM {t} WHERE purchase_document = 'GONE'"  # noqa: S608
                ).fetchone()[0]
                == 0
            )
    finally:
        con.close()


def test_document_grain_parity_catches_a_lost_fact_row(tmp_path):
    """The parity check now compares bronze with fact_document, so a document
    lost (or duplicated) between silver and the fact fails it -- the old
    bronze-vs-silver form could never fail."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    warehouse.build_all(
        wh_path=wh, source_path=src, enrichment_db=tmp_path / "no_enrich.db", log=lambda *a: None
    )
    con = sqlite3.connect(wh)
    try:
        con.execute(
            "DELETE FROM fact_document WHERE rowid = (SELECT MIN(rowid) FROM fact_document)"
        )
        checks = {d["check"]: d for d in warehouse.run_dq(con, "t", "t")}
        assert not checks["document_grain_parity"]["passed"]
    finally:
        con.close()


def test_blank_summary_rows_are_kept_and_counted(tmp_path):
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    con = sqlite3.connect(src)
    con.execute("INSERT INTO purchases (business_unit, purchase_document) VALUES ('8660', 'BLANK')")
    con.commit()
    con.close()
    result = warehouse.build_all(
        wh_path=wh, source_path=src, enrichment_db=tmp_path / "no_enrich.db", log=lambda *a: None
    )
    checks = {d["check"]: d for d in result["dq"]}
    assert checks["summary_rows_without_attributes"]["failed"] == 1
    assert not result["errors"]


def test_side_input_name_collision_is_left_unmatched(tmp_path):
    """A normalized name shared by two uncurated canonical ids must not pin a
    CMAS / eProcure row to whichever id sorts first; it stays unmatched and is
    counted, and crosswalk gaps use the same normalization."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    cmas = tmp_path / "cmas.db"
    _seed_source(src)  # "Acme" (S1), "Beta" (S2)
    con = sqlite3.connect(src)
    # "ACME, INC." normalizes like "Acme" but is a separate, uncurated id
    _add_drill(con, "Q", 10.0, [("1", "x", 1, 10)], supplier=("S8", "ACME, INC."))
    con.commit()
    con.close()
    _seed_cmas(
        cmas,
        [
            ("3-01-01-1001", "Acme Inc", "SB", "2030-01-01"),
            ("3-01-01-1002", "Beta LLC", "SB", "2030-01-01"),
        ],
    )
    result = warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=cmas,
        log=lambda *a: None,
    )
    checks = {d["check"]: d for d in result["dq"]}
    assert checks["canonical_crosswalk_gaps"]["failed"] == 1  # UPPER(TRIM()) missed it
    assert checks["side_input_ambiguous_names"]["failed"] == 1
    con = sqlite3.connect(wh)
    try:
        matched = dict(
            con.execute("SELECT agreement_number, matched_canonical_id FROM bronze_cmas")
        )
        assert matched == {"3-01-01-1001": None, "3-01-01-1002": "S2"}
        assert con.execute("SELECT canonical_ids FROM dw_supplier_name_collision").fetchall() == [
            ("S1,S8",)
        ]
    finally:
        con.close()


def test_unknown_bucket_is_not_a_rival_and_side_input_duplicates_stay_unmatched(tmp_path):
    """The UNKNOWN bucket (summary rows without a supplier id keep the vendor's
    name: WW GRAINGER INC under UNKNOWN in 2026-10) must not make the real
    company's name ambiguous, and carries one fixed label. From the other side,
    two distinct eProcure firms normalizing alike can't both be our supplier."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    cmas, epr = tmp_path / "cmas.db", tmp_path / "eprocure.db"
    _seed_source(src)  # "Acme" (S1), "Beta" (S2)
    con = sqlite3.connect(src)
    con.execute(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, "
        "start_date, acquisition_type_sub_type, acquisition_method, supplier_id, "
        "supplier_name, status, department_name) VALUES ('8660', 'U', '1', 7.0, "
        "'2021-02-18', 'IT Goods', 'Formal - COMPETITIVE', NULL, 'Acme', 'Active', 'PUC')"
    )
    con.commit()
    con.close()
    _seed_cmas(cmas, [("3-01-01-1001", "Acme Inc", "SB", "2030-01-01")])
    _seed_eprocure(
        epr,
        [
            ("100", "Beta, Inc.", "DVBE", "2025-01-01", "2030-01-31"),
            ("200", "Beta LLC", "SB", "2025-01-01", "2030-01-31"),  # a different firm
        ],
    )
    result = warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=cmas,
        eprocure_db=epr,
        log=lambda *a: None,
    )
    checks = {d["check"]: d for d in result["dq"]}
    assert checks["canonical_crosswalk_gaps"]["failed"] == 0
    assert checks["side_input_ambiguous_names"]["failed"] == 2  # both Beta records
    con = sqlite3.connect(wh)
    try:
        assert con.execute("SELECT matched_canonical_id FROM bronze_cmas").fetchall() == [("S1",)]
        assert con.execute(
            "SELECT DISTINCT matched_canonical_id FROM bronze_eprocure"
        ).fetchall() == [(None,)]
        assert con.execute(
            "SELECT source, name_norm, firm_count FROM dw_side_input_name_collision"
        ).fetchall() == [("eprocure", "BETA", 2)]
        assert con.execute(
            "SELECT DISTINCT canonical_name FROM gold_document WHERE canonical_id = 'UNKNOWN'"
        ).fetchall() == [(warehouse.UNKNOWN_SUPPLIER_NAME,)]
        assert con.execute(
            "SELECT supplier_name FROM gold_supplier_share WHERE supplier_id = 'UNKNOWN'"
        ).fetchall() == [(warehouse.UNKNOWN_SUPPLIER_NAME,)]
        assert con.execute(
            "SELECT COUNT(*) FROM gold_supplier_master WHERE canonical_id = 'UNKNOWN'"
        ).fetchone() == (1,)
    finally:
        con.close()


def test_share_and_hhi_marts_group_by_canonical_supplier(tmp_path, monkeypatch):
    """Two registrations of one company are ONE competitor in the share / HHI /
    acquisition-profile marts (they feed Power BI and MCP)."""
    from src import supplier_master

    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    con = sqlite3.connect(src)
    _add_drill(con, "Q", 50.0, [("1", "x", 1, 50)], supplier=("S8", "Acme West"))
    con.commit()
    con.close()
    master = {"S8": {"canonical_id": "S1", "canonical_name": "Acme", "parent_name": None}}
    monkeypatch.setattr(supplier_master, "load_master", lambda *a, **k: master)
    warehouse.build_all(
        wh_path=wh, source_path=src, enrichment_db=tmp_path / "no_enrich.db", log=lambda *a: None
    )
    con = sqlite3.connect(wh)
    try:
        share = con.execute(
            "SELECT supplier_id, supplier_name, total_value FROM gold_supplier_share "
            "WHERE supplier_id = 'S1'"
        ).fetchall()
        assert share == [("S1", "Acme", 200.0)]  # doc A v2 $150 + Q $50
        assert (
            con.execute(
                "SELECT supplier_count FROM gold_market_concentration "
                "WHERE acquisition_type = 'IT Goods'"
            ).fetchone()[0]
            == 1
        )
        prof = con.execute(
            "SELECT supplier_id, total_value FROM gold_supplier_acquisition_profile "
            "WHERE supplier_name = 'Acme' AND acquisition_type = 'IT Goods'"
        ).fetchall()
        assert prof == [("S1", 50.0)]
    finally:
        con.close()


def test_gold_document_carries_the_current_versions_first_item_title(tmp_path):
    """Every document says what it is for via the summary's first_item_title
    (line items exist only for drilled ones). The title follows the current
    version like every other summary field; blank titles become NULL."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)  # doc A at v1 and v2, doc B at v1
    con = sqlite3.connect(src)
    con.executemany(
        "UPDATE purchases SET first_item_title = ? WHERE purchase_document = ? AND version = ?",
        [("Old scope", "A", "1"), ("  Rate case support  ", "A", "2"), ("   ", "B", "1")],
    )
    con.commit()
    con.close()
    warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=tmp_path / "missing_cmas.db",
        log=lambda *a: None,
    )
    con = sqlite3.connect(wh)
    try:
        titles = dict(con.execute("SELECT purchase_document, first_item_title FROM gold_document"))
    finally:
        con.close()
    assert titles["A"] == "Rate case support"
    assert titles["B"] is None


def test_gold_document_carries_the_current_versions_end_date(tmp_path):
    """The term end rides on gold_document as a plain ISO date: dim_date spans
    the observed start dates only, and terms run years past them. It follows the
    current version; non-ISO text becomes NULL; both that and a term ending
    before it starts are counted by warn checks."""
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)  # doc A at v1 and v2 (starts 2021-02-18), doc B at v1
    con = sqlite3.connect(src)
    con.executemany(
        "UPDATE purchases SET end_date = ? WHERE purchase_document = ? AND version = ?",
        [("2022-06-30", "A", "1"), ("2031-06-30", "A", "2"), ("June 2025", "B", "1")],
    )
    con.execute(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, "
        "start_date, end_date, acquisition_type_sub_type, acquisition_method, supplier_id, "
        "supplier_name, status, department_name) VALUES ('8660', 'E', '1', 10.0, "
        "'2021-05-01', '2021-04-01', 'IT Goods', 'Formal - COMPETITIVE', 'S1', 'Acme', "
        "'Active', 'PUC')"
    )
    con.commit()
    con.close()
    warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=tmp_path / "missing_cmas.db",
        log=lambda *a: None,
    )
    con = sqlite3.connect(wh)
    try:
        ends = dict(con.execute("SELECT purchase_document, end_date FROM gold_document"))
        (last_day,) = con.execute("SELECT MAX(full_date) FROM lv_dim_date").fetchone()
        dq = dict(
            con.execute(
                "SELECT check_name, failed_count FROM dw_dq_results WHERE batch_id = "
                "(SELECT MAX(batch_id) FROM dw_dq_results)"
            )
        )
        procurement = dict(con.execute("SELECT purchase_document, end_date FROM gold_procurement"))
    finally:
        con.close()
    assert ends == {"A": "2031-06-30", "B": None, "E": "2021-04-01"}
    assert last_day < "2031-06-30"  # a dim_date key would have collapsed to Unknown
    assert procurement["A"] == "2031-06-30"
    assert dq["document_end_date_not_iso"] == 1  # B's "June 2025"
    assert dq["document_ends_before_start"] == 1  # E


def test_governed_award_classes_and_procurement_view(tmp_path, monkeypatch):
    """gold_document carries each method's SCM class/family/code (references/award_methods.csv),
    a reviewed outlier's override wins (references/contract_flags.csv), gold_procurement drops
    class X, an unmapped method is class U and trips the DQ warning, and the suppliers'
    pct_noncompetitive_value uses the governed classes (Fair and Reasonable is N)."""
    flags = tmp_path / "flags.csv"
    flags.write_text(
        "business_unit,purchase_document,award_class,flag,note,reviewed\n"
        "8660,AGENT,X,payment agent pass-through,n,2026-10-31\n"
        "8660,BAD,Q,value quarantined: implausible registered value,n,2026-10-31\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(warehouse, "CONTRACT_FLAGS_CSV", flags)
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)  # A (Formal, v2 = 150) and B (5000), supplier S1/S2
    con = sqlite3.connect(src)
    con.executemany(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, "
        "start_date, acquisition_type_sub_type, acquisition_method, supplier_id, supplier_name, "
        "status, department_name) VALUES ('8660', ?, '1', ?, '2023-08-01', 'NON-IT Services', ?, "
        "'S1', 'Acme', 'Active', 'PUC')",
        [
            ("FR", 100.0, "Fair and Reasonable - COMPETITIVE"),  # N, not competitive
            ("CM", 200.0, "CMAS (requires offers)"),  # L
            ("IA", 1000.0, "Exempt by Law - Interagency Agreement - NON-COMPETITIVELY BID"),  # X
            (
                "AGENT",
                5000.0,
                "Exempt by Law - Other (buyer must indicate law) - NON-COMPETITIVELY BID",
            ),
            ("NEW", 7.0, "A Method SCPRS Added Tomorrow"),  # unmapped -> U
            ("BAD", 9e9, "Exempt by Law - Other (buyer must indicate law) - NON-COMPETITIVELY BID"),
        ],
    )
    con.commit()
    con.close()
    warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=tmp_path / "missing_cmas.db",
        log=lambda *a: None,
    )
    con = sqlite3.connect(wh)
    try:
        cls = dict(con.execute("SELECT purchase_document, award_class FROM gold_document"))
        assert cls["FR"] == "N" and cls["CM"] == "L" and cls["IA"] == "X" and cls["NEW"] == "U"
        assert cls["AGENT"] == "X"  # the reviewed override beats its method's class N
        fam, code = con.execute(
            "SELECT award_family, scm_code FROM gold_document WHERE purchase_document = 'FR'"
        ).fetchone()
        assert (fam, code) == ("Fair and reasonable (small purchase)", "012")
        assert (
            con.execute(
                "SELECT contract_flag FROM gold_document WHERE purchase_document = 'AGENT'"
            ).fetchone()[0]
            == "payment agent pass-through"
        )
        proc = {r[0] for r in con.execute("SELECT purchase_document FROM gold_procurement")}
        assert "IA" not in proc and "AGENT" not in proc and {"FR", "CM", "NEW"} <= proc
        assert cls["BAD"] == "Q" and "BAD" not in proc  # quarantined: kept, never counted
        failed = dict(
            con.execute(
                "SELECT check_name, failed_count FROM dw_dq_results WHERE batch_id = "
                "(SELECT MAX(batch_id) FROM dw_batch)"
            )
        )
        assert failed["award_methods_mapped"] == 1
        # Acme (S1): C = A 150, N = FR 100, L = CM 200 (X and U out of the denominator).
        pct = con.execute(
            "SELECT pct_noncompetitive_value FROM gold_supplier_master WHERE canonical_name = "
            "(SELECT canonical_name FROM gold_document WHERE purchase_document = 'FR')"
        ).fetchone()[0]
        assert pct == pytest.approx(round(100 * 100 / 450, 1))
    finally:
        con.close()


@pytest.mark.parametrize(
    ("check", "old", "new"),
    [
        # the 2026-12 bug: a supplier headline that counts class X
        ("supplier_headline_reconciles", "agg.procurement_value", "agg.total_value"),
        # the breakdown view and the fact disagree on what is procurement
        ("department_headline_reconciles", "NOT IN ('X', 'Q')", "NOT IN ('Q')"),
    ],
)
def test_headline_off_its_breakdown_fails_the_build(tmp_path, monkeypatch, check, old, new):
    src = tmp_path / "scprs.db"
    _seed_source(src)
    con = sqlite3.connect(src)
    con.execute(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, "
        "start_date, acquisition_type_sub_type, acquisition_method, supplier_id, supplier_name, "
        "status, department_name) VALUES ('8660', 'IA', '1', 1000.0, '2023-08-01', "
        "'NON-IT Services', 'Exempt by Law - Interagency Agreement - NON-COMPETITIVELY BID', "
        "'S1', 'Acme', 'Active', 'PUC')"
    )
    con.commit()
    con.close()

    def build(name):
        return warehouse.build_all(
            wh_path=tmp_path / name,
            source_path=src,
            enrichment_db=tmp_path / "e.db",
            cmas_db=tmp_path / "c.db",
            eprocure_db=tmp_path / "p.db",
            log=lambda *a: None,
        )

    good = {d["check"]: d["passed"] for d in build("good.db")["dq"]}
    assert good[check] is True

    view = "gold_supplier_master" if check.startswith("supplier") else "gold_procurement"
    real_dq = warehouse.run_dq

    def dq_on_broken_view(con, batch, ts):
        (sql,) = con.execute("SELECT sql FROM sqlite_master WHERE name = ?", (view,)).fetchone()
        assert old in sql
        con.execute(f"DROP VIEW {view}")
        con.execute(sql.replace(old, f"{new} AS procurement_value" if "agg" in old else new))
        return real_dq(con, batch, ts)

    monkeypatch.setattr(warehouse, "run_dq", dq_on_broken_view)
    with pytest.raises(warehouse.DwBuildError, match=check):
        build("bad.db")


def test_a_canonical_supplier_has_one_name(tmp_path, monkeypatch):
    """The canonical registration (S1) is usually absent from the crosswalk, so its own
    spelling used to split the entity into two rows of every canonical mart."""
    from src import supplier_master

    master = {"S2": {"canonical_id": "S1", "canonical_name": "ACME CURATED", "parent_name": None}}
    monkeypatch.setattr(supplier_master, "load_master", lambda *a: master)
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    result = warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "e.db",
        cmas_db=tmp_path / "c.db",
        eprocure_db=tmp_path / "p.db",
        log=lambda *a: None,
    )
    assert result["errors"] == []
    con = sqlite3.connect(wh)
    try:
        for mart in ("gold_supplier_master", "gold_canonical_supplier_spend"):
            rows = con.execute(
                f"SELECT canonical_name, registration_count, total_value FROM {mart} "  # noqa: S608
                "WHERE canonical_id = 'S1'"
            ).fetchall()
            assert rows == [("ACME CURATED", 2, 5150.0)]
    finally:
        con.close()


def test_superseded_registration_is_counted_once(tmp_path, monkeypatch):
    """A legacy record re-registered under its department-prefixed number (src/registrations.py)
    leaves every fact and mart, stays visible in gold_superseded_registration labelled with its
    re-registration, and the grain-parity and target checks pass."""
    from src import registrations

    monkeypatch.setattr(registrations, "REVIEWED_CSV", tmp_path / "none.csv")
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    con = sqlite3.connect(src)
    con.executemany(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, "
        "start_date, acquisition_type_sub_type, acquisition_method, supplier_id, supplier_name, "
        "status, department_name) VALUES ('3540', ?, ?, ?, '2017-07-01', 'NON-IT Services', "
        "'Exempt by Policy - Other (buyer must indicate policy) - NON-COMPETITIVELY BID', "
        "?, ?, 'Active', 'CAL FIRE')",
        [
            ("7CA03777", "0", 58.0, "K1", "KERN COUNTY FIRE DEPT"),
            ("35407CA03777", "3", 62.0, "K2", "Kern County Fire Dept."),
            ("7CA03780", "0", 20.0, "O1", "ORANGE COUNTY FIRE AUTHORITY"),
            ("35407CA03780", "2", 0.0, "O2", "COUNTY OF ORANGE HEALTH"),  # other supplier: kept
        ],
    )
    con.commit()
    con.close()
    warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=tmp_path / "missing_cmas.db",
        log=lambda *a: None,
    )
    con = sqlite3.connect(wh)
    try:
        docs = {r[0] for r in con.execute("SELECT purchase_document FROM gold_document")}
        assert "7CA03777" not in docs and {"35407CA03777", "7CA03780", "35407CA03780"} <= docs
        (sup,) = con.execute(
            "SELECT purchase_document, superseded_by, grand_total, superseded_by_total, rule "
            "FROM gold_superseded_registration"
        ).fetchall()
        assert sup[:4] == ("7CA03777", "35407CA03777", 58.0, 62.0)
        assert sup[4] == registrations.RULE
        cal_fire = con.execute(
            "SELECT SUM(grand_total) FROM gold_document WHERE business_unit = '3540'"
        ).fetchone()[0]
        assert cal_fire == 62.0 + 20.0 + 0.0  # the agreement once, at its amended value
        failed = dict(
            con.execute(
                "SELECT check_name, failed_count FROM dw_dq_results WHERE batch_id = "
                "(SELECT MAX(batch_id) FROM dw_dq_results)"
            )
        )
        assert failed["document_grain_parity"] == 0 and failed["superseded_target_present"] == 0
    finally:
        con.close()


def test_assistance_rule_reclassifies_public_recipients_only(tmp_path, monkeypatch):
    """references/assistance_rules.csv: Education's special-statute (SCM 009) records paid to a
    public recipient become class X with the rule's flag; a company, a private school and other
    departments are untouched, and a reviewed per-contract flag beats the rule."""
    flags = tmp_path / "flags.csv"
    flags.write_text(
        "business_unit,purchase_document,award_class,flag,note,reviewed\n"
        "6100,REVIEWED,Q,value quarantined: implausible registered value,n,2026-10-31\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(warehouse, "CONTRACT_FLAGS_CSV", flags)
    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    _seed_source(src)
    con = sqlite3.connect(src)
    statute = "Other - Special Statute (Buyer must indicate the law) - COMPETITIVE"
    con.executemany(
        "INSERT INTO purchases (business_unit, purchase_document, version, grand_total, "
        "start_date, acquisition_type_sub_type, acquisition_method, supplier_id, supplier_name, "
        "status, department_name) VALUES (?, ?, '1', 100.0, '2023-08-01', 'NON-IT Services', "
        "?, ?, ?, 'Active', 'Dept')",
        [
            ("6100", "TREAS", statute, "T1", "TREASURER OF LOS ANGELES CNTY"),
            ("6100", "DIST", statute, "T2", "ELK GROVE UNIFIED SCHOOL DIST"),
            ("6100", "VENDOR", statute, "T3", "CATAPULT LEARNING WEST LLC"),  # a company
            ("6100", "PRIVATE", statute, "T4", "SHADE CANYON SCHOOL"),  # a private school
            ("6100", "REVIEWED", statute, "T5", "TREASURER OF KERN COUNTY"),
            ("6100", "OTHERCODE", "Formal - COMPETITIVE", "T6", "TREASURER OF FRESNO COUNTY"),
            ("8660", "OTHERDEPT", statute, "T7", "TREASURER OF MARIN COUNTY"),
        ],
    )
    con.commit()
    con.close()
    warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=tmp_path / "missing_cmas.db",
        log=lambda *a: None,
    )
    con = sqlite3.connect(wh)
    try:
        got = {
            d: (c, f)
            for d, c, f in con.execute(
                "SELECT purchase_document, award_class, contract_flag FROM gold_document"
            )
        }
        rule_flag = "assistance to local agencies (K-12 apportionments and grants)"
        assert got["TREAS"] == ("X", rule_flag) and got["DIST"] == ("X", rule_flag)
        assert got["VENDOR"] == ("C", None) and got["PRIVATE"] == ("C", None)
        assert got["REVIEWED"][0] == "Q"  # the reviewed flag wins over the rule
        assert got["OTHERCODE"][1] is None and got["OTHERDEPT"][1] is None
        proc = {r[0] for r in con.execute("SELECT purchase_document FROM gold_procurement")}
        assert {"VENDOR", "PRIVATE"} <= proc and not {"TREAS", "DIST", "REVIEWED"} & proc
        # Explore sees the same overrides the warehouse applied (rule and reviewed alike).
        from src import app_export

        ex = app_export.explore_flags(con, flags)
        assert ex[("6100", "TREAS")]["award_class"] == "X"
        assert ex[("6100", "REVIEWED")] == {
            "award_class": "Q",
            "flag": "value quarantined: implausible registered value",
            "note": "n",
        }
        assert ("6100", "VENDOR") not in ex
    finally:
        con.close()


def test_assistance_rules_reference_is_well_formed():
    """Each governed rule compiles, names a class that leaves the totals, and cites a source."""
    import csv
    import re

    with open(warehouse.ASSISTANCE_RULES_CSV, encoding="utf-8", newline="") as f:
        rules = list(csv.DictReader(f))
    assert rules
    for r in rules:
        re.compile(r["payee_pattern"])
        re.compile(r["exclude_pattern"] or "x")
        assert r["award_class"] == "X" and r["flag"] and "http" in r["evidence"]
        assert len(r["scm_code"]) == 3 and r["business_unit"].isdigit()


def test_eprocure_bid_detail_pages_fold(tmp_path):
    """Detail-page reads (eprocure extract-details) land in bronze; the unit
    eProcure confirmed fills a bid the name match can't place; the posted
    opportunity carries the published date, pre-bid conference and RFI flag;
    codes, license classes and counties get their own marts; warn checks count
    unread bids and unit disagreements."""
    from src import eprocure

    src, wh = tmp_path / "scprs.db", tmp_path / "warehouse.db"
    epr = tmp_path / "eprocure.db"
    _seed_source(src)

    def posted(eid, name, dept):
        return (
            eid,
            name,
            dept,
            None,
            "2026-12-01",
            "Posted",
            0,
            0,
            "posted",
            None,
        )

    _seed_eprocure(
        epr,
        [("100", "Acme, Inc.", "SB", "2025-01-01", "2027-01-31")],
        events=[
            posted("0000040760", "Fire Sprinkler Retrofit", "California Military Department"),
            posted("26-001", "Road Work", "Department of Transportation"),
            posted("RFI 848", "Preferred Lender RFI", "CSU Systemwide Offices"),
            posted("26-009", "Not read yet", "Department of Transportation"),
        ],
    )
    con = sqlite3.connect(epr)
    eprocure._ensure_detail_tables(con)
    base = {
        "format1": "Sell Event",
        "format2": "RFx",
        "published": "10/02/2026 3:30PM PDT",
        "version": "2",
        "conference": "Mandatory",
        "conf_date": "10/21/2026",
        "conf_comments": "Attendance is required to bid.",
        "unspsc": ["72102100"],
        "unspsc_desc": ["Building facility services - Pest control"],
        "license": ["C-20"],
        "license_desc": ["Warm-Air Heating Contractor"],
        "area_id": ["045"],
        "county": ["Shasta"],
    }
    eprocure.write_event_detail(
        con,
        "California Military Department",
        "0000040760",
        "8940",
        eprocure.parse_event_detail(base),
        "2026-11-15T22:00:00+00:00",
    )
    # 9999 disagrees with the reference's unique match for Caltrans (2660)
    eprocure.write_event_detail(
        con,
        "Department of Transportation",
        "26-001",
        "9999",
        eprocure.parse_event_detail({**base, "conference": "Non Mandatory"}),
        "2026-11-15T22:00:00+00:00",
    )
    eprocure.write_event_detail(
        con,
        "CSU Systemwide Offices",
        "RFI 848",
        "6630",
        eprocure.parse_event_detail(
            {
                **base,
                "format1": "Request For Information",
                "conference": None,
                "license": [],
                "license_desc": [],
            }
        ),
        "2026-11-15T22:00:00+00:00",
    )
    con.commit()
    con.close()
    warehouse.build_all(
        wh_path=wh,
        source_path=src,
        enrichment_db=tmp_path / "no_enrich.db",
        cmas_db=tmp_path / "missing_cmas.db",
        eprocure_db=epr,
        log=lambda *a: None,
    )
    con = sqlite3.connect(wh)
    try:
        unit = dict(
            con.execute(
                "SELECT event_id, business_unit || ':' || COALESCE(business_unit_source, '-') "
                "FROM gold_eprocure_event"
            )
        )
        assert (
            unit["0000040760"] == "8940:eprocure"
        )  # no FI$Cal name match; eProcure confirmed 8940
        assert unit["26-009"] == "2660:name"  # not read: the exact-name match still applies
        assert unit["26-001"] == "9999:eprocure"  # the confirmed unit wins...
        opp = {
            r[0]: r[1:]
            for r in con.execute(
                "SELECT event_id, published_date, event_version, is_information_request, "
                "prebid_mandatory, prebid_comments FROM gold_eprocure_posted_opportunity"
            )
        }
        assert opp["0000040760"] == ("2026-10-02", 2, 0, 1, "Attendance is required to bid.")
        assert opp["26-001"][3] == 0  # Non Mandatory
        assert opp["RFI 848"][2:4] == (1, None)  # an information request; conference N/A
        assert opp["26-009"] == (None, None, None, None, None)  # not read yet
        assert con.execute(
            "SELECT business_unit, unspsc, unspsc_description FROM gold_eprocure_event_unspsc "
            "WHERE event_id = '0000040760'"
        ).fetchall() == [("8940", "72102100", "Building facility services - Pest control")]
        assert con.execute("SELECT COUNT(*) FROM gold_eprocure_event_license").fetchone()[0] == 2
        assert con.execute(
            "SELECT county FROM gold_eprocure_event_service_area WHERE event_id = 'RFI 848'"
        ).fetchall() == [("Shasta",)]
        dq = dict(
            con.execute(
                "SELECT check_name, failed_count FROM dw_dq_results WHERE batch_id = "
                "(SELECT MAX(batch_id) FROM dw_dq_results)"
            )
        )
        assert dq["posted_bid_without_detail_read"] == 1  # 26-009
        assert dq["detail_unit_disagrees_with_name_match"] == 1  # ...and is flagged (26-001)
    finally:
        con.close()
