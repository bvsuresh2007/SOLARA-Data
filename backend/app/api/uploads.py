"""
File upload API — upsert behaviour.

GET  /api/uploads/types       — list supported file types
POST /api/uploads/file        — upload and ingest a portal CSV or master Excel
POST /api/uploads/sku-mapping — upload SKU mapping file to sync product names & new SKUs

Duplicate behaviour:
  - All file types: latest upload always wins — existing rows for the same
    composite key are overwritten (upserted).
  - Rows with unmapped SKUs or bad dates go into errors[].
  - HTTP 200 is always returned with counts; never 409.
"""

import io
import logging
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from pydantic import BaseModel
from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..database import get_db
from ..models.inventory import ImportLog, InventorySnapshot
from ..models.sales import CityDailySales, DailySales, Product
from ..schemas.uploads import (
    FILE_TYPE_META,
    FileTypeInfo,
    UploadError,
    UploadFileType,
    UploadResult,
)
from ..utils.excel_parsers import ColumnMismatchError, _parse_date_ymd, parse_file
from ..utils.portal_resolver import PortalResolver


class SkuMappingResult(BaseModel):
    file_name: str
    rows_parsed: int
    updated: int
    added: int
    skipped: int
    mappings_synced: int = 0
    errors: list[str]
    time_taken_s: Optional[float] = None

router = APIRouter()
logger = logging.getLogger(__name__)

# ─── File types that overwrite (upsert) existing daily_sales rows ─────────────
# For these portals the latest uploaded file is always authoritative — existing
# rows for the same (portal_id, product_id, sale_date) are deleted and replaced.
_UPSERT_SALES_TYPES = {
    UploadFileType.FLIPKART_KITCHEN,
    UploadFileType.FLIPKART_APPLIANCES,
}

# ─── Flipkart Alpha / Minutes split ───────────────────────────────────────────
# The Kitchen report carries a business_type column, so the parser routes each
# row to `flipkart` (Alpha) or `flipkart_minutes`. Such a file replaces both
# portals' rows for every product-day it covers. The Appliances report has no
# business_type and stays on `flipkart`.
_FLIPKART_SPLIT_TYPES = {UploadFileType.FLIPKART_KITCHEN}
_FLIPKART_SPLIT_PORTALS = ("flipkart", "flipkart_minutes")

# Portals that share another portal's SKU mapping: a Minutes FSN is the same
# FSN as on Flipkart, so resolve through `flipkart` if `flipkart_minutes` has
# no mapping row of its own yet.
_MAPPING_FALLBACK_PORTAL = {"flipkart_minutes": "flipkart"}

# ─── File types that produce city_daily_sales rows ────────────────────────────
_CITY_SALES_TYPES = {
    UploadFileType.BLINKIT_SALES,
    UploadFileType.SWIGGY_SALES,
    UploadFileType.ZEPTO_SALES,
    UploadFileType.EASYECOM_SALES,   # has Shipping City column
    UploadFileType.AMAZON_PI,        # city-level data
}

# ─── File types that write ONLY city_daily_sales (skip daily_sales) ──────────
# Amazon PI city data should NOT overwrite daily_sales — that's handled by SP-API.
_CITY_ONLY_TYPES = {
    UploadFileType.AMAZON_PI,
}

# ─── File types that produce inventory_snapshot rows ──────────────────────────
_INVENTORY_TYPES = {
    UploadFileType.BLINKIT_INVENTORY,
    UploadFileType.SWIGGY_INVENTORY,
    UploadFileType.ZEPTO_INVENTORY,
    UploadFileType.FLIPKART_APPLIANCES_ATP,
    UploadFileType.FLIPKART_KITCHEN_ATP,
}


# =============================================================================
# GET /types
# =============================================================================

@router.get(
    "/types",
    response_model=list[FileTypeInfo],
    summary="List supported upload file types",
)
def list_file_types():
    return [
        FileTypeInfo(
            value=ft.value,
            label=meta["label"],
            description=meta["description"],
            target_tables=meta["target_tables"],
        )
        for ft, meta in FILE_TYPE_META.items()
    ]


# =============================================================================
# POST /file
# =============================================================================

