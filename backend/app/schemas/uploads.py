"""
Pydantic schemas for the file upload API.
"""
from enum import Enum
from typing import Optional

from pydantic import BaseModel


class UploadFileType(str, Enum):
    MASTER_EXCEL = "master_excel"
    BLINKIT_SALES = "blinkit_sales"
    BLINKIT_INVENTORY = "blinkit_inventory"
    SWIGGY_SALES = "swiggy_sales"
    SWIGGY_INVENTORY = "swiggy_inventory"
    ZEPTO_SALES = "zepto_sales"
    ZEPTO_INVENTORY = "zepto_inventory"
    EASYECOM_SALES = "easyecom_sales"
    AMAZON_PI = "amazon_pi"
    FLIPKART_APPLIANCES = "flipkart_appliances"
    FLIPKART_KITCHEN = "flipkart_kitchen"
    FLIPKART_APPLIANCES_ATP = "flipkart_appliances_atp"
    FLIPKART_KITCHEN_ATP = "flipkart_kitchen_atp"


FILE_TYPE_META: dict[str, dict] = {
    UploadFileType.MASTER_EXCEL: {
        "label": "Master Excel (All Portals)",
        "description": "SOLARA Daily Sales Tracking FY 25-26.xlsx — multi-sheet workbook covering all portals",
        "target_tables": ["daily_sales", "inventory_snapshots", "monthly_targets", "monthly_ad_spend"],
    },
    UploadFileType.BLINKIT_SALES: {
        "label": "Blinkit Sales CSV",
        "description": "Blinkit portal daily sales export with item_id, date, quantity, city columns",
        "target_tables": ["city_daily_sales", "daily_sales"],
    },
    UploadFileType.BLINKIT_INVENTORY: {
        "label": "Blinkit Inventory CSV",
        "description": "Blinkit portal inventory snapshot with item_id, backend/frontend stock columns",
        "target_tables": ["inventory_snapshots"],
    },
    UploadFileType.SWIGGY_SALES: {
        "label": "Swiggy Sales CSV",
        "description": "Swiggy portal sales export with ITEM_CODE, date, GMV, area_name columns",
        "target_tables": ["city_daily_sales", "daily_sales"],
    },
    UploadFileType.SWIGGY_INVENTORY: {
        "label": "Swiggy Inventory CSV",
        "description": "Swiggy portal inventory snapshot with ITEM_CODE, date, stock columns",
        "target_tables": ["inventory_snapshots"],
    },
    UploadFileType.ZEPTO_SALES: {
        "label": "Zepto Sales CSV",
        "description": "Zepto portal sales export with SKU Number, Date (DD-MM-YYYY), Units, GMV, City columns",
        "target_tables": ["city_daily_sales", "daily_sales"],
    },
    UploadFileType.ZEPTO_INVENTORY: {
        "label": "Zepto Inventory CSV",
        "description": "Zepto portal inventory snapshot with SKU Number, Date, Units, City columns",
        "target_tables": ["inventory_snapshots"],
    },
    UploadFileType.EASYECOM_SALES: {
        "label": "EasyEcom Sales CSV",
        "description": "EasyEcom mini sales report (CSV from ZIP). Rows are split by MP Name: Shopify, Meesho, Nykaa Fashion, CRED, Vaaree, Offline are imported; Amazon, Flipkart and Myntra rows are skipped. Cancelled orders excluded automatically.",
        "target_tables": ["city_daily_sales", "daily_sales"],
    },
    UploadFileType.AMAZON_PI: {
        "label": "Amazon PI ASIN Revenue Report",
        "description": "Amazon PI ASIN-wise revenue and unit sales report (xlsx/csv)",
        "target_tables": ["daily_sales"],
    },
    UploadFileType.FLIPKART_APPLIANCES: {
        "label": "Flipkart Appliances Sales",
        "description": "Flipkart Appliances daily sales report. Columns: full_date, Units, product_id (FSN). Accepts .csv or .xlsx.",
        "target_tables": ["daily_sales"],
    },
    UploadFileType.FLIPKART_KITCHEN: {
        "label": "Flipkart Kitchen Sales",
        "description": "Flipkart Kitchen daily sales report. Columns: order_date_key, fsn, units, gmv, business_type (\"Sum of units\" / \"Sum of gmv\" pivot exports also accepted). Rows are split by business_type: HYPERLOCAL goes to Flipkart Minutes, the rest to Flipkart Alpha. Accepts .csv or .xlsx.",
        "target_tables": ["daily_sales"],
    },
    UploadFileType.FLIPKART_APPLIANCES_ATP: {
        "label": "Flipkart Appliances ATP Inventory",
        "description": "Flipkart Appliances ATP (Available to Promise) inventory dump. Columns: FC, ATP, product_detail_fsn, geo_dim_zone. ATP is aggregated across all FCs per FSN.",
        "target_tables": ["inventory_snapshots"],
    },
    UploadFileType.FLIPKART_KITCHEN_ATP: {
        "label": "Flipkart Kitchen ATP Inventory",
        "description": "Flipkart Kitchen ATP inventory dump. Columns: brand, fsn, Zone, inventory_item_warehouse_id, inventory_item_atp. ATP is aggregated across all warehouses per FSN.",
        "target_tables": ["inventory_snapshots"],
    },
}


class FileTypeInfo(BaseModel):
    value: str
    label: str
    description: str
    target_tables: list[str]


class UploadError(BaseModel):
    row: int
    reason: str


class UploadResult(BaseModel):
    file_type: str
    file_name: str
    rows_parsed: int
    inserted: int
    skipped: int
    errors: list[UploadError]
    import_log_id: Optional[int] = None
    time_taken_s: Optional[float] = None