@router.post(
    "/file",
    response_model=UploadResult,
    summary="Upload a portal CSV or master Excel file",
    description=(
        "Parse the uploaded file using the correct column mapping for the given file_type. "
        "Rows that already exist in the DB are skipped; new rows are inserted. "
        "Returns a summary of inserted, skipped, and error counts. Always returns HTTP 200."
    ),
)
async def upload_file(
    file_type: UploadFileType = Query(..., description="Type of file being uploaded"),
    file: UploadFile = File(..., description="The CSV or Excel file to ingest"),
    db: Session = Depends(get_db),
):
    filename = file.filename or "upload"
    content = await file.read()
    if len(content) > 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File exceeds 50 MB limit")

    _t_start = time.monotonic()

    # ── 1. Parse file ─────────────────────────────────────────────────────────
    try:
        raw_rows = parse_file(file_type.value, content, filename)
    except ColumnMismatchError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": (
                    f"The uploaded file does not match the expected format for '{file_type.value}'. "
                    "It may be a different version of the export. Please check the column names."
                ),
                "missing_columns": exc.missing,
                "columns_found_in_file": exc.found,
            },
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": str(exc)},
        )
    except Exception as exc:
        logger.exception("Unexpected error parsing file %s (%s)", filename, file_type)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": f"Could not parse file: {exc}"},
        )

    rows_parsed = len(raw_rows)

    # ── 2. Route to correct pipeline ──────────────────────────────────────────
    if file_type in _INVENTORY_TYPES:
        result = _process_inventory(db, raw_rows, file_type, filename)
    elif file_type == UploadFileType.MASTER_EXCEL:
        result = _process_master_excel(db, raw_rows, filename)
    else:
        result = _process_sales(db, raw_rows, file_type, filename)

    result.rows_parsed = rows_parsed
    result.file_name = filename
    result.file_type = file_type.value
    result.time_taken_s = round(time.monotonic() - _t_start, 1)
    return result


# =============================================================================
# Sales pipeline (portal CSV + Amazon PI + Shopify)
# =============================================================================

def _process_sales(
    db: Session,
    raw_rows: list[dict],
    file_type: UploadFileType,
    filename: str,
) -> UploadResult:
    resolver = PortalResolver(db)
    errors: list[UploadError] = []
    resolved: list[dict] = []

    for idx, row in enumerate(raw_rows, start=1):
        portal_name: str = row.get("portal", "")
        portal_id = resolver.portal_id(portal_name)
        if portal_id is None:
            errors.append(UploadError(row=idx, reason=f"Portal '{portal_name}' not found in DB"))
            continue

        sku = str(row.get("portal_product_id", "")).strip()
        if not sku:
            errors.append(UploadError(row=idx, reason="Empty portal_product_id (SKU)"))
            continue

        # EasyEcom rows use SOL-XXXX internal SKU codes — resolve directly from
        # products table (no product_portal_mapping entries needed for these portals).
        if file_type == UploadFileType.EASYECOM_SALES:
            product_id = resolver.product_id_by_sku(sku)
            if product_id is None:
                errors.append(UploadError(row=idx, reason=f"SKU '{sku}' not found in products table"))
                continue
        else:
            product_id = resolver.product_id(portal_id, sku)
            mapping_portal = _MAPPING_FALLBACK_PORTAL.get(portal_name)
            if product_id is None and mapping_portal:
                fallback_id = resolver.portal_id(mapping_portal)
                if fallback_id is not None:
                    product_id = resolver.product_id(fallback_id, sku)
            if product_id is None:
                errors.append(UploadError(row=idx, reason=f"SKU '{sku}' not mapped for portal '{portal_name}'"))
                continue

        sale_date: Optional[date] = row.get("sale_date")
        if sale_date is None:
            errors.append(UploadError(row=idx, reason=f"Invalid or missing date (value: {row.get('sale_date')!r})"))
            continue

        resolved.append({
            **row,
            "_portal_id": portal_id,
            "_product_id": product_id,
            "_sale_date": sale_date,
        })

    if not resolved:
        return UploadResult(
            file_type="",
            file_name="",
            rows_parsed=0,
            inserted=0,
            skipped=0,
            errors=errors,
            import_log_id=None,
        )

    # ── Deduplicate / overwrite against daily_sales ───────────────────────────
    keys = [(r["_portal_id"], r["_product_id"], r["_sale_date"]) for r in resolved]

    # A Flipkart Kitchen file reports Alpha and Minutes together, so for every
    # product-day it covers it replaces BOTH portals' rows. Otherwise a re-upload
    # in which a product-day no longer has Minutes sales would leave the old
    # Minutes row behind and double-count it.
    if file_type in _FLIPKART_SPLIT_TYPES:
        split_ids = [pid for pid in (resolver.portal_id(n) for n in _FLIPKART_SPLIT_PORTALS) if pid is not None]
        keys = list({(pid, prod, day) for _, prod, day in keys for pid in split_ids})

    skipped = 0
    to_insert = resolved
    inserted = 0
    import_log_id = None

    # For city-only types (e.g. Amazon PI), skip daily_sales — SP-API handles that.
    skip_daily_sales = file_type in _CITY_ONLY_TYPES

    if not skip_daily_sales:
        # Always upsert — delete existing rows so the latest uploaded file wins
        existing_daily = _fetch_existing_daily_keys(db, keys)
        rows_to_delete = [k for k in keys if k in existing_daily]
        if rows_to_delete:
            for i in range(0, len(rows_to_delete), _FETCH_BATCH):
                batch = rows_to_delete[i : i + _FETCH_BATCH]
                db.query(DailySales).filter(
                    tuple_(DailySales.portal_id, DailySales.product_id, DailySales.sale_date)
                    .in_(batch)
                ).delete(synchronize_session=False)

    if to_insert:
        # ── Insert into city_daily_sales (if applicable) ──────────────────────
        if file_type in _CITY_SALES_TYPES:
            _insert_city_sales(db, to_insert, resolver)

        try:
            if skip_daily_sales:
                # City-only: count city rows as inserted, skip daily_sales
                inserted = len(to_insert)
            else:
                # ── Aggregate by (portal_id, product_id, date) → daily_sales ─────
                aggregated = _aggregate_to_daily(to_insert)
                _BATCH = 500
                inserted = 0
                for i in range(0, len(aggregated), _BATCH):
                    batch = aggregated[i : i + _BATCH]
                    stmt = pg_insert(DailySales).values([
                        {
                            "portal_id": r["portal_id"],
                            "product_id": r["product_id"],
                            "sale_date": r["sale_date"],
                            "units_sold": r["units_sold"],
                            "revenue": r["revenue"],
                            "asp": r["asp"],
                            "data_source": "portal_csv",
                        }
                        for r in batch
                    ]).on_conflict_do_update(
                        index_elements=["portal_id", "product_id", "sale_date"],
                        set_={
                            "units_sold": pg_insert(DailySales).excluded.units_sold,
                            "revenue": pg_insert(DailySales).excluded.revenue,
                            "asp": pg_insert(DailySales).excluded.asp,
                        },
                    )
                    db.execute(stmt)
                    inserted += len(batch)

            # Create one import log per portal so pipeline health tracks each
            all_rows = to_insert if skip_daily_sales else aggregated
            portal_ids = {r.get("portal_id") or r.get("_portal_id") for r in all_rows}
            now = datetime.now(timezone.utc)
            for pid in portal_ids:
                pid_rows = [r for r in all_rows if (r.get("portal_id") or r.get("_portal_id")) == pid]
                date_key = "sale_date" if "sale_date" in pid_rows[0] else "_sale_date"
                log = ImportLog(
                    source_type="portal_csv",
                    portal_id=pid,
                    file_name=filename,
                    import_date=min(r[date_key] for r in pid_rows),
                    end_time=now,
                    status="success",
                    records_imported=len(pid_rows),
                )
                db.add(log)
            db.flush()
            import_log_id = log.id
            db.commit()
        except IntegrityError:
            db.rollback()
            inserted = 0
            errors.append(UploadError(row=0, reason="Database conflict — no rows were inserted. Try re-uploading."))
            logger.warning("IntegrityError during sales insert — all rows rolled back")

    return UploadResult(
        file_type="",
        file_name="",
        rows_parsed=0,
        inserted=inserted,
        skipped=skipped,
        errors=errors,
        import_log_id=import_log_id,
    )


# =============================================================================
# Inventory pipeline
# =============================================================================

def _process_inventory(
    db: Session,
    raw_rows: list[dict],
    file_type: UploadFileType,
    filename: str,
) -> UploadResult:
    resolver = PortalResolver(db)
    errors: list[UploadError] = []
    resolved: list[dict] = []

    for idx, row in enumerate(raw_rows, start=1):
        portal_name = row.get("portal", "")
        portal_id = resolver.portal_id(portal_name)
        if portal_id is None:
            errors.append(UploadError(row=idx, reason=f"Portal '{portal_name}' not found in DB"))
            continue

        sku = str(row.get("portal_product_id", "")).strip()
        if not sku:
            errors.append(UploadError(row=idx, reason="Empty portal_product_id (SKU)"))
            continue

        product_id = resolver.product_id(portal_id, sku)
        if product_id is None:
            errors.append(UploadError(row=idx, reason=f"SKU '{sku}' not mapped for portal '{portal_name}'"))
            continue

        snap_date: Optional[date] = row.get("snapshot_date")
        if snap_date is None:
            errors.append(UploadError(row=idx, reason=f"Invalid or missing snapshot_date (value: {row.get('snapshot_date')!r})"))
            continue

        resolved.append({
            **row,
            "_portal_id": portal_id,
            "_product_id": product_id,
            "_snap_date": snap_date,
        })

    if not resolved:
        return UploadResult(
            file_type="", file_name="", rows_parsed=0,
            inserted=0, skipped=0, errors=errors, import_log_id=None,
        )

    skipped = 0
    inserted = 0
    import_log_id = None

    if resolved:
        try:
            _BATCH = 500
            for i in range(0, len(resolved), _BATCH):
                batch = resolved[i : i + _BATCH]
                # Build value dicts — include portal_stock when present
                val_dicts = []
                for r in batch:
                    d = {
                        "portal_id": r["_portal_id"],
                        "product_id": r["_product_id"],
                        "snapshot_date": r["_snap_date"],
                        "backend_stock": r.get("backend_stock"),
                        "frontend_stock": r.get("frontend_stock"),
                    }
                    if r.get("portal_stock") is not None:
                        d["portal_stock"] = r["portal_stock"]
                    val_dicts.append(d)

                ins = pg_insert(InventorySnapshot).values(val_dicts)
                set_cols = {
                    "backend_stock": ins.excluded.backend_stock,
                    "frontend_stock": ins.excluded.frontend_stock,
                }
                # If any row has portal_stock, include it in the upsert
                if any(r.get("portal_stock") is not None for r in batch):
                    set_cols["portal_stock"] = ins.excluded.portal_stock

                stmt = ins.on_conflict_do_update(
                    index_elements=["portal_id", "product_id", "snapshot_date"],
                    set_=set_cols,
                )
                db.execute(stmt)
            inserted = len(resolved)

            # Create one import log per portal so pipeline health tracks each
            portal_ids = {r["_portal_id"] for r in resolved}
            now = datetime.now(timezone.utc)
            for pid in portal_ids:
                pid_rows = [r for r in resolved if r["_portal_id"] == pid]
                log = ImportLog(
                    source_type="portal_csv",
                    portal_id=pid,
                    file_name=filename,
                    import_date=min(r["_snap_date"] for r in pid_rows),
                    end_time=now,
                    status="success",
                    records_imported=len(pid_rows),
                )
                db.add(log)
            db.flush()
            import_log_id = log.id
            db.commit()
        except IntegrityError:
            db.rollback()
            inserted = 0
            errors.append(UploadError(row=0, reason="Database conflict — no rows were inserted. Try re-uploading."))
            logger.warning("IntegrityError during inventory insert — all rows rolled back")

    return UploadResult(
        file_type="", file_name="", rows_parsed=0,
        inserted=inserted, skipped=skipped, errors=errors, import_log_id=import_log_id,
    )


# =============================================================================
# Master Excel pipeline
# =============================================================================

def _process_master_excel(
    db: Session,
    raw_rows: list[dict],
    filename: str,
) -> UploadResult:
    """
    raw_rows from parse_master_excel() — each dict has:
      portal, sku_code, sale_date, units_sold, asp, revenue

    Master Excel uses sku_code (SOL-XXXX) resolved directly from products table,
    not via product_portal_mapping (unlike portal CSV files).
    """
    resolver = PortalResolver(db)
    errors: list[UploadError] = []
    resolved: list[dict] = []

    for idx, row in enumerate(raw_rows, start=1):
        portal_name = str(row.get("portal", "")).strip()
        portal_id = resolver.portal_id(portal_name)
        if portal_id is None:
            errors.append(UploadError(row=idx, reason=f"Portal '{portal_name}' not found in DB"))
            continue

        sku = str(row.get("sku_code", "")).strip()
        if not sku:
            errors.append(UploadError(row=idx, reason="Empty sku_code"))
            continue

        # Master Excel resolution: sku_code → product_id (direct, not via portal mapping)
        product_id = resolver.product_id_by_sku(sku)
        if product_id is None:
            errors.append(UploadError(row=idx, reason=f"SKU '{sku}' not found in products table"))
            continue

        sale_date: Optional[date] = row.get("sale_date")
        if isinstance(sale_date, str):
            sale_date = _parse_date_ymd(sale_date)
        if sale_date is None:
            errors.append(UploadError(row=idx, reason=f"Invalid date (value: {row.get('sale_date')!r})"))
            continue

        resolved.append({
            "_portal_id": portal_id,
            "_product_id": product_id,
            "_sale_date": sale_date,
            "units_sold": float(row.get("units_sold", 0) or 0),
            "revenue": float(row.get("revenue", 0) or 0),
            "asp": row.get("asp") or None,
        })

    if not resolved:
        return UploadResult(
            file_type="", file_name="", rows_parsed=0,
            inserted=0, skipped=0, errors=errors, import_log_id=None,
        )

    # Single-pass upsert: INSERT ... ON CONFLICT (portal_id, product_id, sale_date) DO NOTHING
    # This eliminates the separate fetch-existing-keys phase (was 667 round trips for 333K rows).
    _INSERT_BATCH = 5000
    inserted = 0
    import_log_id = None

    try:
        for i in range(0, len(resolved), _INSERT_BATCH):
            batch = resolved[i : i + _INSERT_BATCH]
            stmt = pg_insert(DailySales).values([
                {
                    "portal_id": r["_portal_id"],
                    "product_id": r["_product_id"],
                    "sale_date": r["_sale_date"],
                    "units_sold": r["units_sold"],
                    "revenue": r["revenue"],
                    "asp": r["asp"],
                    "data_source": "master_excel",
                }
                for r in batch
            ]).on_conflict_do_update(
                index_elements=["portal_id", "product_id", "sale_date"],
                set_={
                    "units_sold": pg_insert(DailySales).excluded.units_sold,
                    "revenue": pg_insert(DailySales).excluded.revenue,
                    "asp": pg_insert(DailySales).excluded.asp,
                },
            )
            db.execute(stmt)
            inserted += len(batch)

        skipped = 0

        if inserted > 0:
            # Create one import log per portal so pipeline health tracks each
            portal_ids = {r["_portal_id"] for r in resolved}
            now = datetime.now(timezone.utc)
            for pid in portal_ids:
                pid_rows = [r for r in resolved if r["_portal_id"] == pid]
                log = ImportLog(
                    source_type="excel_import",
                    portal_id=pid,
                    file_name=filename,
                    import_date=min(r["_sale_date"] for r in pid_rows),
                    end_time=now,
                    status="success",
                    records_imported=len(pid_rows),
                )
                db.add(log)
            db.flush()
            import_log_id = log.id

        db.commit()
    except IntegrityError:
        db.rollback()
        inserted = 0
        skipped = 0
        errors.append(UploadError(row=0, reason="Database conflict — no rows were inserted. Try re-uploading."))
        logger.warning("IntegrityError during master Excel insert — all rows rolled back")

    return UploadResult(
        file_type="", file_name="", rows_parsed=0,
        inserted=inserted, skipped=skipped, errors=errors, import_log_id=import_log_id,
    )


# =============================================================================
# POST /sku-mapping
# =============================================================================

@router.post(
    "/sku-mapping",
    response_model=SkuMappingResult,
    summary="Upload SKU mapping file to sync product names and add new SKUs",
)
async def upload_sku_mapping(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """
    Accepts an .xlsx or .csv with at minimum a SKU column.

    Canonical template columns:
      SKU | Product Sub-Category | Product Name | Category |
      ASIN | FSN | Myntra (Style ID) | (Blinkit) Style ID | Swiggy Code | Zepto EAN

    Column detection is case-insensitive and supports alternate naming.
    Product Name is optional — if absent, runs in mapping-only mode
    (looks up existing products by SKU and syncs portal mappings).

    Returns counts of updated / added / skipped rows + mappings synced.
    """
    import pandas as pd
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from ..models.sales import ProductPortalMapping

    t_start = time.monotonic()
    filename = file.filename or "sku_mapping"
    content = await file.read()
    if len(content) > 20 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File exceeds 20 MB limit")

    # ── Parse file ────────────────────────────────────────────────────────────
    try:
        ext = (filename.rsplit(".", 1)[-1]).lower()
        if ext in ("xlsx", "xls"):
            df = pd.read_excel(io.BytesIO(content), dtype=str)
        else:
            df = pd.read_csv(io.BytesIO(content), dtype=str)
    except Exception as exc:
        raise HTTPException(status_code=422, detail={"message": f"Could not parse file: {exc}"})

    df = df.fillna("")
    df.columns = [str(c).strip() for c in df.columns]

    def find_col(keywords: list[str]) -> Optional[str]:
        for kw in keywords:
            for col in df.columns:
                if col.lower() == kw.lower():
                    return col
        for kw in keywords:
            for col in df.columns:
                if kw.lower() in col.lower():
                    return col
        return None

    sku_col      = find_col(["SKU", "sku_code", "sku code", "SKU CODE"])
    sub_cat_col  = find_col(["Product Sub-category", "sub_category", "sub-category", "subcategory", "Sub Category", "Sub-Category"])
    product_col  = find_col(["Product Name", "product_name", "product name", "PRODUCT NAME", "Product", "PRODUCT"])
    category_col = find_col(["Category", "category_name", "l2_name", "CATEGORY"])

    if not sku_col:
        raise HTTPException(status_code=422, detail={"message": f"Could not find SKU column. Columns found: {list(df.columns)}"})

    # Portal columns: (search keywords, portal name in DB)
    _PORTAL_COLS = [
        (["ASIN"],                                                              "amazon"),
        (["FSN"],                                                               "flipkart"),
        (["FSN"],                                                               "flipkart_minutes"),  # same FSN, Minutes storefront
        (["Myntra (Style ID)", "STYLE ID(Myntra)", "Myntra Style ID", "Myntra"],"myntra"),
        (["(Blinkit) Style ID", "Blinkit Style ID", "STYLE ID(Blinkit)"],       "blinkit"),
        (["Swiggy Code", "SWIGGY CODE"],                                        "swiggy"),
        (["Zepto EAN", "EAN CODE", "EAN"],                                      "zepto"),
    ]
    portal_col_map: list[tuple[str, int]] = []  # (col_name, portal_id)
    portal_id_rows = db.execute(
        __import__("sqlalchemy").text("SELECT name, id FROM portals")
    ).fetchall()
    portal_name_to_id = {r[0]: r[1] for r in portal_id_rows}
    for keywords, portal_name in _PORTAL_COLS:
        col = find_col(keywords)
        pid = portal_name_to_id.get(portal_name)
        if col and pid:
            portal_col_map.append((col, pid))

    rows_parsed = len(df)
    updated = added = skipped = mappings_synced = 0
    errors: list[str] = []

    # Build category name → id lookup if category column present
    cat_name_to_id: dict[str, int] = {}
    if category_col:
        from ..models.metadata import ProductCategory  # type: ignore
        cats = db.query(ProductCategory).all()
        for c in cats:
            if c.l2_name:
                cat_name_to_id[c.l2_name.lower().strip()] = c.id
            if c.l1_name:
                cat_name_to_id[c.l1_name.lower().strip()] = c.id

    # ── Pass 1: upsert products ───────────────────────────────────────────────
    sku_to_product_id: dict[str, int] = {}
    try:
        for _, row in df.iterrows():
            sku = str(row.get(sku_col, "")).strip()
            if not sku or sku.lower() in ("nan", ""):
                skipped += 1
                continue

            if product_col:
                # Full mode: upsert product name + category
                product_name = str(row.get(product_col, "")).strip()
                if not product_name or product_name.lower() in ("nan", ""):
                    skipped += 1
                    continue

                sub_category: Optional[str] = None
                if sub_cat_col:
                    raw = str(row.get(sub_cat_col, "")).strip()
                    if raw and raw.lower() not in ("nan", ""):
                        sub_category = raw

                category_id: Optional[int] = None
                if category_col:
                    cat_raw = str(row.get(category_col, "")).strip().lower()
                    category_id = cat_name_to_id.get(cat_raw)

                existing = db.query(Product).filter(Product.sku_code == sku).first()
                if existing:
                    existing.product_name = product_name
                    if sub_category is not None:
                        existing.sub_category = sub_category
                    if category_id is not None:
                        existing.category_id = category_id
                    sku_to_product_id[sku] = existing.id
                    updated += 1
                else:
                    new_product = Product(
                        sku_code=sku,
                        product_name=product_name,
                        sub_category=sub_category,
                        category_id=category_id,
                        unit_type="pieces",
                    )
                    db.add(new_product)
                    db.flush()  # get the new id
                    sku_to_product_id[sku] = new_product.id
                    added += 1
            else:
                # Mapping-only mode: look up existing product by SKU
                existing = db.query(Product).filter(Product.sku_code == sku).first()
                if existing:
                    sku_to_product_id[sku] = existing.id
                    updated += 1
                else:
                    skipped += 1

        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception("Error processing SKU mapping file %s", filename)
        raise HTTPException(status_code=500, detail={"message": f"Database error: {exc}"})

    # ── Pass 2: upsert portal mappings ────────────────────────────────────────
    if portal_col_map and sku_to_product_id:
        mapping_rows: dict[tuple, dict] = {}  # keyed by (portal_id, portal_sku) to deduplicate
        for _, row in df.iterrows():
            sku = str(row.get(sku_col, "")).strip()
            product_id = sku_to_product_id.get(sku)
            if not product_id:
                continue
            for col_name, portal_id in portal_col_map:
                val = str(row.get(col_name, "")).strip()
                if not val or val.lower() in ("nan", "0", ""):
                    continue
                mapping_rows[(portal_id, val)] = {
                    "product_id": product_id,
                    "portal_id": portal_id,
                    "portal_sku": val,
                }

        deduped_rows = list(mapping_rows.values())
        if deduped_rows:
            try:
                _BATCH = 500
                for i in range(0, len(deduped_rows), _BATCH):
                    batch = deduped_rows[i: i + _BATCH]
                    stmt = pg_insert(ProductPortalMapping).values(batch).on_conflict_do_update(
                        index_elements=["portal_id", "portal_sku"],
                        set_={
                            "product_id": pg_insert(ProductPortalMapping).excluded.product_id,
                            "updated_at": __import__("sqlalchemy").func.now(),
                        },
                    )
                    db.execute(stmt)
                db.commit()
                mappings_synced = len(deduped_rows)
            except Exception as exc:
                db.rollback()
                logger.exception("Error upserting portal mappings from SKU file %s", filename)
                errors.append(f"Portal mapping upsert failed: {exc}")

    return SkuMappingResult(
        file_name=filename,
        rows_parsed=rows_parsed,
        updated=updated,
        added=added,
        skipped=skipped,
        mappings_synced=mappings_synced,
        errors=errors,
        time_taken_s=round(time.monotonic() - t_start, 1),
    )


# =============================================================================
# Helpers
# =============================================================================

_FETCH_BATCH = 500  # PostgreSQL stack depth limit with tuple IN() — stay well under


def _fetch_existing_daily_keys(db: Session, keys: list[tuple]) -> set[tuple]:
    if not keys:
        return set()
    existing: set[tuple] = set()
    for i in range(0, len(keys), _FETCH_BATCH):
        batch = keys[i : i + _FETCH_BATCH]
        rows = db.execute(
            select(DailySales.portal_id, DailySales.product_id, DailySales.sale_date).where(
                tuple_(DailySales.portal_id, DailySales.product_id, DailySales.sale_date).in_(batch)
            )
        ).fetchall()
        existing.update((r[0], r[1], r[2]) for r in rows)
    return existing


def _fetch_existing_inventory_keys(db: Session, keys: list[tuple]) -> set[tuple]:
    if not keys:
        return set()
    existing: set[tuple] = set()
    for i in range(0, len(keys), _FETCH_BATCH):
        batch = keys[i : i + _FETCH_BATCH]
        rows = db.execute(
            select(
                InventorySnapshot.portal_id,
                InventorySnapshot.product_id,
                InventorySnapshot.snapshot_date,
            ).where(
                tuple_(
                    InventorySnapshot.portal_id,
                    InventorySnapshot.product_id,
                    InventorySnapshot.snapshot_date,
                ).in_(batch)
            )
        ).fetchall()
        existing.update((r[0], r[1], r[2]) for r in rows)
    return existing


def _insert_city_sales(db: Session, rows: list[dict], resolver: PortalResolver) -> None:
    """Upsert city_daily_sales rows for portal CSV files. Skips unknown cities."""
    # Deduplicate by composite key first
    keys = set()
    city_rows = []
    for row in rows:
        city_name = str(row.get("city", "")).strip()
        if not city_name:
            continue
        city_id = resolver.city_id(city_name)
        if city_id is None:
            continue
        key = (row["_portal_id"], row["_product_id"], city_id, row["_sale_date"])
        if key in keys:
            continue
        keys.add(key)
        city_rows.append({
            "portal_id": row["_portal_id"],
            "product_id": row["_product_id"],
            "city_id": city_id,
            "sale_date": row["_sale_date"],
            "units_sold": row.get("quantity_sold", 0),
            "revenue": row.get("revenue", 0),
            "discount_amount": row.get("discount_amount", 0),
            "net_revenue": row.get("net_revenue", row.get("revenue", 0)),
            "order_count": row.get("order_count", 0),
            "data_source": "portal_csv",
        })
    if city_rows:
        _BATCH = 500
        try:
            for i in range(0, len(city_rows), _BATCH):
                batch = city_rows[i : i + _BATCH]
                stmt = pg_insert(CityDailySales).values(batch).on_conflict_do_update(
                    index_elements=["portal_id", "product_id", "sale_date", "city_id"],
                    set_={
                        "units_sold": pg_insert(CityDailySales).excluded.units_sold,
                        "revenue": pg_insert(CityDailySales).excluded.revenue,
                        "discount_amount": pg_insert(CityDailySales).excluded.discount_amount,
                        "net_revenue": pg_insert(CityDailySales).excluded.net_revenue,
                        "order_count": pg_insert(CityDailySales).excluded.order_count,
                    },
                )
                db.execute(stmt)
        except IntegrityError:
            db.rollback()
            logger.warning("IntegrityError upserting city_daily_sales")


def _aggregate_to_daily(rows: list[dict]) -> list[dict]:
    """Aggregate city-level rows to (portal_id, product_id, sale_date) grain."""
    agg: dict[tuple, dict] = defaultdict(lambda: {"units_sold": 0.0, "revenue": 0.0})
    for row in rows:
        key = (row["_portal_id"], row["_product_id"], row["_sale_date"])
        agg[key]["units_sold"] += float(row.get("quantity_sold", 0) or 0)
        agg[key]["revenue"] += float(row.get("revenue", 0) or 0)

    result = []
    for (portal_id, product_id, sale_date), totals in agg.items():
        units = totals["units_sold"]
        revenue = totals["revenue"]
        asp = round(revenue / units, 2) if units > 0 else None
        result.append({
            "portal_id": portal_id,
            "product_id": product_id,
            "sale_date": sale_date,
            "units_sold": units,
            "revenue": revenue,
            "asp": asp,
        })
    return result
