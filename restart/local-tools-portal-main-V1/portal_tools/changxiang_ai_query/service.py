"""Deterministic read-only business queries for the Changxiang mirror.

DeepSeek is deliberately limited to intent parsing. It receives only the
user's question and a strict JSON contract. Mirror rows and calculated results
never leave the local server on this high-accuracy path; all business calculations
below are deterministic and use validated, published mirror generations.  The
separate general-agent fallback has its own explicit data-sharing boundary.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol

from portal_tools.q8_data.active_catalog import (
    ActiveCatalogReadError,
    ActiveCatalogReader,
    ActiveModule,
)

from .semantic_layer import resolve_module_hints
from .business_policy import PURCHASE_PLAN_POLICY_PROMPT, requires_purchase_plan_report, is_explicit_document_query
from .product_identity import matches_keycode, primary_keycode
from .source_integrity import SourceIntegrityError, deduplicate_headers, validate_detail_table
from .freshness import catalog_sources, overview_freshness, publication_label


MAX_QUESTION_LENGTH = 500
MAX_FILTER_LENGTH = 120
MAX_KEYCODE_LENGTH = 80
MAX_QUERY_DAYS = 365
MAX_SEARCH_GROUPS = 4
MAX_SEARCH_TERMS_PER_GROUP = 8
MAX_SEARCH_TERM_LENGTH = 40
MAX_AI_PARSE_ATTEMPTS = 2
MAX_DETAIL_DOCUMENTS = 2_000
MAX_RESULT_RECORDS = 20
MAX_FIXED_SUMMARY_SOURCE_ROWS = 100_000

COMPLETED_SHIPMENT_STATUSES = frozenset({"已出货", "提单确认", "收缴提单发票"})
CANCELLED_STATUSES = frozenset({"已作废", "取消", "已取消", "作废"})
SUPPORTED_INTENTS = frozenset(
    {
        "shipment_history",
        "shipment_schedule",
        "shipment_document_history",
        "shipment_document_schedule",
        "shipment_document_recent",
        "customer_shipment_document_summary",
        "sales_next_delivery",
        "sales_delivery_window",
        "next_delivery",
        "delivery_window",
        "sales_order_status",
        "customer_po_contents",
        "customer_open_orders",
        "customer_open_order_products",
        "purchase_order_status",
        "purchase_due",
        "purchase_overdue",
        "stock_lookup",
        "product_activity",
        "purchase_plan_status",
        "shipment_status",
        "customer_profile",
        "supplier_profile",
        "item_profile",
        "quotation_status",
        "inspection_report_status",
        "sales_order_updates",
        "sales_order_creations",
        "sales_order_amount_window",
        "customer_sales_summary",
        "sales_order_completion_summary",
        "cancelled_sales_orders",
        "supplier_open_orders",
        "purchase_plan_uncontracted",
        "purchase_due_window",
        "supplier_purchase_summary",
        "purchase_order_updates",
        "shipment_recent",
        "customer_shipment_summary",
        "shipping_plan_window",
        "warehouse_inbound_recent",
        "warehouse_outbound_recent",
        "customer_income_summary",
        "supplier_payment_summary",
        "billing_notice_status",
        "settlement_document_status",
        "export_rebate_status",
        "order_profit_summary",
        "complaint_status",
        "send_sample_status",
        "receive_sample_status",
    }
)
_CUSTOMER_PO_LABEL_PATTERN = (
    r"(?:P\s*/?\s*O|purchase\s+order|客户合同(?:号)?)"
)
_CUSTOMER_PO_TOKEN_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._/-]{2,79}"
_SUPPLIER_PURCHASE_PATTERN = re.compile(
    rf"(?:供应商\s*{_CUSTOMER_PO_LABEL_PATTERN}|采购(?:合同|订单))",
    re.IGNORECASE,
)
_CUSTOMER_PO_BEFORE_LABEL_PATTERN = re.compile(
    rf"(?P<order>{_CUSTOMER_PO_TOKEN_PATTERN})\s*(?:这个|这张|的)?\s*"
    rf"(?:客户\s*)?{_CUSTOMER_PO_LABEL_PATTERN}",
    re.IGNORECASE,
)
_CUSTOMER_PO_AFTER_LABEL_PATTERN = re.compile(
    rf"(?:客户\s*)?{_CUSTOMER_PO_LABEL_PATTERN}\s*(?:号)?\s*"
    rf"(?:为|是|[:：])?\s*(?P<order>{_CUSTOMER_PO_TOKEN_PATTERN})",
    re.IGNORECASE,
)
_CUSTOMER_RECENT_ORDERS_PATTERN = re.compile(
    r"^(?:最近|近期|目前|现在)?\s*(?P<customer>[A-Za-z][A-Za-z0-9 .&'()/_-]{1,78}?)\s*"
    r"(?:最近|近期|目前|现在)?\s*(?:出(?:的|了)?|在出|待出|未出完|要出)\s*"
    r"(?:哪些|什么|多少)?\s*(?:订单|合同)(?:\s*(?:是|有)?\s*(?:哪些|什么|多少))?[？?]?$",
    re.IGNORECASE,
)
_CUSTOMER_OPEN_ORDER_PRODUCTS_PATTERN = re.compile(
    r"^(?:最近|近期|目前|现在)?\s*(?:客户\s*)?"
    r"(?P<customer>[A-Za-z][A-Za-z0-9 .&'()/_-]{1,78}?)\s*"
    r"(?:的\s*)?"
    r"(?:(?:最近|近期|目前|现在|关联|上述|这些|未完成|待出|在出|仍有未出数量的)\s*)*"
    r"(?:销售)?(?:订单|合同).*(?:产品|货品)(?:是|有)?(?:哪些|什么)?[？?]?$",
    re.IGNORECASE,
)


class ChangxiangAIQueryError(RuntimeError):
    """A safe, user-displayable query failure."""

    def __init__(self, message: str, *, code: str = "query_error") -> None:
        super().__init__(message)
        self.code = str(code or "query_error")


@dataclass(frozen=True, slots=True)
class QueryIntent:
    intent: str
    keycode: str = ""
    include_today: bool = True
    order_no: str = ""
    customer: str = ""
    supplier: str = ""
    days: int = 0
    search_groups: tuple[tuple[str, ...], ...] = ()
    lookback_days: int = 0
    lookahead_days: int = 0


@dataclass(frozen=True, slots=True)
class QueryAnswer:
    intent: str
    answer: str
    facts: tuple[dict[str, str], ...]
    evidence: tuple[str, ...]
    warnings: tuple[str, ...]
    cutoff_label: str
    source_generation: str
    category_label: str = ""
    record_columns: tuple[dict[str, str], ...] = ()
    records: tuple[dict[str, str], ...] = ()
    record_count: int = 0
    suggestions: tuple[str, ...] = ()
    model_route: str = ""
    query_filters: tuple[str, ...] = ()
    query_plan: tuple[str, ...] = ()
    escalation_reason: str = ""
    first_token_ms: int = 0
    total_duration_ms: int = 0
    query_failure_count: int = 0
    business_policy_version: str = ""
    verification_status: str = "verified"
    report_sections: tuple[dict[str, object], ...] = ()
    source_binding_version: str = ""

    def as_view(self) -> dict[str, object]:
        return {
            "intent": self.intent,
            "answer": self.answer,
            "facts": [dict(item) for item in self.facts],
            "evidence": list(self.evidence),
            "warnings": list(self.warnings),
            "cutoff_label": self.cutoff_label,
            "source_generation": self.source_generation,
            "category_label": self.category_label,
            "record_columns": [dict(item) for item in self.record_columns],
            "records": [dict(item) for item in self.records],
            "record_count": self.record_count,
            "suggestions": list(self.suggestions),
            "model_route": self.model_route,
            "query_filters": list(self.query_filters),
            "query_plan": list(self.query_plan),
            "escalation_reason": self.escalation_reason,
            "first_token_ms": self.first_token_ms,
            "total_duration_ms": self.total_duration_ms,
            "query_failure_count": self.query_failure_count,
            "business_policy_version": self.business_policy_version,
            "verification_status": self.verification_status,
            "report_sections": deepcopy(list(self.report_sections)),
            **({"source_binding_version": self.source_binding_version} if self.source_binding_version else {}),
        }


@dataclass(frozen=True, slots=True)
class FixedLookupSpec:
    table: str
    module_name: str
    entity_label: str
    category_label: str
    identifier_fields: tuple[str, ...]
    fuzzy_name_fields: tuple[str, ...]
    display_fields: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class FixedSummarySpec:
    table: str
    module_name: str
    entity_label: str
    category_label: str
    parameter_fields: tuple[tuple[str, tuple[str, ...]], ...]
    required_parameters: tuple[str, ...]
    distinct_field: str
    display_fields: tuple[tuple[str, str], ...]
    date_field: str = ""
    date_direction: str = ""
    default_days: int = 0
    status_field: str = ""
    status_mode: str = ""
    positive_field: str = ""
    blank_field: str = ""
    amount_field: str = ""
    currency_field: str = ""
    count_unit: str = "张"


FIXED_LOOKUP_SPECS: dict[str, FixedLookupSpec] = {
    "purchase_plan_status": FixedLookupSpec(
        table="PurchasePlans",
        module_name="采购计划",
        entity_label="采购计划",
        category_label="采购与工厂",
        identifier_fields=("PurchasePlanNo",),
        fuzzy_name_fields=(),
        display_fields=(
            ("PurchasePlanNo", "采购计划"),
            ("SalesOrderNo", "销售合同"),
            ("CustomerContractNo", "客户 PO"),
            ("CustomerShortName", "客户"),
            ("SupplierShortName", "工厂"),
            ("PurchShippingDate", "采购交期"),
            ("DeliveryDate", "交货日期"),
            ("CanSplited", "是否分解"),
            ("PurchaseOrderNo", "采购合同"),
            ("PurchaseUserName", "采购员"),
            ("Remark", "备注"),
            ("mtime", "最后更新"),
        ),
    ),
    "shipment_status": FixedLookupSpec(
        table="Shipments",
        module_name="出运明细",
        entity_label="出运单/发票",
        category_label="出运与单证",
        identifier_fields=("ShipmentNO", "InvoiceNO", "BLNO"),
        fuzzy_name_fields=(),
        display_fields=(
            ("ShipmentNO", "出运单"),
            ("InvoiceNO", "发票号"),
            ("BLNO", "提单号"),
            ("SalesOrderNo", "销售合同"),
            ("CustomerContractNo", "客户 PO"),
            ("CustomerShortName", "客户"),
            ("ShippingDate", "出运日期"),
            ("ShipmentStatus", "出运状态"),
            ("TotalAmount", "出运金额"),
            ("Currency", "币种"),
            ("mtime", "最后更新"),
        ),
    ),
    "customer_profile": FixedLookupSpec(
        table="Customers",
        module_name="客户资料",
        entity_label="客户",
        category_label="客户资料",
        identifier_fields=("CustomerNo", "CustomerShortName", "CustomerCorpName", "Name"),
        fuzzy_name_fields=("CustomerShortName", "CustomerCorpName", "Name"),
        display_fields=(
            ("CustomerNo", "客户编号"),
            ("CustomerShortName", "客户简称"),
            ("CustomerCorpName", "客户公司"),
            ("Name", "联系人"),
            ("Country", "国家/地区"),
            ("State", "状态"),
            ("Salesman", "销售员"),
            ("Payment", "付款方式"),
            ("TermOfPrice", "价格条款"),
            ("TotalSales", "累计销售额"),
            ("TotalShipments", "累计出运额"),
            ("mtime", "最后更新"),
        ),
    ),
    "supplier_profile": FixedLookupSpec(
        table="Suppliers",
        module_name="工厂资料",
        entity_label="工厂/供应商",
        category_label="采购与工厂",
        identifier_fields=("SupplierNo", "SupplierShortName", "SupplierCorpName", "Name"),
        fuzzy_name_fields=("SupplierShortName", "SupplierCorpName", "Name"),
        display_fields=(
            ("SupplierNo", "工厂编号"),
            ("SupplierShortName", "工厂简称"),
            ("SupplierCorpName", "工厂公司"),
            ("Name", "联系人"),
            ("Province", "省份"),
            ("City", "城市"),
            ("State", "状态"),
            ("CooperationLevel", "合作等级"),
            ("CreditLevel", "信用等级"),
            ("QualityCertification", "质量认证"),
            ("TotalProcurement", "累计采购额"),
            ("TotalShipments", "累计出运额"),
            ("mtime", "最后更新"),
        ),
    ),
    "item_profile": FixedLookupSpec(
        table="Items",
        module_name="产品资料",
        entity_label="产品",
        category_label="产品与库存",
        identifier_fields=("ItemNo", "Keycode", "Barcode"),
        fuzzy_name_fields=("CHNItemName", "ENGItemName", "CName", "ItemName"),
        display_fields=(
            ("ItemNo", "Keycode/货号"),
            ("Barcode", "条码"),
            ("CHNItemName", "中文品名"),
            ("ENGItemName", "英文品名"),
            ("CHNSpecification", "中文规格"),
            ("ENGSpecification", "英文规格"),
            ("SupplierShortName", "默认工厂"),
            ("StockQTY", "产品资料库存"),
            ("SafetyStock", "安全库存"),
            ("PurchaseCurrency", "采购币种"),
            ("PurchasePrice", "采购价"),
            ("Currency", "销售币种"),
            ("SalesPrice", "销售价"),
            ("mtime", "最后更新"),
        ),
    ),
    "quotation_status": FixedLookupSpec(
        table="Quotations",
        module_name="客户报价",
        entity_label="客户报价单",
        category_label="销售与报价",
        identifier_fields=("QuotationNo", "QuoteNo", "QuotationCode"),
        fuzzy_name_fields=(),
        display_fields=(
            ("QuotationNo", "报价单号"),
            ("CustomerShortName", "客户"),
            ("QuotationDate", "报价日期"),
            ("ExpiryDate", "有效期"),
            ("QuotationStatus", "状态"),
            ("TotalSalesAmount", "报价金额"),
            ("TotalPurchaseAmount", "采购金额"),
            ("Currency", "币种"),
            ("Salesman", "销售员"),
            ("mtime", "最后更新"),
        ),
    ),
    "inspection_report_status": FixedLookupSpec(
        table="InspectionReports",
        module_name="验货报告",
        entity_label="验货报告关联单据",
        category_label="采购与验货",
        identifier_fields=("PurchaseOrderNo", "SalesOrderNo", "CustomerContractNo"),
        fuzzy_name_fields=(),
        display_fields=(
            ("PurchaseOrderNo", "采购合同"),
            ("SalesOrderNo", "销售合同"),
            ("CustomerContractNo", "客户 PO"),
            ("SupplierShortName", "工厂"),
            ("CustomerShortName", "客户"),
            ("Date", "验货日期"),
            ("InspectionStaff", "验货员"),
            ("Results", "验货结果"),
            ("FinalConclusion", "最终结论"),
            ("RectificationViews", "整改意见"),
            ("NegativeRate", "不良率"),
            ("Times", "验货次数"),
            ("mtime", "最后更新"),
        ),
    ),
    "billing_notice_status": FixedLookupSpec(
        table="BillNotifies",
        module_name="开票通知",
        entity_label="开票通知",
        category_label="财务与结算",
        identifier_fields=("BillNotifyNo", "InvoiceNO", "PurchaseOrderNo"),
        fuzzy_name_fields=(),
        display_fields=(
            ("BillNotifyNo", "开票编号"),
            ("InvoiceNO", "发票号"),
            ("PurchaseOrderNo", "采购合同"),
            ("SupplierShortName", "工厂"),
            ("Date", "通知日期"),
            ("TotalBillAmount", "应开票金额"),
            ("BilledAmount", "已开票金额"),
            ("TotalUnBilledAmount1", "未开票金额"),
            ("PurchaseCurrency", "币种"),
            ("Paymentcompleted", "付款完成"),
            ("mtime", "最后更新"),
        ),
    ),
    "settlement_document_status": FixedLookupSpec(
        table="SettlementDocuments",
        module_name="结汇单据",
        entity_label="结汇单据",
        category_label="财务与结算",
        identifier_fields=("InvoiceNO", "SalesOrderNo", "CustomerContractNo"),
        fuzzy_name_fields=(),
        display_fields=(
            ("InvoiceNO", "发票号"),
            ("SalesOrderNo", "销售合同"),
            ("CustomerContractNo", "客户 PO"),
            ("CustomerShortName", "客户"),
            ("ShippingDate", "出运日期"),
            ("TotalSalesAmount", "销售金额"),
            ("Currency", "币种"),
            ("Payment", "付款方式"),
            ("IncomeBankNO", "收款银行"),
            ("mtime", "最后更新"),
        ),
    ),
    "export_rebate_status": FixedLookupSpec(
        table="ExportRebates",
        module_name="退税管理",
        entity_label="出口退税记录",
        category_label="财务与结算",
        identifier_fields=("ExportRebatesNo", "InvoiceNO"),
        fuzzy_name_fields=(),
        display_fields=(
            ("ExportRebatesNo", "退税编号"),
            ("InvoiceNO", "发票号"),
            ("CustomerShortName", "客户"),
            ("Date", "日期"),
            ("TaxRebateReceivable", "应退税额"),
            ("ExportRebatesed", "已退税额"),
            ("UnExportRebates", "未退税额"),
            ("Retired", "退税状态"),
            ("Exporter", "出口公司"),
            ("mtime", "最后更新"),
        ),
    ),
    "order_profit_summary": FixedLookupSpec(
        table="ProfitAccounting",
        module_name="利润核算",
        entity_label="利润核算单据",
        category_label="财务与结算",
        identifier_fields=("KeyNo", "SalesOrderNo", "CustomerContractNo"),
        fuzzy_name_fields=(),
        display_fields=(
            ("KeyNo", "核算单号"),
            ("SalesOrderNo", "销售合同"),
            ("CustomerContractNo", "客户 PO"),
            ("CustomerShortName", "客户"),
            ("TotalSalesAmount", "销售金额"),
            ("TotalPurchaseAmount", "采购金额"),
            ("TotalCosts", "总成本"),
            ("Profit", "利润"),
            ("ProfitRate", "利润率"),
            ("Currency", "币种"),
            ("mtime", "最后更新"),
        ),
    ),
    "complaint_status": FixedLookupSpec(
        table="Complaints",
        module_name="客诉管理",
        entity_label="客诉记录",
        category_label="质量与售后",
        identifier_fields=("ComplaintNo", "SalesOrderNo", "PurchaseOrderNo", "InvoiceNO"),
        fuzzy_name_fields=(),
        display_fields=(
            ("ComplaintNo", "客诉编号"),
            ("SalesOrderNo", "销售合同"),
            ("PurchaseOrderNo", "采购合同"),
            ("InvoiceNO", "发票号"),
            ("CustomerShortName", "客户"),
            ("SupplierShortName", "工厂"),
            ("Date", "客诉日期"),
            ("ComplaintCause", "客诉原因"),
            ("DutyAnalysis", "责任分析"),
            ("ProgressResult", "处理结果"),
            ("ClaimAmount", "索赔金额"),
            ("Currency", "币种"),
            ("mtime", "最后更新"),
        ),
    ),
    "send_sample_status": FixedLookupSpec(
        table="SendSamples",
        module_name="寄样管理",
        entity_label="寄样记录",
        category_label="样品与开发",
        identifier_fields=("TNTNo",),
        fuzzy_name_fields=(),
        display_fields=(
            ("TNTNo", "运单号"),
            ("PartnerShortName", "客户/伙伴"),
            ("SendDate", "寄出日期"),
            ("ReceiveDate", "签收日期"),
            ("SendSampleStatus", "寄样状态"),
            ("Exepressname", "快递公司"),
            ("TotalQty", "样品数量"),
            ("Currency", "币种"),
            ("SampleAmount", "样品金额"),
            ("Salesman", "销售员"),
            ("mtime", "最后更新"),
        ),
    ),
    "receive_sample_status": FixedLookupSpec(
        table="ReceiveSamples",
        module_name="收样管理",
        entity_label="收样记录",
        category_label="样品与开发",
        identifier_fields=("TNTNo",),
        fuzzy_name_fields=(),
        display_fields=(
            ("TNTNo", "运单号"),
            ("PartnerShortName", "工厂/伙伴"),
            ("Date", "收样日期"),
            ("ReceiveSampleStatus", "收样状态"),
            ("ExpressCorp", "快递公司"),
            ("TotalQty", "样品数量"),
            ("PurchaseCurrency", "币种"),
            ("SampleAmount", "样品金额"),
            ("Salesman", "负责人"),
            ("mtime", "最后更新"),
        ),
    ),
}


FIXED_SUMMARY_SPECS: dict[str, FixedSummarySpec] = {
    "sales_order_updates": FixedSummarySpec(
        table="SalesOrders", module_name="销售合同", entity_label="更新销售订单",
        category_label="销售与客户",
        parameter_fields=(("customer", ("CustomerShortName", "CustomerNo")),),
        required_parameters=(), distinct_field="SalesOrderNo",
        display_fields=(("SalesOrderNo", "销售合同"), ("CustomerContractNo", "客户 PO"),
                        ("CustomerShortName", "客户"), ("mtime", "更新时间"),
                        ("SalesOrderStatus", "状态"), ("TotalSalesAmount", "销售金额"),
                        ("Currency", "币种")),
        date_field="mtime", date_direction="past", default_days=7,
        status_field="SalesOrderStatus", amount_field="TotalSalesAmount",
        currency_field="Currency",
    ),
    "sales_order_creations": FixedSummarySpec(
        table="SalesOrders", module_name="销售合同", entity_label="新增销售订单",
        category_label="销售与客户",
        parameter_fields=(("customer", ("CustomerShortName", "CustomerNo")),),
        required_parameters=(), distinct_field="SalesOrderNo",
        display_fields=(("SalesOrderNo", "销售合同"), ("CustomerContractNo", "客户 PO"),
                        ("CustomerShortName", "客户"), ("ctime", "创建时间"),
                        ("DeliveryDate", "交期"), ("TotalSalesAmount", "销售金额"),
                        ("Currency", "币种")),
        date_field="ctime", date_direction="past", default_days=7,
        status_field="SalesOrderStatus", amount_field="TotalSalesAmount",
        currency_field="Currency",
    ),
    "sales_order_amount_window": FixedSummarySpec(
        table="SalesOrders", module_name="销售合同", entity_label="销售订单",
        category_label="销售与客户",
        parameter_fields=(("customer", ("CustomerShortName", "CustomerNo")),),
        required_parameters=(), distinct_field="SalesOrderNo",
        display_fields=(("SalesOrderNo", "销售合同"), ("CustomerContractNo", "客户 PO"),
                        ("CustomerShortName", "客户"), ("OrderDate", "订单日期"),
                        ("TotalSalesAmount", "销售金额"), ("Currency", "币种"),
                        ("SalesOrderStatus", "状态")),
        date_field="OrderDate", date_direction="past", default_days=30,
        status_field="SalesOrderStatus", status_mode="open", amount_field="TotalSalesAmount",
        currency_field="Currency",
    ),
    "customer_sales_summary": FixedSummarySpec(
        table="SalesOrders", module_name="销售合同", entity_label="客户销售订单",
        category_label="销售与客户",
        parameter_fields=(("customer", ("CustomerShortName", "CustomerNo")),),
        required_parameters=("customer",), distinct_field="SalesOrderNo",
        display_fields=(("SalesOrderNo", "销售合同"), ("CustomerContractNo", "客户 PO"),
                        ("OrderDate", "订单日期"), ("DeliveryDate", "交期"),
                        ("TotalSalesAmount", "销售金额"), ("Currency", "币种"),
                        ("SalesOrderStatus", "状态")),
        status_field="SalesOrderStatus", status_mode="open", amount_field="TotalSalesAmount",
        currency_field="Currency",
    ),
    "sales_order_completion_summary": FixedSummarySpec(
        table="SalesOrders", module_name="销售合同", entity_label="销售订单状态",
        category_label="销售与客户",
        parameter_fields=(("customer", ("CustomerShortName", "CustomerNo")),),
        required_parameters=(), distinct_field="SalesOrderNo",
        display_fields=(("SalesOrderNo", "销售合同"), ("CustomerShortName", "客户"),
                        ("DeliveryDate", "交期"), ("SalesOrderStatus", "订单状态"),
                        ("ShipingState", "出运完成"), ("UnShippingQty", "未出数量")),
        status_field="SalesOrderStatus",
    ),
    "cancelled_sales_orders": FixedSummarySpec(
        table="SalesOrders", module_name="销售合同", entity_label="取消销售订单",
        category_label="销售与客户",
        parameter_fields=(("customer", ("CustomerShortName", "CustomerNo")),),
        required_parameters=(), distinct_field="SalesOrderNo",
        display_fields=(("SalesOrderNo", "销售合同"), ("CustomerContractNo", "客户 PO"),
                        ("CustomerShortName", "客户"), ("mtime", "更新时间"),
                        ("SalesOrderStatus", "状态"), ("Remark", "备注")),
        date_field="mtime", date_direction="past", default_days=30,
        status_field="SalesOrderStatus", status_mode="cancelled",
    ),
    "supplier_open_orders": FixedSummarySpec(
        table="PurchaseOrders", module_name="采购合同", entity_label="工厂未交采购订单",
        category_label="采购与工厂",
        parameter_fields=(("supplier", ("SupplierShortName", "SupplierNo")),),
        required_parameters=(), distinct_field="PurchaseOrderNo",
        display_fields=(("PurchaseOrderNo", "采购合同"), ("SupplierShortName", "工厂"),
                        ("SalesOrderNo", "销售合同"), ("ShippingDate", "采购交期"),
                        ("UnShippingQty", "未交数量"), ("PurchaseOrderStatus", "状态")),
        status_field="PurchaseOrderStatus", status_mode="open", positive_field="UnShippingQty",
    ),
    "purchase_plan_uncontracted": FixedSummarySpec(
        table="PurchasePlans", module_name="采购计划", entity_label="未生成采购合同的采购计划",
        category_label="采购与工厂",
        parameter_fields=(("customer", ("CustomerShortName", "CustomerNo")),),
        required_parameters=(), distinct_field="PurchasePlanNo",
        display_fields=(("PurchasePlanNo", "采购计划"), ("SalesOrderNo", "销售合同"),
                        ("CustomerContractNo", "客户 PO"), ("CustomerShortName", "客户"),
                        ("SupplierShortName", "工厂"), ("PurchShippingDate", "采购交期"),
                        ("PurchaseAmount", "采购金额"), ("PurchaseCurrency", "币种")),
        blank_field="PurchaseOrderNo", amount_field="PurchaseAmount",
        currency_field="PurchaseCurrency",
    ),
    "purchase_due_window": FixedSummarySpec(
        table="PurchaseOrders", module_name="采购合同", entity_label="采购交期订单",
        category_label="采购与工厂",
        parameter_fields=(("supplier", ("SupplierShortName", "SupplierNo")),),
        required_parameters=(), distinct_field="PurchaseOrderNo",
        display_fields=(("PurchaseOrderNo", "采购合同"), ("SupplierShortName", "工厂"),
                        ("ShippingDate", "采购交期"), ("UnShippingQty", "未交数量"),
                        ("TotalOrderAmount", "采购金额"), ("Currency", "币种"),
                        ("PurchaseOrderStatus", "状态")),
        date_field="ShippingDate", date_direction="future", default_days=30,
        status_field="PurchaseOrderStatus", status_mode="open", positive_field="UnShippingQty",
        amount_field="TotalOrderAmount", currency_field="Currency",
    ),
    "supplier_purchase_summary": FixedSummarySpec(
        table="PurchaseOrders", module_name="采购合同", entity_label="工厂采购订单",
        category_label="采购与工厂",
        parameter_fields=(("supplier", ("SupplierShortName", "SupplierNo")),),
        required_parameters=("supplier",), distinct_field="PurchaseOrderNo",
        display_fields=(("PurchaseOrderNo", "采购合同"), ("SalesOrderNo", "销售合同"),
                        ("OrderDate", "合同日期"), ("ShippingDate", "采购交期"),
                        ("TotalOrderAmount", "采购金额"), ("Currency", "币种"),
                        ("PurchaseOrderStatus", "状态")),
        status_field="PurchaseOrderStatus", status_mode="open", amount_field="TotalOrderAmount",
        currency_field="Currency",
    ),
    "purchase_order_updates": FixedSummarySpec(
        table="PurchaseOrders", module_name="采购合同", entity_label="更新采购订单",
        category_label="采购与工厂",
        parameter_fields=(("supplier", ("SupplierShortName", "SupplierNo")),),
        required_parameters=(), distinct_field="PurchaseOrderNo",
        display_fields=(("PurchaseOrderNo", "采购合同"), ("SupplierShortName", "工厂"),
                        ("SalesOrderNo", "销售合同"), ("mtime", "更新时间"),
                        ("ShippingDate", "采购交期"), ("PurchaseOrderStatus", "状态")),
        date_field="mtime", date_direction="past", default_days=7,
        status_field="PurchaseOrderStatus",
    ),
    "shipment_recent": FixedSummarySpec(
        table="Shipments", module_name="出运明细", entity_label="出运单记录",
        category_label="出运与仓库",
        parameter_fields=(("customer", ("CustomerShortName", "CustomerNo")),),
        required_parameters=(), distinct_field="InvoiceNO",
        display_fields=(("InvoiceNO", "发票号"), ("ShipmentNO", "出运单"),
                        ("CustomerShortName", "客户"), ("ShippingDate", "实际出运日"),
                        ("BLNO", "提单号"), ("TotalSalesAmount", "出运金额"),
                        ("Currency", "币种"), ("ShipmentStatus", "状态")),
        date_field="ShippingDate", date_direction="past", default_days=30,
        status_field="ShipmentStatus", status_mode="completed_shipment",
        amount_field="TotalSalesAmount", currency_field="Currency",
    ),
    "customer_shipment_summary": FixedSummarySpec(
        table="Shipments", module_name="出运明细", entity_label="客户出运单记录",
        category_label="出运与仓库",
        parameter_fields=(("customer", ("CustomerShortName", "CustomerNo")),),
        required_parameters=("customer",), distinct_field="InvoiceNO",
        display_fields=(("InvoiceNO", "发票号"), ("CustomerContractNo", "客户 PO"),
                        ("ShippingDate", "实际出运日"), ("BLNO", "提单号"),
                        ("TotalSalesAmount", "出运金额"), ("Currency", "币种"),
                        ("ShipmentStatus", "状态")),
        status_field="ShipmentStatus", status_mode="completed_shipment",
        amount_field="TotalSalesAmount", currency_field="Currency",
    ),
    "shipping_plan_window": FixedSummarySpec(
        table="ShipingPlans", module_name="出运计划", entity_label="计划出运单",
        category_label="出运与仓库",
        parameter_fields=(("customer", ("CustomerShortName", "CustomerNo")),),
        required_parameters=(), distinct_field="InvoiceNO",
        display_fields=(("InvoiceNO", "计划发票号"), ("ReferenceOrderNo", "参考单号"),
                        ("CustomerShortName", "客户"), ("ShippingDate", "计划出运日"),
                        ("DestinationPort", "目的港"), ("TotalSalesAmount", "计划金额"),
                        ("Currency", "币种")),
        date_field="ShippingDate", date_direction="future", default_days=30,
        amount_field="TotalSalesAmount", currency_field="Currency",
    ),
    "warehouse_inbound_recent": FixedSummarySpec(
        table="GodownEntry", module_name="产品入库", entity_label="产品入库单",
        category_label="出运与仓库", parameter_fields=(), required_parameters=(),
        distinct_field="GodownEntryNo",
        display_fields=(("GodownEntryNo", "入库单"), ("GodownEntryDate", "入库日期"),
                        ("PurchaseOrderNo", "采购合同"), ("SupplierShortName", "工厂"),
                        ("Warehouse", "仓库"), ("TotalQty", "入库数量"),
                        ("Unit", "单位")),
        date_field="GodownEntryDate", date_direction="past", default_days=30,
    ),
    "warehouse_outbound_recent": FixedSummarySpec(
        table="DeliveryOrder", module_name="产品出库", entity_label="产品出库单",
        category_label="出运与仓库", parameter_fields=(), required_parameters=(),
        distinct_field="DeliveryOrderNo",
        display_fields=(("DeliveryOrderNo", "出库单"), ("DeliveryDate", "出库日期"),
                        ("InvoiceNO", "发票号"), ("SalesOrderNo", "销售合同"),
                        ("CustomerShortName", "客户"), ("Warehouse", "仓库"),
                        ("OutedQTY", "出库数量"), ("Unit", "单位")),
        date_field="DeliveryDate", date_direction="past", default_days=30,
    ),
    "customer_income_summary": FixedSummarySpec(
        table="Incomes", module_name="客户收汇", entity_label="客户收汇记录",
        category_label="财务与结算",
        parameter_fields=(("customer", ("CustomerShortName", "CustomerNo")),),
        required_parameters=("customer",), distinct_field="ID",
        display_fields=(("ID", "收汇单号"), ("CustomerShortName", "客户"),
                        ("Date", "收汇日期"), ("InvoiceNO", "发票号"),
                        ("NetAmountExpected", "净收汇金额"), ("Currency", "币种"),
                        ("RemainAmount", "剩余金额"), ("SettlementBank", "结算银行")),
        amount_field="NetAmountExpected", currency_field="Currency", count_unit="笔",
    ),
    "supplier_payment_summary": FixedSummarySpec(
        table="Payments", module_name="工厂付款", entity_label="工厂付款记录",
        category_label="财务与结算",
        parameter_fields=(("supplier", ("SupplierCorpName", "SupplierNo")),),
        required_parameters=("supplier",), distinct_field="ID",
        display_fields=(("ID", "付款单号"), ("SupplierCorpName", "工厂"),
                        ("Date", "付款日期"), ("InvoiceNO", "发票号"),
                        ("Amount", "付款金额"), ("Currency", "币种"),
                        ("UsedAmount", "已使用金额"), ("UnUsedAmount", "未使用金额")),
        amount_field="Amount", currency_field="Currency", count_unit="笔",
    ),
}


FIXED_SUMMARY_SPECS["shipment_document_recent"] = FIXED_SUMMARY_SPECS["shipment_recent"]
FIXED_SUMMARY_SPECS["customer_shipment_document_summary"] = FIXED_SUMMARY_SPECS["customer_shipment_summary"]


class CatalogReader(Protocol):
    def catalog(self) -> tuple[ActiveModule, ...]: ...

    def iter_active_rows(
        self,
        *,
        table_name: str,
        module_name: str,
        fetch_size: int = 1000,
    ) -> Iterable[dict[str, object]]: ...

    def read_active_detail_payload(
        self,
        module: ActiveModule,
        rid: str,
    ) -> dict[str, object] | None: ...


def _clean_text(value: object) -> str:
    return str(value or "").strip()


def _validated_question(value: object) -> str:
    question = _clean_text(value)
    if not question:
        raise ChangxiangAIQueryError("请先输入要查询的问题。", code="question_required")
    if len(question) > MAX_QUESTION_LENGTH or any(ord(char) < 32 for char in question):
        raise ChangxiangAIQueryError(
            f"问题不能超过 {MAX_QUESTION_LENGTH} 个字符，且不能包含控制字符。",
            code="question_invalid",
        )
    return question


def _validated_text(value: object, *, label: str, required: bool = False) -> str:
    text = _clean_text(value)
    if required and not text:
        raise ChangxiangAIQueryError(f"这个问题缺少{label}。", code="query_parameter_required")
    if len(text) > MAX_FILTER_LENGTH or any(ord(char) < 32 for char in text):
        raise ChangxiangAIQueryError(f"{label}格式不合法。", code="query_parameter_invalid")
    return text


def _validated_keycode(value: object) -> str:
    keycode = _validated_text(value, label="keycode", required=True)
    if len(keycode) > MAX_KEYCODE_LENGTH:
        raise ChangxiangAIQueryError("keycode 格式不合法。", code="query_parameter_invalid")
    return keycode


def _validated_search_groups(value: object) -> tuple[tuple[str, ...], ...]:
    if value in (None, (), []):
        return ()
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)):
        raise ChangxiangAIQueryError(
            "DeepSeek 返回的产品检索条件类型与安全契约不一致，本次未读取业务数据。",
            code="ai_contract_mismatch",
        )
    if not 1 <= len(value) <= MAX_SEARCH_GROUPS:
        raise ChangxiangAIQueryError(
            "DeepSeek 返回的产品检索条件范围无法验证，本次未读取业务数据。",
            code="ai_contract_mismatch",
        )
    groups: list[tuple[str, ...]] = []
    for raw_group in value:
        if (
            not isinstance(raw_group, (list, tuple))
            or isinstance(raw_group, (str, bytes))
            or not 1 <= len(raw_group) <= MAX_SEARCH_TERMS_PER_GROUP
        ):
            raise ChangxiangAIQueryError(
                "DeepSeek 返回的产品同义词组无法验证，本次未读取业务数据。",
                code="ai_contract_mismatch",
            )
        terms: list[str] = []
        seen: set[str] = set()
        for raw_term in raw_group:
            if not isinstance(raw_term, str):
                raise ChangxiangAIQueryError(
                    "DeepSeek 返回的产品关键词类型与安全契约不一致，本次未读取业务数据。",
                    code="ai_contract_mismatch",
                )
            term = raw_term.strip()
            if (
                not term
                or len(term) > MAX_SEARCH_TERM_LENGTH
                or any(ord(character) < 32 for character in term)
            ):
                raise ChangxiangAIQueryError(
                    "DeepSeek 返回的产品关键词格式无法验证，本次未读取业务数据。",
                    code="ai_contract_mismatch",
                )
            folded = term.casefold()
            if folded not in seen:
                terms.append(term)
                seen.add(folded)
        groups.append(tuple(terms))
    return tuple(groups)


def _explicit_customer_po_intent(question: str) -> QueryIntent | None:
    """Recognize an explicit customer PO without sending business identifiers out."""

    if _SUPPLIER_PURCHASE_PATTERN.search(question):
        return None
    for pattern in (
        _CUSTOMER_PO_BEFORE_LABEL_PATTERN,
        _CUSTOMER_PO_AFTER_LABEL_PATTERN,
    ):
        match = pattern.search(question)
        if match is None:
            continue
        order_no = _validated_text(
            match.group("order"),
            label="客户 PO/客户合同号",
            required=True,
        )
        return QueryIntent("customer_po_contents", order_no=order_no)
    return None


def _explicit_customer_recent_orders_intent(question: str) -> QueryIntent | None:
    """Recognize a customer-scoped open-order question before AI routing.

    Phrases such as “最近 Sainsbury 出的订单是什么” describe the customer
    order scope, not a product category.  This narrow shape is deliberately
    deterministic so a Flash misclassification cannot make a valid customer
    query fail before the read-only database calculation begins.
    """

    match = _CUSTOMER_RECENT_ORDERS_PATTERN.fullmatch(_clean_text(question))
    if match is None:
        return None
    customer = _validated_text(
        match.group("customer"),
        label="客户",
        required=True,
    )
    return QueryIntent("customer_open_orders", customer=customer)


def _explicit_customer_open_order_products_intent(
    question: str,
) -> QueryIntent | None:
    """Recognize a follow-up asking for products in a customer's open orders."""

    match = _CUSTOMER_OPEN_ORDER_PRODUCTS_PATTERN.fullmatch(_clean_text(question))
    if match is None:
        return None
    customer = _validated_text(
        match.group("customer"),
        label="客户",
        required=True,
    )
    return QueryIntent("customer_open_order_products", customer=customer)


def _response_text(response: object) -> str:
    choices = getattr(response, "choices", None)
    if choices is None and isinstance(response, Mapping):
        choices = response.get("choices")
    if not choices:
        return ""
    first = choices[0]
    message = getattr(first, "message", None)
    if message is None and isinstance(first, Mapping):
        message = first.get("message")
    if message is None:
        return ""
    content = getattr(message, "content", None)
    if content is None and isinstance(message, Mapping):
        content = message.get("content")
    return content.strip() if isinstance(content, str) else ""


def _stream_response_text(response: object, *, started_at: float, max_seconds: float = 60.0) -> tuple[str, int]:
    """Read only normally completed model output, closing at its terminal frame."""

    def field(value: object, name: str) -> object:
        return value.get(name) if isinstance(value, Mapping) else getattr(value, name, None)

    def require_stop(reason: object) -> None:
        if reason != "stop":
            raise ChangxiangAIQueryError(
                "模型回复未正常完成，本次内容不作为有效查询或回答；请稍后重试。",
                code="ai_request_failed",
            )

    choices = field(response, "choices")
    if choices and field(choices[0], "message") is not None:
        try:
            require_stop(field(choices[0], "finish_reason"))
            if time.monotonic() - started_at > max_seconds:
                raise ChangxiangAIQueryError("模型响应耗时较长，请稍后重试。", code="query_timeout")
            immediate = _response_text(response)
            if len(immediate) > 100_000:
                raise ChangxiangAIQueryError("模型响应过长，请缩小问题范围。", code="ai_invalid_json")
            return immediate, max(0, int((time.monotonic() - started_at) * 1_000))
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
    try:
        iterator = iter(response)
    except TypeError:
        require_stop(None)
    fragments: list[str] = []
    first_token_ms = 0
    content_length = 0
    completed = False
    try:
        for chunk in iterator:
            if time.monotonic() - started_at > max_seconds:
                raise ChangxiangAIQueryError("模型响应耗时较长，请稍后重试。", code="query_timeout")
            choices = field(chunk, "choices")
            if not choices:
                continue
            first = choices[0]
            content = field(field(first, "delta"), "content")
            if isinstance(content, str) and content:
                content_length += len(content)
                if content_length > 100_000:
                    raise ChangxiangAIQueryError("模型响应过长，请缩小问题范围。", code="ai_invalid_json")
                if not first_token_ms:
                    first_token_ms = max(1, int((time.monotonic() - started_at) * 1_000))
                fragments.append(content)
            reason = field(first, "finish_reason")
            if reason is not None:
                require_stop(reason)
                completed = True
                break
        if not completed:
            require_stop(None)
    except ChangxiangAIQueryError:
        raise
    except Exception as exc:
        raise ChangxiangAIQueryError(
            "模型回复连接中断，本次内容不作为有效查询或回答；请稍后重试。",
            code="ai_request_failed",
        ) from exc
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try: close()
            except Exception: pass
    return "".join(fragments).strip(), first_token_ms


class DeepSeekIntentParser:
    """Parse one natural-language question into an exact local query intent."""

    LEGACY_CONTRACT_KEYS = {
        "intent",
        "keycode",
        "order_no",
        "customer",
        "supplier",
        "days",
        "include_today",
    }
    CONTRACT_KEYS = LEGACY_CONTRACT_KEYS | {
        "search_groups",
        "lookback_days",
        "lookahead_days",
    }
    SYSTEM_PROMPT = """你是畅想外贸数据只读查询的意图解析器。你不能回答业务问题，也不能生成 SQL。
只输出一个 JSON 对象，且必须恰好包含以下十个字段：
{"intent":"shipment_document_history|shipment_document_schedule|sales_next_delivery|sales_delivery_window|sales_order_status|customer_po_contents|customer_open_orders|customer_open_order_products|purchase_order_status|purchase_due|purchase_overdue|stock_lookup|product_activity|purchase_plan_status|shipment_status|customer_profile|supplier_profile|item_profile|quotation_status|inspection_report_status|sales_order_updates|sales_order_creations|sales_order_amount_window|customer_sales_summary|sales_order_completion_summary|cancelled_sales_orders|supplier_open_orders|purchase_plan_uncontracted|purchase_due_window|supplier_purchase_summary|purchase_order_updates|shipment_document_recent|customer_shipment_document_summary|shipping_plan_window|warehouse_inbound_recent|warehouse_outbound_recent|customer_income_summary|supplier_payment_summary|billing_notice_status|settlement_document_status|export_rebate_status|order_profit_summary|complaint_status|send_sample_status|receive_sample_status|general_database_agent|unsupported","keycode":"","order_no":"","customer":"","supplier":"","days":0,"include_today":true,"search_groups":[],"lookback_days":0,"lookahead_days":0}
规则：
1. 默认出货/发货/走货次数与数量返回 general_database_agent，调用采购计划完整报表。明确要求出运单记录且提供产品完整编号或已确认的双编号标识时可用 shipment_document_history。
2. 明确问未来 N 天有哪些待出运单：shipment_document_schedule，提取可选 customer，days 默认 30；默认出货安排返回 general_database_agent。
3. 明确问销售合同的下一个交期：sales_next_delivery，提取可选 customer；默认最近交期返回 general_database_agent。
4. 明确问未来 N 天销售合同交期：sales_delivery_window，提取可选 customer，days 默认 7；默认交货问题返回 general_database_agent。
5. 某销售合同/销售订单状态或明细：sales_order_status，order_no 为完整单号。
6. 客户 PO、purchase order、客户合同号里面要出哪些货、有多少产品、货值合计多少，或查询对应采购计划货品：customer_po_contents，order_no 为完整客户 PO/客户合同号。客户 PO 不是供应商采购合同。
7. 某客户还有多少未完成销售订单：customer_open_orders，提取 customer。
8. 某客户未完成/待出销售订单中有哪些产品、货品或 Keycode：customer_open_order_products，提取 customer。
9. 某供应商采购合同/采购订单状态或明细：purchase_order_status，order_no 为完整单号。
10. 下一个/最近采购交期：purchase_due，提取可选 supplier。
11. 已逾期采购合同/供应商交货逾期：purchase_overdue，提取可选 supplier。
12. 某 keycode/ItemNo 当前库存：stock_lookup，提取 keycode。
13. 询问某类产品最近/目前/未来有哪些在出、待交或未出销售订单，例如“最近在出的不锈钢饭盒有哪些”：product_activity。customer 可选；search_groups 是产品名称、材质或规格的逻辑与条件，每个内层数组是同义词逻辑或。例如“不锈钢饭盒”必须返回 [["不锈钢","stainless steel","stainless"],["饭盒","餐盒","便当盒","lunch box","lunchbox","bento"]]。不要使用含义过宽的两字母英文缩写。最近或未写时间时 lookback_days=30、lookahead_days=60；未来 N 天时为 0 和 N；过去 N 天仍未出时为 N 和 0。
14. 某采购计划号的状态、客户PO、销售合同、工厂、采购交期或更新时间：purchase_plan_status，order_no 为完整采购计划号。
15. 某出运单号、发票号的出运状态、客户、出运日期或金额：shipment_status，order_no 为完整出运单号或发票号。
16. 查询某客户编号、简称或名称的客户资料：customer_profile，customer 为客户编号或名称。
17. 查询某工厂/供应商编号、简称或名称的资料：supplier_profile，supplier 为工厂编号或名称。
18. 查询某 Keycode、货号、条码或中英文产品名的产品资料：item_profile，keycode 放完整编号或产品名称。
19. 某客户报价单号的报价状态或基本信息：quotation_status，order_no 为完整报价单号。
20. 某采购合同号、销售合同号或客户PO对应的验货报告结果：inspection_report_status，order_no 放完整关联单号。验货报告主表没有独立报告号，不得虚构报告号字段。
21. 最近N天更新/修改了多少销售订单：sales_order_updates；customer 可选，days 默认7。
22. 最近N天新增/创建了多少销售订单：sales_order_creations；customer 可选，days 默认7。
23. 最近N天按订单日期的销售订单数和销售额：sales_order_amount_window；customer 可选，days 默认30。
24. 某客户历史销售订单数、金额和状态汇总：customer_sales_summary；customer 必填。
25. 全部或某客户销售订单完成/状态分布：sales_order_completion_summary；customer 可选。
26. 最近N天取消或作废了哪些销售订单：cancelled_sales_orders；customer 可选，days 默认30。
27. 全部或某工厂还有哪些未交采购订单：supplier_open_orders；supplier 可选。
28. 哪些采购计划还没有生成采购合同：purchase_plan_uncontracted；customer 可选。
29. 未来N天有哪些采购合同要交货：purchase_due_window；supplier 可选，days 默认30。
30. 某工厂历史采购订单数、金额和状态汇总：supplier_purchase_summary；supplier 必填。
31. 最近N天更新/修改了多少采购订单：purchase_order_updates；supplier 可选，days 默认7。
32. 明确问最近N天的出运单记录：shipment_document_recent；customer 可选，days 默认30，不代表公司实际出货事实。
33. 明确问某客户出运单记录的数量、金额和状态：customer_shipment_document_summary；customer 必填，不代表默认出货次数。
34. 未来N天出运计划表中有哪些计划出运单：shipping_plan_window；customer 可选，days 默认30。
35. 最近N天有哪些产品入库单：warehouse_inbound_recent；days 默认30。
36. 最近N天有哪些产品出库单：warehouse_outbound_recent；days 默认30。
37. 某客户历史收汇/回款笔数和金额：customer_income_summary；customer 必填。
38. 某工厂历史付款笔数和金额：supplier_payment_summary；supplier 必填。
39. 某开票编号、发票号或采购合同的开票通知：billing_notice_status；order_no 放完整关联单号。
40. 某发票号、销售合同或客户PO的结汇单据：settlement_document_status；order_no 放完整关联单号。
41. 某退税编号或发票号的出口退税状态：export_rebate_status；order_no 放完整关联单号。
42. 某核算单号、销售合同或客户PO的利润核算：order_profit_summary；order_no 放完整关联单号。
43. 某客诉编号、销售合同、采购合同或发票号的客诉处理：complaint_status；order_no 放完整关联单号。
44. 某寄样运单号的寄样状态：send_sample_status；order_no 放完整运单号。
45. 某收样运单号的收样状态：receive_sample_status；order_no 放完整运单号。
默认出货、销量、销售额、产值、交期与按客户PO去重次数返回 general_database_agent，使用公司采购计划完整报表；不能因为用户说“实际”就改查出运单。
46. 只要问题仍然可以从畅想独立镜像回答、但不属于上述45类固定口径，就返回 general_database_agent，例如按创建/修改日期统计订单（含8.15这类指定日期）、排名、趋势、跨模块比较、风险归因、报关、商检或任意字段组合分析。此时所有实体参数必须为空或 0，由后续通用语义规划器重新提取。
47. 用户可能使用错别字、简称、中文产品名、外贸口语、省略主语或不完整句子，例如“哪款卖得最好”“走了几票”“这批还差多少”“业务员业绩排行”“工厂还有多少没交”。只要仍能定位到畅想镜像业务，就优先选择固定意图或 general_database_agent，不要因为说法不标准而返回 unsupported。
48. 明确销售订单的“在出/待出/没出完”可以读取该订单的剩余字段；默认“已经出/出了几票/走货/业绩/营业额/成交额”使用采购计划完整报表。固定意图不能准确表达时交给 general_database_agent 重新规划。
49. 只有问题明确要求写入/修改Q8、访问镜像之外的数据，或与畅想业务数据无关时才返回 unsupported。未使用的字符串必须为空，未使用的 days、lookback_days、lookahead_days 必须为 0，未使用的 search_groups 必须为空数组。
50. include_today 只表达日期范围是否包含今天，默认 true。不得增加字段、解释、Markdown 或 SQL。
单证与明确销售合同日期额外允许 shipment_document_history、shipment_document_schedule、shipment_document_recent、customer_shipment_document_summary、sales_next_delivery、sales_delivery_window 意图，实体字段结构不变。""" + PURCHASE_PLAN_POLICY_PROMPT

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        repair_instruction: str = "",
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.api_key = _clean_text(api_key)
        self.base_url = _clean_text(base_url)
        self.model = _clean_text(model)
        self.repair_instruction = _clean_text(repair_instruction)[:300]
        self.client_factory = client_factory
        self.last_first_token_ms = 0
        self.last_total_duration_ms = 0

    def parse(self, question: object) -> QueryIntent:
        normalized_question = _validated_question(question)
        # Complete reports use the owner-confirmed purchase-plan definition.
        if requires_purchase_plan_report(normalized_question):
            return QueryIntent("general_database_agent")
        explicit_customer_products = _explicit_customer_open_order_products_intent(
            normalized_question
        )
        if explicit_customer_products is not None:
            return explicit_customer_products
        explicit_customer_orders = _explicit_customer_recent_orders_intent(
            normalized_question
        )
        if explicit_customer_orders is not None:
            return explicit_customer_orders
        if not self.api_key or not self.model:
            raise ChangxiangAIQueryError(
                "DeepSeek 尚未配置完成，暂时不能理解自然语言问题。",
                code="ai_not_ready",
            )
        try:
            if self.client_factory is None:
                from openai import OpenAI

                factory: Callable[..., Any] = OpenAI
            else:
                factory = self.client_factory
            client = factory(api_key=self.api_key, base_url=self.base_url or None, max_retries=0)
        except Exception as exc:
            raise ChangxiangAIQueryError(
                "DeepSeek 暂时无法解析这个问题，请稍后重试。",
                code="ai_request_failed",
            ) from exc

        module_hints = resolve_module_hints(normalized_question)
        semantic_prompt = json.dumps(
            [
                {
                    "table": item.table,
                    "module": item.module,
                    "matched_terms": list(item.matched_terms),
                }
                for item in module_hints
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        user_prompt = (
            normalized_question
            + "\n服务器本地业务词汇候选："
            + semantic_prompt
            + "。候选只辅助理解；最终仍须严格返回十字段意图契约。"
        )
        if self.repair_instruction:
            user_prompt = (
                user_prompt
                + "\n服务器上一次已拒绝不符合只读意图契约的输出。"
                + "请只按系统要求的十个字段重新解析；未使用参数必须为空值。"
                + "校验反馈："
                + self.repair_instruction
            )

        raw = ""
        parse_started = time.monotonic()
        for attempt in range(MAX_AI_PARSE_ATTEMPTS):
            try:
                call_started = time.monotonic()
                response = client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": self.SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0,
                    max_tokens=800,
                    response_format={"type": "json_object"},
                    stream=True,
                    extra_body={"thinking": {"type": "disabled"}},
                    timeout=30.0,
                )
            except Exception as exc:
                raise ChangxiangAIQueryError(
                    "DeepSeek 暂时无法解析这个问题，请稍后重试。",
                    code="ai_request_failed",
                ) from exc
            raw, first_token_ms = _stream_response_text(
                response, started_at=call_started
            )
            if first_token_ms and not self.last_first_token_ms:
                self.last_first_token_ms = first_token_ms
            if raw:
                break
            if attempt + 1 == MAX_AI_PARSE_ATTEMPTS:
                break
        if not raw:
            self.last_total_duration_ms = int(
                (time.monotonic() - parse_started) * 1_000
            )
            raise ChangxiangAIQueryError(
                "DeepSeek 没有返回可验证的查询意图，本次未读取业务数据。",
                code="ai_empty_response",
            )
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ChangxiangAIQueryError(
                "DeepSeek 返回的查询意图不是有效 JSON，本次未读取业务数据。",
                code="ai_invalid_json",
            ) from exc
        payload_keys = frozenset(payload) if isinstance(payload, dict) else frozenset()
        if not isinstance(payload, dict) or payload_keys not in {
            frozenset(self.LEGACY_CONTRACT_KEYS),
            frozenset(self.CONTRACT_KEYS),
        }:
            raise ChangxiangAIQueryError(
                "DeepSeek 返回的查询字段与安全契约不一致，本次未读取业务数据。",
                code="ai_contract_mismatch",
            )

        string_fields = ("intent", "keycode", "order_no", "customer", "supplier")
        if any(not isinstance(payload.get(field), str) for field in string_fields):
            raise ChangxiangAIQueryError(
                "DeepSeek 返回的查询字段类型与安全契约不一致，本次未读取业务数据。",
                code="ai_contract_mismatch",
            )
        days = payload.get("days")
        include_today = payload.get("include_today")
        if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= MAX_QUERY_DAYS:
            raise ChangxiangAIQueryError(
                "DeepSeek 返回的日期范围无法验证，本次未读取业务数据。",
                code="ai_contract_mismatch",
            )
        if not isinstance(include_today, bool):
            raise ChangxiangAIQueryError(
                "DeepSeek 返回的交期范围无法验证，本次未读取业务数据。",
                code="ai_contract_mismatch",
            )
        search_groups = _validated_search_groups(payload.get("search_groups", []))
        lookback_days = payload.get("lookback_days", 0)
        lookahead_days = payload.get("lookahead_days", 0)
        for value in (lookback_days, lookahead_days):
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not 0 <= value <= MAX_QUERY_DAYS
            ):
                raise ChangxiangAIQueryError(
                    "DeepSeek 返回的产品交期范围无法验证，本次未读取业务数据。",
                    code="ai_contract_mismatch",
                )

        intent = _clean_text(payload["intent"])
        keycode = _clean_text(payload["keycode"])
        order_no = _clean_text(payload["order_no"])
        customer = _clean_text(payload["customer"])
        supplier = _clean_text(payload["supplier"])
        if intent == "general_database_agent":
            if (
                keycode
                or order_no
                or customer
                or supplier
                or days
                or search_groups
                or lookback_days
                or lookahead_days
            ):
                raise ChangxiangAIQueryError(
                    "DeepSeek 返回了相互冲突的通用查询参数，本次未读取业务数据。",
                    code="ai_contract_mismatch",
                )
            self.last_total_duration_ms = int(
                (time.monotonic() - parse_started) * 1_000
            )
            return QueryIntent("general_database_agent")
        if intent == "unsupported":
            if (
                keycode
                or order_no
                or customer
                or supplier
                or days
                or search_groups
                or lookback_days
                or lookahead_days
            ):
                raise ChangxiangAIQueryError(
                    "DeepSeek 返回了相互冲突的查询意图，本次未读取业务数据。",
                    code="ai_contract_mismatch",
                )
            self.last_total_duration_ms = int(
                (time.monotonic() - parse_started) * 1_000
            )
            raise ChangxiangAIQueryError(
                "当前问答只读取畅想独立镜像；不能连接或修改Q8，也不能查询镜像之外的数据。",
                code="unsupported_intent",
            )
        if intent not in SUPPORTED_INTENTS:
            raise ChangxiangAIQueryError(
                "DeepSeek 返回了未开放的查询类型，本次未读取业务数据。",
                code="unsupported_intent",
            )
        if intent in {"shipment_document_history", "shipment_document_schedule", "shipment_document_recent", "customer_shipment_document_summary", "shipment_status"} and not is_explicit_document_query(normalized_question):
            raise ChangxiangAIQueryError("问题没有明确请求出运单或单证，不能使用单证意图替代默认出货统计。", code="ai_contract_mismatch")

        allowed_parameters_by_intent = {
            "shipment_history": {"keycode"},
            "shipment_document_history": {"keycode"},
            "shipment_schedule": {"customer", "days"},
            "shipment_document_schedule": {"customer", "days"},
            "next_delivery": {"customer"},
            "sales_next_delivery": {"customer"},
            "delivery_window": {"customer", "days"},
            "sales_delivery_window": {"customer", "days"},
            "sales_order_status": {"order_no"},
            "customer_po_contents": {"order_no"},
            "customer_open_orders": {"customer"},
            "customer_open_order_products": {"customer"},
            "purchase_order_status": {"order_no"},
            "purchase_due": {"supplier"},
            "purchase_overdue": {"supplier"},
            "stock_lookup": {"keycode"},
            "product_activity": {
                "customer",
                "search_groups",
                "lookback_days",
                "lookahead_days",
            },
            "purchase_plan_status": {"order_no"},
            "shipment_status": {"order_no"},
            "customer_profile": {"customer"},
            "supplier_profile": {"supplier"},
            "item_profile": {"keycode"},
            "quotation_status": {"order_no"},
            "inspection_report_status": {"order_no"},
            "billing_notice_status": {"order_no"},
            "settlement_document_status": {"order_no"},
            "export_rebate_status": {"order_no"},
            "order_profit_summary": {"order_no"},
            "complaint_status": {"order_no"},
            "send_sample_status": {"order_no"},
            "receive_sample_status": {"order_no"},
        }
        if intent in FIXED_SUMMARY_SPECS:
            summary_spec = FIXED_SUMMARY_SPECS[intent]
            allowed_parameters = {
                parameter_name
                for parameter_name, _fields in summary_spec.parameter_fields
            }
            if summary_spec.date_field:
                allowed_parameters.add("days")
        else:
            allowed_parameters = allowed_parameters_by_intent[intent]
        supplied = {
            name
            for name, value in {
                "keycode": keycode,
                "order_no": order_no,
                "customer": customer,
                "supplier": supplier,
                "days": days,
                "search_groups": search_groups,
                "lookback_days": lookback_days,
                "lookahead_days": lookahead_days,
            }.items()
            if value
        }
        if not supplied <= allowed_parameters:
            raise ChangxiangAIQueryError(
                "DeepSeek 返回了相互冲突的查询参数，本次未读取业务数据。",
                code="ai_contract_mismatch",
            )

        if intent in {"shipment_history", "shipment_document_history", "stock_lookup", "item_profile"}:
            keycode = _validated_keycode(keycode)
        else:
            keycode = ""
        if intent in {
            "sales_order_status",
            "customer_po_contents",
            "purchase_order_status",
            "purchase_plan_status",
            "shipment_status",
            "quotation_status",
            "inspection_report_status",
            "billing_notice_status",
            "settlement_document_status",
            "export_rebate_status",
            "order_profit_summary",
            "complaint_status",
            "send_sample_status",
            "receive_sample_status",
        }:
            order_no = _validated_text(order_no, label="订单号", required=True)
        else:
            order_no = ""
        if intent in {
            "customer_open_orders",
            "customer_open_order_products",
            "customer_profile",
            "customer_sales_summary",
            "customer_shipment_summary",
            "customer_shipment_document_summary",
            "customer_income_summary",
        }:
            customer = _validated_text(customer, label="客户", required=True)
        else:
            customer = _validated_text(customer, label="客户")
        supplier = _validated_text(
            supplier,
            label="供应商",
            required=intent in {
                "supplier_profile",
                "supplier_purchase_summary",
                "supplier_payment_summary",
            },
        )
        if intent == "product_activity":
            if not search_groups:
                raise ChangxiangAIQueryError(
                    "DeepSeek 没有给出可验证的产品检索条件，本次未读取业务数据。",
                    code="ai_contract_mismatch",
                )
            if not lookback_days and not lookahead_days:
                lookback_days, lookahead_days = 30, 60
        else:
            search_groups = ()
            lookback_days = 0
            lookahead_days = 0
        if intent in {"shipment_schedule", "shipment_document_schedule"} and not days:
            days = 30
        elif intent in {"delivery_window", "sales_delivery_window"} and not days:
            days = 7
        elif intent in FIXED_SUMMARY_SPECS and FIXED_SUMMARY_SPECS[intent].date_field:
            days = days or FIXED_SUMMARY_SPECS[intent].default_days
        elif intent not in {"shipment_schedule", "shipment_document_schedule", "delivery_window", "sales_delivery_window"}:
            days = 0
        self.last_total_duration_ms = int(
            (time.monotonic() - parse_started) * 1_000
        )
        return QueryIntent(
            intent=intent,
            keycode=keycode,
            include_today=include_today,
            order_no=order_no,
            customer=customer,
            supplier=supplier,
            days=days,
            search_groups=search_groups,
            lookback_days=lookback_days,
            lookahead_days=lookahead_days,
        )


def _decimal(value: object, *, field_name: str) -> Decimal:
    if value is None or value == "" or isinstance(value, bool):
        raise ChangxiangAIQueryError(
            f"镜像中的 {field_name} 缺失，无法给出可靠统计。",
            code="source_incomplete",
        )
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ChangxiangAIQueryError(
            f"镜像中的 {field_name} 不是有效数字，无法给出可靠统计。",
            code="source_invalid",
        ) from exc
    if not number.is_finite():
        raise ChangxiangAIQueryError(
            f"镜像中的 {field_name} 不是有限数字，无法给出可靠统计。",
            code="source_invalid",
        )
    return number


def _format_decimal(value: Decimal) -> str:
    normalized = value.normalize()
    if normalized == normalized.to_integral():
        return str(normalized.quantize(Decimal("1")))
    return format(normalized, "f")


def _format_quantities(values: Mapping[str, Decimal]) -> str:
    if not values:
        return "0"
    return "；".join(
        f"{_format_decimal(values[unit])} {unit}" for unit in sorted(values)
    )


def _format_currency_totals(values: Mapping[str, Decimal]) -> str:
    if not values:
        return "暂无法可靠计算"
    return "；".join(
        f"{currency} {_format_decimal(values[currency])}"
        for currency in sorted(values)
    )


def _unit(row: Mapping[str, object]) -> str:
    return _clean_text(row.get("Unit") or row.get("ShippingUnit")).upper() or "未标单位"


def _rid(row: Mapping[str, object]) -> str:
    return _clean_text(row.get("rid") or row.get("RecordID") or row.get("RID"))


def _truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    return _clean_text(value).lower() in {"1", "true", "yes", "y", "是"}


def _business_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _clean_text(value)
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _cutoff_label(timestamp: float) -> str:
    return publication_label(timestamp)


def _matches(value: object, needle: str) -> bool:
    return not needle or needle.casefold() in _clean_text(value).casefold()


def _identifier_key(value: object) -> str:
    """Normalize a business identifier without allowing substring matches."""

    return "".join(
        character.casefold()
        for character in _clean_text(value)
        if character.isalnum()
    )


def _customer_contract_tokens(value: object) -> tuple[str, ...]:
    tokens: list[str] = []
    for raw_token in re.split(r"[;；,，\r\n]+", _clean_text(value)):
        token = raw_token.strip()
        if token and token not in tokens:
            tokens.append(token)
    return tuple(tokens)


def _one_edit_apart(left: str, right: str) -> bool:
    """Return whether two normalized identifiers differ by exactly one edit."""

    if not left or not right or left == right or abs(len(left) - len(right)) > 1:
        return False
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right)) == 1
    shorter, longer = (left, right) if len(left) < len(right) else (right, left)
    short_index = long_index = differences = 0
    while short_index < len(shorter) and long_index < len(longer):
        if shorter[short_index] == longer[long_index]:
            short_index += 1
            long_index += 1
            continue
        differences += 1
        if differences > 1:
            return False
        long_index += 1
    return True


def _party_matches(row: Mapping[str, object], needle: str, fields: Sequence[str]) -> bool:
    return not needle or any(_matches(row.get(field), needle) for field in fields)


PRODUCT_SEARCH_FIELDS = (
    "ItemNo",
    "CHNItemName",
    "ENGItemName",
    "CHNSpecification",
    "ENGSpecification",
    "CHNMemo",
    "ENGMemo",
    "UserDefaultField1",
    "UserDefaultField2",
    "UserDefaultField3",
    "UserDefaultField4",
    "UserDefaultField5",
    "UserDefaultField6",
    "UserDefaultField7",
)


def _product_matches(
    row: Mapping[str, object],
    search_groups: Sequence[Sequence[str]],
) -> bool:
    haystack = "\n".join(_clean_text(row.get(field)) for field in PRODUCT_SEARCH_FIELDS).casefold()
    return all(
        any(
            matches_keycode(row, term)
            if re.fullmatch(r"(?:\d{5,}|[a-zA-Z]{1,4}[-_.]\d[\w.-]*)", term)
            else term.casefold() in haystack
            for term in group
        )
        for group in search_groups
    )


def _search_groups_label(search_groups: Sequence[Sequence[str]]) -> str:
    return " 且 ".join("/".join(group) for group in search_groups)


def _active_header(row: Mapping[str, object], status_field: str) -> bool:
    return (
        _clean_text(row.get(status_field)) not in CANCELLED_STATUSES
        and not _truthy(row.get("archived"))
    )


def _date_window(as_of: date, *, days: int, include_today: bool) -> tuple[date, date]:
    safe_days = days or 1
    start = as_of if include_today else as_of + timedelta(days=1)
    return start, start + timedelta(days=safe_days - 1)


def _detail_rows(
    reader: CatalogReader,
    module: ActiveModule,
    rid: str,
    child_table: str,
) -> list[dict[str, object]]:
    if not rid:
        raise ChangxiangAIQueryError(
            "镜像主记录缺少 RID，无法安全关联详情。",
            code="source_identity_missing",
        )
    try:
        projection = getattr(reader, "read_active_detail_projection", None)
        wrapped = (projection(module, rid, child_table) if callable(projection)
                   else reader.read_active_detail_payload(module, rid))
    except ActiveCatalogReadError as exc:
        raise ChangxiangAIQueryError(
            "镜像详情未通过发布回执或文件完整性校验，本次已停止回答。",
            code="source_integrity_failed",
        ) from exc
    if not isinstance(wrapped, Mapping):
        raise ChangxiangAIQueryError(
            "镜像详情尚未完整发布，本次不能给出可靠统计。",
            code="source_incomplete",
        )
    try:
        return validate_detail_table(wrapped, module, rid, child_table)
    except SourceIntegrityError as exc:
        raise ChangxiangAIQueryError(str(exc), code=exc.code) from exc


def _quantity_totals(
    lines: Iterable[Mapping[str, object]],
    field_name: str,
) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for line in lines:
        totals[_unit(line)] += _decimal(line.get(field_name), field_name=field_name)
    return totals


def _record_slice(records: list[dict[str, str]]) -> tuple[dict[str, str], ...]:
    return tuple(records[:MAX_RESULT_RECORDS])


class ChangxiangAIQueryService:
    """Execute the allow-listed business queries locally and read-only."""

    def __init__(
        self,
        state_dir: Path | str,
        *,
        reader_factory: Callable[[Path | str], CatalogReader] = ActiveCatalogReader,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.reader_factory = reader_factory

    def _reader(self) -> CatalogReader:
        return self.reader_factory(self.state_dir)

    @staticmethod
    def _module(
        reader: CatalogReader,
        table_name: str,
        preferred_module_name: str = "",
    ) -> ActiveModule:
        try:
            matches = tuple(module for module in reader.catalog() if module.table_name == table_name)
        except ActiveCatalogReadError as exc:
            raise ChangxiangAIQueryError(
                "畅想活动镜像无法通过只读目录校验。",
                code="source_unavailable",
            ) from exc
        if not matches:
            raise ChangxiangAIQueryError(
                f"畅想镜像还没有发布 {table_name} 的完整活动数据。",
                code="source_unavailable",
            )
        if preferred_module_name:
            preferred = tuple(
                module for module in matches
                if module.module_name == preferred_module_name
            )
            if len(preferred) == 1:
                return preferred[0]
        if len(matches) != 1:
            raise ChangxiangAIQueryError(
                f"{table_name} 存在多个活动模块，无法确定唯一数据口径。",
                code="source_ambiguous",
            )
        return matches[0]

    @staticmethod
    def _rows(reader: CatalogReader, module: ActiveModule, label: str) -> list[dict[str, object]]:
        try:
            rows = list(
                reader.iter_active_rows(
                    table_name=module.table_name,
                    module_name=module.module_name,
                )
            )
            if module.table_name in {"PurchasePlans", "SalesOrders", "PurchaseOrders", "Shipments"}:
                return deduplicate_headers(rows)
            return rows
        except SourceIntegrityError as exc:
            raise ChangxiangAIQueryError(str(exc), code=exc.code) from exc
        except ActiveCatalogReadError as exc:
            raise ChangxiangAIQueryError(
                f"{label}活动 generation 在读取时发生变化，本次请重新查询。",
                code="source_changed",
            ) from exc

    @staticmethod
    def _check_count(count: int, label: str) -> None:
        if count > MAX_DETAIL_DOCUMENTS:
            raise ChangxiangAIQueryError(
                f"{label}候选单据有 {count} 张，超过单次安全查询上限 {MAX_DETAIL_DOCUMENTS:,} 张。请增加客户、供应商或日期条件。",
                code="query_scope_too_large",
            )

    @classmethod
    def _check_scope(cls, headers: Sequence[Mapping[str, object]], label: str) -> None:
        cls._check_count(len(headers), label)

    def overview(self, *, now: datetime | None = None) -> dict[str, object]:
        reader = self._reader()
        try:
            modules = reader.catalog()
        except ActiveCatalogReadError:
            return {
                "ready": False,
                "reason": "畅想活动镜像无法通过只读目录校验。",
                "cutoff_label": "不可用",
                "source_catalog": [],
                "source_freshness": overview_freshness([], now=now),
            }
        by_table: dict[str, list[ActiveModule]] = defaultdict(list)
        for module in modules:
            by_table[module.table_name].append(module)
        required = (
            "SalesOrders",
            "PurchasePlans",
            "Shipments",
            "PurchaseOrders",
            "Stock",
        )
        missing = [name for name in required if len(by_table[name]) != 1]
        sources = catalog_sources(modules)
        freshness = overview_freshness(sources, now=now)
        timestamps = [source["activated_at"] for source in freshness["sources"]]
        return {
            "ready": bool(modules),
            "status_label": "部分来源可查询" if modules and missing else "镜像可查询" if modules else "镜像待检查",
            "reason": "" if not missing else f"以下来源尚未唯一发布：{'、'.join(missing)}。其他来源可单独查询，涉及这些来源时再核验。",
            "cutoff_label": _cutoff_label(min(timestamps)) if timestamps else "不可用",
            "source_catalog": sources,
            "source_freshness": freshness,
            "module_count": len(modules),
            "supported_query_count": len(SUPPORTED_INTENTS),
        }

    def answer(self, intent: QueryIntent, *, now: datetime) -> QueryAnswer:
        if intent.intent == "shipment_history":
            from .business_reports import business_report
            return business_report(self._reader(), {
                "action": "plan_fulfillment_history", "customer": intent.customer,
                "keycode": _validated_keycode(intent.keycode), "scope": "history",
            }, now=now)
        if intent.intent in {"shipment_schedule", "shipment_recent", "customer_shipment_summary", "next_delivery", "delivery_window"}:
            raise ChangxiangAIQueryError(
                "出货、销售及默认交期须按采购计划完整报表重新解析，旧固定查询不能代替公司业务口径。",
                code="business_route_required",
            )
        handlers: dict[str, Callable[[], QueryAnswer]] = {
            "shipment_document_history": lambda: self._shipment_document_history(_validated_keycode(intent.keycode)),
            "shipment_document_schedule": lambda: self._shipment_schedule(
                as_of=now.date(),
                days=int(intent.days or 30),
                include_today=bool(intent.include_today),
                customer=_validated_text(intent.customer, label="客户"),
            ),
            "sales_next_delivery": lambda: self._next_delivery(
                as_of=now.date(),
                include_today=bool(intent.include_today),
                customer=_validated_text(intent.customer, label="客户"),
            ),
            "sales_delivery_window": lambda: self._delivery_window(
                as_of=now.date(),
                days=int(intent.days or 7),
                include_today=bool(intent.include_today),
                customer=_validated_text(intent.customer, label="客户"),
            ),
            "sales_order_status": lambda: self._sales_order_status(
                _validated_text(intent.order_no, label="销售订单号", required=True)
            ),
            "customer_po_contents": lambda: self._customer_po_contents(
                _validated_text(intent.order_no, label="客户 PO/客户合同号", required=True)
            ),
            "customer_open_orders": lambda: self._customer_open_orders(
                _validated_text(intent.customer, label="客户", required=True),
                as_of=now.date(),
            ),
            "customer_open_order_products": lambda: self._customer_open_order_products(
                _validated_text(intent.customer, label="客户", required=True)
            ),
            "purchase_order_status": lambda: self._purchase_order_status(
                _validated_text(intent.order_no, label="采购订单号", required=True)
            ),
            "purchase_due": lambda: self._purchase_due(
                as_of=now.date(),
                include_today=bool(intent.include_today),
                supplier=_validated_text(intent.supplier, label="供应商"),
            ),
            "purchase_overdue": lambda: self._purchase_overdue(
                as_of=now.date(),
                supplier=_validated_text(intent.supplier, label="供应商"),
            ),
            "stock_lookup": lambda: self._stock_lookup(_validated_keycode(intent.keycode)),
            "product_activity": lambda: self._product_activity(
                as_of=now.date(),
                customer=_validated_text(intent.customer, label="客户"),
                search_groups=_validated_search_groups(intent.search_groups),
                lookback_days=int(intent.lookback_days or 0),
                lookahead_days=int(intent.lookahead_days or 0),
            ),
            "purchase_plan_status": lambda: self._fixed_record_lookup(
                "purchase_plan_status", intent.order_no
            ),
            "shipment_status": lambda: self._fixed_record_lookup(
                "shipment_status", intent.order_no
            ),
            "customer_profile": lambda: self._fixed_record_lookup(
                "customer_profile", intent.customer
            ),
            "supplier_profile": lambda: self._fixed_record_lookup(
                "supplier_profile", intent.supplier
            ),
            "item_profile": lambda: self._fixed_record_lookup(
                "item_profile", intent.keycode
            ),
            "quotation_status": lambda: self._fixed_record_lookup(
                "quotation_status", intent.order_no
            ),
            "inspection_report_status": lambda: self._fixed_record_lookup(
                "inspection_report_status", intent.order_no
            ),
            "billing_notice_status": lambda: self._fixed_record_lookup(
                "billing_notice_status", intent.order_no
            ),
            "settlement_document_status": lambda: self._fixed_record_lookup(
                "settlement_document_status", intent.order_no
            ),
            "export_rebate_status": lambda: self._fixed_record_lookup(
                "export_rebate_status", intent.order_no
            ),
            "order_profit_summary": lambda: self._fixed_record_lookup(
                "order_profit_summary", intent.order_no
            ),
            "complaint_status": lambda: self._fixed_record_lookup(
                "complaint_status", intent.order_no
            ),
            "send_sample_status": lambda: self._fixed_record_lookup(
                "send_sample_status", intent.order_no
            ),
            "receive_sample_status": lambda: self._fixed_record_lookup(
                "receive_sample_status", intent.order_no
            ),
        }
        for summary_intent in FIXED_SUMMARY_SPECS:
            handlers[summary_intent] = (
                lambda intent_name=summary_intent: self._fixed_summary(
                    intent_name,
                    intent,
                    now=now,
                )
            )
        handler = handlers.get(intent.intent)
        if handler is None:
            raise ChangxiangAIQueryError("这个查询类型尚未开放。", code="unsupported_intent")
        if intent.days < 0 or intent.days > MAX_QUERY_DAYS:
            raise ChangxiangAIQueryError(
                f"日期范围必须在 1 到 {MAX_QUERY_DAYS} 天之间。",
                code="query_parameter_invalid",
            )
        if (
            intent.lookback_days < 0
            or intent.lookback_days > MAX_QUERY_DAYS
            or intent.lookahead_days < 0
            or intent.lookahead_days > MAX_QUERY_DAYS
        ):
            raise ChangxiangAIQueryError(
                f"产品交期范围必须在 0 到 {MAX_QUERY_DAYS} 天之间。",
                code="query_parameter_invalid",
            )
        return handler()

    def _fixed_record_lookup(self, intent: str, lookup_value: str) -> QueryAnswer:
        spec = FIXED_LOOKUP_SPECS[intent]
        needle = _validated_text(
            lookup_value,
            label=spec.entity_label,
            required=True,
        )
        reader = self._reader()
        module = self._module(
            reader,
            spec.table,
            preferred_module_name=spec.module_name,
        )
        rows = self._rows(reader, module, spec.entity_label)
        normalized = _identifier_key(needle)
        exact = [
            row for row in rows
            if normalized
            and any(
                _identifier_key(row.get(field)) == normalized
                for field in spec.identifier_fields
            )
        ]
        match_mode = "完整编号/名称精确匹配"
        if intent == "item_profile":
            aliases = [row for row in rows if matches_keycode(row, needle)]
            if aliases:
                if len({primary_keycode(row).casefold() for row in aliases}) > 1:
                    raise ChangxiangAIQueryError("该产品编号对应多个不同产品，请指定完整产品编号。", code="source_ambiguous")
                exact = aliases
                match_mode = "源产品编号及明确双编号别名完整匹配"
        matched = exact
        if not matched and spec.fuzzy_name_fields:
            matched = [
                row for row in rows
                if any(_matches(row.get(field), needle) for field in spec.fuzzy_name_fields)
            ]
            match_mode = "名称不区分大小写包含匹配"
        self._check_scope(matched, spec.entity_label)

        visible_fields = tuple(
            (field, label)
            for field, label in spec.display_fields
            if any(_clean_text(row.get(field)) for row in matched)
        )
        if not visible_fields and matched:
            visible_fields = (("rid", "镜像记录"),)
        records = [
            {
                field: _clean_text(row.get(field)) or "—"
                for field, _label in visible_fields
            }
            for row in matched
        ]
        record_columns = tuple(
            {"key": field, "label": label} for field, label in visible_fields
        )
        if matched:
            answer = (
                f"独立镜像中找到 {len(matched)} 条与“{needle}”匹配的"
                f"{spec.entity_label}记录，已列出可用主表字段。"
            )
        else:
            answer = (
                f"截至镜像数据时间，没有在 {spec.module_name} 中找到与“{needle}”"
                f"匹配的{spec.entity_label}记录。"
            )
        warnings = (
            ("名称采用包含匹配，若出现多个结果请改用完整编号。",)
            if matched and match_mode.startswith("名称")
            else ()
        )
        return QueryAnswer(
            intent=intent,
            category_label=spec.category_label,
            answer=answer,
            facts=(
                {"label": "匹配记录", "value": str(len(matched))},
                {"label": "查询对象", "value": spec.entity_label},
            ),
            evidence=(
                f"只读取畅想独立镜像 {spec.table}::{module.module_name} 当前活动 generation。",
                f"筛选口径：{match_mode}；未执行模型生成 SQL、写入或 Q8 请求。",
            ),
            warnings=warnings,
            cutoff_label=_cutoff_label(module.activated_at),
            source_generation=module.generation_id,
            record_columns=record_columns,
            records=_record_slice(records),
            record_count=len(records),
            suggestions=(
                f"继续询问这条{spec.entity_label}关联的订单、产品或时间信息",
            ),
        )

    def _fixed_summary(
        self,
        intent_name: str,
        intent: QueryIntent,
        *,
        now: datetime,
    ) -> QueryAnswer:
        """Run a bounded header-level summary without model-generated SQL."""

        spec = FIXED_SUMMARY_SPECS[intent_name]
        reader = self._reader()
        module = self._module(
            reader,
            spec.table,
            preferred_module_name=spec.module_name,
        )
        rows = self._rows(reader, module, spec.entity_label)
        if len(rows) > MAX_FIXED_SUMMARY_SOURCE_ROWS:
            raise ChangxiangAIQueryError(
                f"{spec.entity_label}源记录超过固定统计安全上限 "
                f"{MAX_FIXED_SUMMARY_SOURCE_ROWS:,} 条，请增加客户、工厂或日期条件。",
                code="query_scope_too_large",
            )
        parameter_values: dict[str, str] = {}
        query_filters: list[str] = []
        for parameter_name, fields in spec.parameter_fields:
            value = _validated_text(
                getattr(intent, parameter_name),
                label={"customer": "客户", "supplier": "供应商"}.get(
                    parameter_name, parameter_name
                ),
                required=parameter_name in spec.required_parameters,
            )
            parameter_values[parameter_name] = value
            if value:
                query_filters.append(
                    f"{parameter_name} 包含匹配“{value}”（字段：{' / '.join(fields)}）"
                )

        candidates = [
            row
            for row in rows
            if all(
                _party_matches(row, parameter_values.get(parameter_name, ""), fields)
                for parameter_name, fields in spec.parameter_fields
            )
        ]

        date_start: date | None = None
        date_end: date | None = None
        missing_date_count = 0
        if spec.date_field:
            days = max(1, int(intent.days or spec.default_days or 1))
            if spec.date_direction == "future":
                date_start, date_end = _date_window(
                    now.date(),
                    days=days,
                    include_today=bool(intent.include_today),
                )
            else:
                date_end = (
                    now.date()
                    if intent.include_today
                    else now.date() - timedelta(days=1)
                )
                date_start = date_end - timedelta(days=days - 1)
            dated: list[dict[str, object]] = []
            for row in candidates:
                value = _business_date(row.get(spec.date_field))
                if value is None:
                    missing_date_count += 1
                    continue
                if date_start <= value <= date_end:
                    dated.append(row)
            candidates = dated
            query_filters.append(
                f"{spec.date_field}：{date_start.isoformat()} 至 {date_end.isoformat()}"
            )

        if spec.blank_field:
            candidates = [row for row in candidates if not _clean_text(row.get(spec.blank_field))]
            query_filters.append(f"{spec.blank_field} 为空")

        if spec.status_mode == "cancelled":
            candidates = [
                row
                for row in candidates
                if _clean_text(row.get(spec.status_field)) in CANCELLED_STATUSES
            ]
            query_filters.append(f"{spec.status_field} 属于取消/作废状态")
        elif spec.status_mode == "open":
            candidates = [
                row for row in candidates if _active_header(row, spec.status_field)
            ]
            query_filters.append(f"{spec.status_field} 排除取消/作废且记录未归档")
        elif spec.status_mode == "completed_shipment":
            candidates = [
                row
                for row in candidates
                if _clean_text(row.get(spec.status_field)) in COMPLETED_SHIPMENT_STATUSES
            ]
            query_filters.append(f"{spec.status_field} 属于已完成出运状态")

        missing_positive_count = 0
        if spec.positive_field:
            positive: list[dict[str, object]] = []
            for row in candidates:
                raw_value = row.get(spec.positive_field)
                if raw_value in (None, ""):
                    missing_positive_count += 1
                    continue
                if _decimal(raw_value, field_name=spec.positive_field) > 0:
                    positive.append(row)
            candidates = positive
            query_filters.append(f"{spec.positive_field} > 0")

        deduplicated: dict[str, dict[str, object]] = {}
        for index, row in enumerate(candidates):
            business_key = _identifier_key(row.get(spec.distinct_field))
            identity = business_key or _rid(row) or f"row-{index}"
            deduplicated.setdefault(identity, row)
        matched = list(deduplicated.values())

        if spec.date_field:
            matched.sort(
                key=lambda row: (
                    _clean_text(row.get(spec.date_field)),
                    _clean_text(row.get(spec.distinct_field)),
                ),
                reverse=spec.date_direction != "future",
            )
        else:
            matched.sort(
                key=lambda row: _clean_text(row.get(spec.distinct_field)),
                reverse=True,
            )

        status_counts: dict[str, int] = defaultdict(int)
        if spec.status_field:
            for row in matched:
                status_counts[_clean_text(row.get(spec.status_field)) or "未标状态"] += 1
        status_label = "；".join(
            f"{status} {count} {spec.count_unit}"
            for status, count in sorted(status_counts.items(), key=lambda item: (-item[1], item[0]))
        )

        amount_totals: dict[str, Decimal] = defaultdict(Decimal)
        missing_amount_count = 0
        if spec.amount_field:
            for row in matched:
                raw_amount = row.get(spec.amount_field)
                if raw_amount in (None, ""):
                    missing_amount_count += 1
                    continue
                currency = _clean_text(row.get(spec.currency_field)) or "未标币种"
                amount_totals[currency] += _decimal(
                    raw_amount,
                    field_name=spec.amount_field,
                )
        amount_label = _format_currency_totals(amount_totals)

        visible_fields = tuple(
            (field, label)
            for field, label in spec.display_fields
            if any(_clean_text(row.get(field)) for row in matched)
        )
        records = [
            {
                field: _clean_text(row.get(field)) or "—"
                for field, _label in visible_fields
            }
            for row in matched
        ]
        facts: list[dict[str, str]] = [
            {"label": spec.entity_label, "value": f"{len(matched)} {spec.count_unit}"},
        ]
        if spec.date_field and date_start and date_end:
            facts.append(
                {"label": "统计范围", "value": f"{date_start.isoformat()} 至 {date_end.isoformat()}"}
            )
        if spec.amount_field:
            facts.append({"label": "金额合计", "value": amount_label})
        if status_label:
            facts.append({"label": "状态分布", "value": status_label})

        summary_parts = [f"找到 {len(matched)} {spec.count_unit}{spec.entity_label}"]
        if spec.amount_field:
            summary_parts.append(f"金额合计为 {amount_label}")
        if status_label:
            summary_parts.append(f"状态分布为 {status_label}")
        answer = "，".join(summary_parts) + "。"
        if not matched:
            answer = f"按当前筛选条件，没有找到{spec.entity_label}。"

        warnings: list[str] = []
        if missing_date_count:
            warnings.append(
                f"有 {missing_date_count} 条候选记录缺少 {spec.date_field}，未计入日期范围。"
            )
        if missing_positive_count:
            warnings.append(
                f"有 {missing_positive_count} 条候选记录缺少 {spec.positive_field}，未计入正数未完成口径。"
            )
        if missing_amount_count:
            warnings.append(
                f"有 {missing_amount_count} 张记录缺少 {spec.amount_field}，未计入金额合计。"
            )
        cutoff = _cutoff_label(module.activated_at)
        return QueryAnswer(
            intent=intent_name,
            category_label=spec.category_label,
            answer=f"截至镜像发布时间 {cutoff}，{answer}",
            facts=tuple(facts),
            evidence=(
                f"只读取畅想独立镜像 {spec.table}::{module.module_name} 当前活动 generation。",
                f"按 {spec.distinct_field} 去重；未执行模型生成 SQL、写入或 Q8 请求。",
            ),
            warnings=tuple(warnings),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=tuple(
                {"key": field, "label": label} for field, label in visible_fields
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=(f"继续缩小{spec.entity_label}的客户、工厂或日期范围",),
            query_filters=tuple(query_filters),
            query_plan=(
                f"Flash 识别为固定查询 {intent_name}",
                f"服务器读取 {spec.table}::{module.module_name} 并按白名单字段统计",
                f"结果按 {spec.distinct_field} 去重并限制最多显示 {MAX_RESULT_RECORDS} 条明细",
            ),
        )

    def _shipment_document_history(self, keycode: str) -> QueryAnswer:
        reader = self._reader()
        module = self._module(reader, "Shipments")
        headers = self._rows(reader, module, "出运明细")
        completed = [
            row for row in headers
            if _clean_text(row.get("ShipmentStatus")) in COMPLETED_SHIPMENT_STATUSES
        ]
        self._check_scope(completed, "已完成出运单")
        matched_documents: set[str] = set()
        matched_products: set[str] = set()
        matched_lines = 0
        quantities: dict[str, Decimal] = defaultdict(Decimal)
        actual_date_count = 0
        records: list[dict[str, str]] = []
        for header in completed:
            record_id = _rid(header)
            lines = _detail_rows(reader, module, record_id, "ShipmentsLine")
            if _business_date(header.get("ShippingDate")) is not None:
                actual_date_count += 1
            document_quantities: dict[str, Decimal] = defaultdict(Decimal)
            document_lines = 0
            for line in lines:
                if not matches_keycode(line, keycode):
                    continue
                matched_products.add(primary_keycode(line).casefold())
                if len(matched_products) > 1:
                    raise ChangxiangAIQueryError("该编号对应多个不同产品，不能合并单证记录，请指定完整产品编号。", code="source_ambiguous")
                document_lines += 1
                matched_lines += 1
                quantity = _decimal(line.get("ShippingQty"), field_name="ShippingQty")
                quantities[_unit(line)] += quantity
                document_quantities[_unit(line)] += quantity
            if document_lines:
                matched_documents.add(record_id)
                records.append(
                    {
                        "document_no": _clean_text(header.get("InvoiceNO")) or record_id,
                        "customer": _clean_text(header.get("CustomerShortName")) or "—",
                        "shipping_date": _clean_text(header.get("ShippingDate")) or "—",
                        "status": _clean_text(header.get("ShipmentStatus")) or "—",
                        "quantity": _format_quantities(document_quantities),
                    }
                )
        records.sort(
            key=lambda row: (
                row["shipping_date"] != "—",
                row["shipping_date"],
                row["document_no"],
            ),
            reverse=True,
        )
        trip_count = len(matched_documents)
        quantity_label = _format_quantities(quantities)
        cutoff = _cutoff_label(module.activated_at)
        answer = (
            f"截至镜像发布时间 {cutoff}，产品标识 {keycode} 匹配 {trip_count} 张已完成状态的出运单（按单据 RID 去重），"
            f"匹配 {matched_lines} 条产品明细，单证记载数量为 {quantity_label}。这不是公司的默认出货次数统计。"
            if trip_count
            else f"截至镜像发布时间 {cutoff}，未在已完成状态出运单中找到产品标识 {keycode} 的匹配记录；不能据此认定未出货或出货次数为零。"
        )
        warnings: list[str] = []
        if actual_date_count < len(completed):
            warnings.append(
                f"实际出运日期 ShippingDate 仅 {actual_date_count}/{len(completed)} 张已完成出运单有值；本回答是全历史累计，不能据此按实际出运日期分段。"
            )
        return QueryAnswer(
            intent="shipment_document_history",
            category_label="出运与单证",
            answer=answer,
            facts=(
                {"label": "匹配出运单记录", "value": f"{trip_count} 张"},
                {"label": "匹配产品明细", "value": f"{matched_lines} 条"},
                {"label": "单证记载数量", "value": quantity_label},
            ),
            evidence=(
                "仅统计 ShipmentStatus 为“已出货 / 提单确认 / 收缴提单发票”的出运单。",
                "单证数按出运单 RID 去重，不代表按客户 PO 统计的出货次数。产品仅按完整编号或源字段明确的双编号别名匹配，不采用任意包含匹配。",
                f"已校验并读取 {len(completed)} 张已完成出运单详情。",
            ),
            warnings=tuple(warnings),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "document_no", "label": "出运单"},
                {"key": "customer", "label": "客户"},
                {"key": "shipping_date", "label": "实际出运日"},
                {"key": "status", "label": "状态"},
                {"key": "quantity", "label": "本产品数量"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=(
                f"keycode {keycode} 当前库存是多少？",
                "未来 30 天有哪些待出运单？",
            ),
        )

    def _shipment_schedule(
        self,
        *,
        as_of: date,
        days: int,
        include_today: bool,
        customer: str,
    ) -> QueryAnswer:
        reader = self._reader()
        module = self._module(reader, "Shipments")
        headers = self._rows(reader, module, "出运明细")
        start, end = _date_window(as_of, days=days, include_today=include_today)
        candidates = [
            row for row in headers
            if _active_header(row, "ShipmentStatus")
            and _clean_text(row.get("ShipmentStatus")) not in COMPLETED_SHIPMENT_STATUSES
            and (scheduled := _business_date(row.get("ShipmentExpected"))) is not None
            and start <= scheduled <= end
            and _party_matches(row, customer, ("CustomerShortName", "CustomerNo"))
        ]
        self._check_scope(candidates, "待出运单")
        quantities: dict[str, Decimal] = defaultdict(Decimal)
        records: list[dict[str, str]] = []
        line_count = 0
        for header in candidates:
            lines = _detail_rows(reader, module, _rid(header), "ShipmentsLine")
            document_quantities = _quantity_totals(lines, "ShippingQty")
            line_count += len(lines)
            for unit, value in document_quantities.items():
                quantities[unit] += value
            records.append(
                {
                    "expected": _clean_text(header.get("ShipmentExpected"))[:10] or "—",
                    "document_no": _clean_text(header.get("InvoiceNO")) or _rid(header),
                    "customer": _clean_text(header.get("CustomerShortName")) or "—",
                    "status": _clean_text(header.get("ShipmentStatus")) or "—",
                    "quantity": _format_quantities(document_quantities),
                }
            )
        records.sort(key=lambda row: (row["expected"], row["document_no"]))
        quantity_label = _format_quantities(quantities)
        scope = f"（客户包含“{customer}”）" if customer else ""
        cutoff = _cutoff_label(module.activated_at)
        return QueryAnswer(
            intent="shipment_document_schedule",
            category_label="出运与单证",
            answer=(
                f"截至镜像发布时间 {cutoff}，{start.isoformat()} 至 {end.isoformat()} {scope}共有 "
                f"{len(candidates)} 张待出运单、{line_count} 条产品明细，计划出运数量为 {quantity_label}。"
            ),
            facts=(
                {"label": "计划范围", "value": f"{start.isoformat()} 至 {end.isoformat()}"},
                {"label": "待出运单", "value": f"{len(candidates)} 张"},
                {"label": "产品明细", "value": f"{line_count} 条"},
                {"label": "计划数量", "value": quantity_label},
            ),
            evidence=(
                "日期按出运单 ShipmentExpected（预计出运日）统计。",
                "排除已完成、已作废、取消及 archived 出运单。",
                f"客户条件采用客户简称或编号的包含匹配；本次条件：{customer or '全部客户'}。",
            ),
            warnings=(),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "expected", "label": "预计出运日"},
                {"key": "document_no", "label": "出运单"},
                {"key": "customer", "label": "客户"},
                {"key": "status", "label": "状态"},
                {"key": "quantity", "label": "计划数量"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=("下一个销售交期有多少订单要出？", "未来 7 天有哪些销售订单要交货？"),
        )

    @staticmethod
    def _open_sales_lines(lines: Iterable[dict[str, object]]) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        for line in lines:
            if _clean_text(line.get("ShipingState")) == "是":
                continue
            if _decimal(line.get("UnShippingQty"), field_name="UnShippingQty") > 0:
                result.append(line)
        return result

    def _sales_candidates(
        self,
        reader: CatalogReader,
        module: ActiveModule,
        headers: Sequence[dict[str, object]],
    ) -> tuple[list[dict[str, str]], int, dict[str, Decimal]]:
        records: list[dict[str, str]] = []
        line_count = 0
        quantities: dict[str, Decimal] = defaultdict(Decimal)
        for header in headers:
            lines = _detail_rows(reader, module, _rid(header), "SalesOrdersline")
            open_lines = self._open_sales_lines(lines)
            if not open_lines:
                continue
            order_quantities = _quantity_totals(open_lines, "UnShippingQty")
            line_count += len(open_lines)
            for unit, value in order_quantities.items():
                quantities[unit] += value
            records.append(
                {
                    "delivery": _clean_text(header.get("DeliveryDate"))[:10] or "—",
                    "order_no": _clean_text(header.get("SalesOrderNo")) or _rid(header),
                    "customer": _clean_text(header.get("CustomerShortName")) or "—",
                    "status": _clean_text(header.get("SalesOrderStatus")) or "—",
                    "unshipped": _format_quantities(order_quantities),
                }
            )
        return records, line_count, quantities

    def _next_delivery(self, *, as_of: date, include_today: bool, customer: str) -> QueryAnswer:
        reader = self._reader()
        module = self._module(reader, "SalesOrders")
        headers = self._rows(reader, module, "销售合同")
        grouped: dict[date, list[dict[str, object]]] = defaultdict(list)
        for header in headers:
            if not _active_header(header, "SalesOrderStatus"):
                continue
            if not _party_matches(header, customer, ("CustomerShortName", "CustomerNo")):
                continue
            delivery = _business_date(header.get("DeliveryDate"))
            if delivery is None or delivery < as_of or (delivery == as_of and not include_today):
                continue
            grouped[delivery].append(header)

        selected_date: date | None = None
        records: list[dict[str, str]] = []
        line_count = 0
        quantities: dict[str, Decimal] = defaultdict(Decimal)
        checked = 0
        for delivery in sorted(grouped):
            self._check_count(checked + len(grouped[delivery]), "销售交期")
            checked += len(grouped[delivery])
            date_records, date_lines, date_quantities = self._sales_candidates(
                reader, module, grouped[delivery]
            )
            if date_records:
                selected_date = delivery
                records = date_records
                line_count = date_lines
                quantities = date_quantities
                break
        records.sort(key=lambda row: row["order_no"])
        cutoff = _cutoff_label(module.activated_at)
        delivery_label = selected_date.isoformat() if selected_date else "暂无"
        quantity_label = _format_quantities(quantities)
        scope = f"客户包含“{customer}”的" if customer else ""
        answer = (
            f"截至镜像发布时间 {cutoff}，{scope}下一个仍有未出数量的销售交期是 {delivery_label}，"
            f"共有 {len(records)} 张销售合同、{line_count} 条未出产品明细，未出数量为 {quantity_label}。"
            if selected_date
            else f"截至镜像发布时间 {cutoff}，从 {as_of.isoformat()} 起没有找到{scope}仍有未出数量的有效销售合同。"
        )
        return QueryAnswer(
            intent="sales_next_delivery",
            category_label="销售与交期",
            answer=answer,
            facts=(
                {"label": "下一个交期", "value": delivery_label},
                {"label": "待出销售合同", "value": f"{len(records)} 张"},
                {"label": "待出产品明细", "value": f"{line_count} 条"},
                {"label": "未出数量", "value": quantity_label},
            ),
            evidence=(
                f"交期范围从 {as_of.isoformat()} {'当天起' if include_today else '次日起'}计算。",
                "排除已作废、取消及 archived 销售合同。",
                "仅统计 UnShippingQty > 0 且 ShipingState 不等于“是”的产品明细。",
                f"为确定最近有效交期，共校验 {checked} 张候选合同详情。",
            ),
            warnings=(),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "order_no", "label": "销售合同"},
                {"key": "customer", "label": "客户"},
                {"key": "delivery", "label": "交期"},
                {"key": "status", "label": "状态"},
                {"key": "unshipped", "label": "未出数量"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=("未来 7 天有哪些销售订单要交货？", "未来 30 天有哪些待出运单？"),
        )

    def _delivery_window(
        self,
        *,
        as_of: date,
        days: int,
        include_today: bool,
        customer: str,
    ) -> QueryAnswer:
        reader = self._reader()
        module = self._module(reader, "SalesOrders")
        headers = self._rows(reader, module, "销售合同")
        start, end = _date_window(as_of, days=days, include_today=include_today)
        candidates = [
            row for row in headers
            if _active_header(row, "SalesOrderStatus")
            and (delivery := _business_date(row.get("DeliveryDate"))) is not None
            and start <= delivery <= end
            and _party_matches(row, customer, ("CustomerShortName", "CustomerNo"))
        ]
        self._check_scope(candidates, "销售交期")
        records, line_count, quantities = self._sales_candidates(reader, module, candidates)
        records.sort(key=lambda row: (row["delivery"], row["order_no"]))
        quantity_label = _format_quantities(quantities)
        cutoff = _cutoff_label(module.activated_at)
        return QueryAnswer(
            intent="sales_delivery_window",
            category_label="销售与交期",
            answer=(
                f"截至镜像发布时间 {cutoff}，{start.isoformat()} 至 {end.isoformat()} "
                f"{f'客户包含“{customer}”的' if customer else ''}销售交期中，有 {len(records)} 张合同仍待出，"
                f"共 {line_count} 条产品明细，未出数量为 {quantity_label}。"
            ),
            facts=(
                {"label": "交期范围", "value": f"{start.isoformat()} 至 {end.isoformat()}"},
                {"label": "待出合同", "value": f"{len(records)} 张"},
                {"label": "待出明细", "value": f"{line_count} 条"},
                {"label": "未出数量", "value": quantity_label},
            ),
            evidence=(
                "日期按销售合同 DeliveryDate 统计。",
                "排除已作废、取消及 archived 合同；仅统计正数 UnShippingQty。",
                f"客户条件采用客户简称或编号的包含匹配；本次条件：{customer or '全部客户'}。",
            ),
            warnings=(),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "delivery", "label": "交期"},
                {"key": "order_no", "label": "销售合同"},
                {"key": "customer", "label": "客户"},
                {"key": "status", "label": "状态"},
                {"key": "unshipped", "label": "未出数量"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=("下一个销售交期有多少订单要出？", "未来 30 天有哪些待出运单？"),
        )

    def _sales_order_status(self, order_no: str) -> QueryAnswer:
        reader = self._reader()
        module = self._module(reader, "SalesOrders")
        headers = self._rows(reader, module, "销售合同")
        matches = [
            row for row in headers
            if _clean_text(row.get("SalesOrderNo")).casefold() == order_no.casefold()
        ]
        cutoff = _cutoff_label(module.activated_at)
        if not matches:
            return QueryAnswer(
                intent="sales_order_status",
                category_label="销售与交期",
                answer=f"截至镜像发布时间 {cutoff}，没有找到销售合同 {order_no}。",
                facts=({"label": "查询单号", "value": order_no}, {"label": "匹配结果", "value": "0 张"}),
                evidence=("按 SalesOrderNo 完整单号、不区分大小写精确匹配。",),
                warnings=(),
                cutoff_label=cutoff,
                source_generation=module.generation_id,
                suggestions=("下一个销售交期有多少订单要出？",),
            )
        if len(matches) != 1:
            raise ChangxiangAIQueryError("同一销售合同号匹配到多张主记录，无法确定唯一口径。", code="source_ambiguous")
        header = matches[0]
        lines = _detail_rows(reader, module, _rid(header), "SalesOrdersline")
        order_qty = _quantity_totals(lines, "OrderQty")
        shipped_qty = _quantity_totals(lines, "ShippingQty")
        unshipped_qty = _quantity_totals(lines, "UnShippingQty")
        records = [
            {
                "item_no": _clean_text(line.get("ItemNo")) or "—",
                "unit": _unit(line),
                "ordered": _format_decimal(_decimal(line.get("OrderQty"), field_name="OrderQty")),
                "shipped": _format_decimal(_decimal(line.get("ShippingQty"), field_name="ShippingQty")),
                "unshipped": _format_decimal(_decimal(line.get("UnShippingQty"), field_name="UnShippingQty")),
                "shipping_state": _clean_text(line.get("ShipingState")) or "—",
            }
            for line in lines
        ]
        customer = _clean_text(header.get("CustomerShortName")) or "—"
        return QueryAnswer(
            intent="sales_order_status",
            category_label="销售与交期",
            answer=(
                f"销售合同 {order_no} 当前状态为“{_clean_text(header.get('SalesOrderStatus')) or '未标状态'}”，"
                f"客户为 {customer}，交期为 {_clean_text(header.get('DeliveryDate'))[:10] or '未填写'}；"
                f"订单数量 {_format_quantities(order_qty)}，已出 {_format_quantities(shipped_qty)}，未出 {_format_quantities(unshipped_qty)}。"
            ),
            facts=(
                {"label": "合同状态", "value": _clean_text(header.get("SalesOrderStatus")) or "未标状态"},
                {"label": "客户", "value": customer},
                {"label": "交期", "value": _clean_text(header.get("DeliveryDate"))[:10] or "未填写"},
                {"label": "未出数量", "value": _format_quantities(unshipped_qty)},
            ),
            evidence=(
                "销售合同按 SalesOrderNo 完整单号精确匹配。",
                "数量分别汇总 SalesOrdersline 的 OrderQty、ShippingQty、UnShippingQty。",
                f"已校验并读取该合同全部 {len(lines)} 条产品明细。",
            ),
            warnings=(),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "item_no", "label": "Keycode"},
                {"key": "unit", "label": "单位"},
                {"key": "ordered", "label": "订单数"},
                {"key": "shipped", "label": "已出数"},
                {"key": "unshipped", "label": "未出数"},
                {"key": "shipping_state", "label": "出货完成"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=(f"客户 {customer} 还有多少未完成销售订单？", "未来 7 天有哪些销售订单要交货？"),
        )

    def _customer_po_contents(self, customer_po: str) -> QueryAnswer:
        reader = self._reader()
        module = self._module(reader, "PurchasePlans")
        headers = self._rows(reader, module, "采购计划")
        target_key = _identifier_key(customer_po)
        if not target_key:
            raise ChangxiangAIQueryError(
                "客户 PO/客户合同号格式不合法。",
                code="query_parameter_invalid",
            )

        matches: list[dict[str, object]] = []
        for header in headers:
            tokens = _customer_contract_tokens(header.get("CustomerContractNo"))
            if any(_identifier_key(token) == target_key for token in tokens):
                matches.append(header)
        self._check_scope(matches, "客户 PO 采购计划")
        cutoff = _cutoff_label(module.activated_at)

        if not matches:
            candidate_records: list[dict[str, str]] = []
            seen_candidates: set[tuple[str, str]] = set()
            for header in headers:
                for token in _customer_contract_tokens(header.get("CustomerContractNo")):
                    token_key = _identifier_key(token)
                    identity = (_rid(header), token_key)
                    if identity in seen_candidates or not _one_edit_apart(target_key, token_key):
                        continue
                    seen_candidates.add(identity)
                    candidate_records.append(
                        {
                            "customer_po": token,
                            "plan_no": _clean_text(header.get("PurchasePlanNo")) or "—",
                            "customer": _clean_text(header.get("CustomerShortName")) or "—",
                            "delivery": _clean_text(header.get("ShippingDate"))[:10] or "—",
                        }
                    )
            candidate_records.sort(
                key=lambda row: (row["customer_po"], row["plan_no"])
            )
            suggestions = tuple(
                f"客户 PO {row['customer_po']} 里面要出哪些货？"
                for row in candidate_records[:5]
            )
            candidate_label = "、".join(
                dict.fromkeys(row["customer_po"] for row in candidate_records[:5])
            )
            answer = (
                f"截至镜像发布时间 {cutoff}，没有找到客户 PO/客户合同号 {customer_po}；"
                f"发现相差一位的候选合同号：{candidate_label}。请确认号码后再查询。"
                if candidate_records
                else f"截至镜像发布时间 {cutoff}，没有找到客户 PO/客户合同号 {customer_po}。"
            )
            return QueryAnswer(
                intent="customer_po_contents",
                category_label="客户 PO 与采购计划",
                answer=answer,
                facts=(
                    {"label": "查询客户 PO", "value": customer_po},
                    {"label": "精确匹配", "value": "0 张采购计划"},
                    {"label": "相差一位候选", "value": f"{len(candidate_records)} 张"},
                ),
                evidence=(
                    "按 PurchasePlans.CustomerContractNo 的独立合同号精确匹配，不使用包含匹配。",
                    "空格、短横线及大小写在比对时归一化；分号或逗号分隔的多个合同号分别核对。",
                ),
                warnings=(
                    "候选合同仅用于提示可能的漏输或错输；没有读取候选详情，也没有自动把候选货品当成查询结果。",
                ),
                cutoff_label=cutoff,
                source_generation=module.generation_id,
                record_columns=(
                    {"key": "customer_po", "label": "候选客户 PO"},
                    {"key": "plan_no", "label": "采购计划"},
                    {"key": "customer", "label": "客户"},
                    {"key": "delivery", "label": "交货日期"},
                ),
                records=_record_slice(candidate_records),
                record_count=len(candidate_records),
                suggestions=suggestions,
            )

        active_quantities: dict[str, Decimal] = defaultdict(Decimal)
        active_item_numbers: set[str] = set()
        records: list[dict[str, str]] = []
        active_line_count = 0
        inactive_line_count = 0
        remarks: list[str] = []
        multi_contract_plans: list[str] = []
        plan_numbers: list[str] = []
        customers: list[str] = []
        delivery_dates: list[str] = []
        purchase_due_dates: list[str] = []
        sales_order_numbers: list[str] = []

        for header in matches:
            plan_no = _clean_text(header.get("PurchasePlanNo")) or _rid(header)
            plan_numbers.append(plan_no)
            customer = _clean_text(header.get("CustomerShortName")) or "—"
            customers.append(customer)
            delivery_dates.append(_clean_text(header.get("ShippingDate"))[:10] or "—")
            purchase_due_dates.append(
                _clean_text(header.get("PurchShippingDate"))[:10] or "—"
            )
            sales_order_no = _clean_text(header.get("SalesOrderNo"))
            if sales_order_no:
                sales_order_numbers.append(sales_order_no)
            remark = _clean_text(header.get("Remark"))
            if remark:
                remarks.append(f"{plan_no}：{remark}")
            if len(_customer_contract_tokens(header.get("CustomerContractNo"))) > 1:
                multi_contract_plans.append(plan_no)

            lines = _detail_rows(reader, module, _rid(header), "PurchasePlansDelivery")
            for line in lines:
                quantity = _decimal(line.get("OrderQty"), field_name="OrderQty")
                item_no = _clean_text(line.get("ItemNo"))
                if quantity > 0:
                    active_line_count += 1
                    active_quantities[_unit(line)] += quantity
                    if item_no:
                        active_item_numbers.add(item_no)
                    line_status = "当前有效"
                else:
                    inactive_line_count += 1
                    line_status = "数量为0（不计当前要出）" if quantity == 0 else "负数（需复核）"
                records.append(
                    {
                        "plan_no": plan_no,
                        "item_no": item_no or "—",
                        "item_name": (
                            _clean_text(line.get("CHNItemName"))
                            or _clean_text(line.get("ENGItemName"))
                            or "—"
                        ),
                        "supplier": (
                            _clean_text(line.get("SupplierShortName"))
                            or _clean_text(line.get("SupplierNo"))
                            or "—"
                        ),
                        "quantity": f"{_format_decimal(quantity)} {_unit(line)}",
                        "status": line_status,
                    }
                )

        unique_plans = tuple(dict.fromkeys(plan_numbers))
        unique_customers = tuple(dict.fromkeys(customers))
        unique_deliveries = tuple(dict.fromkeys(delivery_dates))
        unique_purchase_due = tuple(dict.fromkeys(purchase_due_dates))
        unique_sales_orders = tuple(dict.fromkeys(sales_order_numbers))
        quantity_label = _format_quantities(active_quantities)
        sales_value_totals: dict[str, Decimal] = defaultdict(Decimal)
        sales_value_line_count = 0
        sales_value_documents = 0
        sales_module = self._module(reader, "SalesOrders")
        sales_headers = self._rows(reader, sales_module, "销售合同")
        linked_sales_order_keys = {
            _identifier_key(number) for number in unique_sales_orders
        }
        sales_headers_by_order: dict[str, list[dict[str, object]]] = defaultdict(list)
        multi_contract_sales_orders: list[str] = []
        for sales_header in sales_headers:
            sales_order_key = _identifier_key(sales_header.get("SalesOrderNo"))
            if sales_order_key not in linked_sales_order_keys:
                continue
            contract_tokens = _customer_contract_tokens(
                sales_header.get("CustomerContractNo")
            )
            if not any(
                _identifier_key(token) == target_key for token in contract_tokens
            ):
                continue
            if len(contract_tokens) != 1:
                multi_contract_sales_orders.append(
                    _clean_text(sales_header.get("SalesOrderNo")) or "未标单号"
                )
                continue
            sales_headers_by_order[sales_order_key].append(sales_header)
        if any(
            len(headers_for_order) != 1
            for headers_for_order in sales_headers_by_order.values()
        ):
            raise ChangxiangAIQueryError(
                "客户 PO 关联销售合同的完整单号不唯一，本次停止回答。",
                code="source_ambiguous",
            )
        matched_sales_headers = [
            headers_for_order[0]
            for headers_for_order in sales_headers_by_order.values()
        ]
        self._check_scope(matched_sales_headers, "客户 PO 关联销售合同")
        for sales_header in matched_sales_headers:
            currency = _validated_text(
                sales_header.get("Currency"),
                label="销售币种",
                required=True,
            ).upper()
            header_total = _decimal(
                sales_header.get("TotalSalesAmount"),
                field_name="TotalSalesAmount",
            )
            sales_lines = _detail_rows(
                reader,
                sales_module,
                _rid(sales_header),
                "SalesOrdersline",
            )
            line_total = sum(
                (
                    _decimal(line.get("SalesAmount"), field_name="SalesAmount")
                    for line in sales_lines
                ),
                Decimal("0"),
            )
            if abs(header_total - line_total) > Decimal("0.01"):
                raise ChangxiangAIQueryError(
                    "客户 PO 关联销售合同的表头货值与产品明细合计不一致，本次停止回答。",
                    code="source_inconsistent",
                )
            sales_value_totals[currency] += header_total
            sales_value_line_count += len(sales_lines)
            sales_value_documents += 1
        sales_value_label = _format_currency_totals(sales_value_totals)
        warnings: list[str] = []
        if remarks:
            warnings.extend(f"合同备注：{remark}" for remark in remarks)
        if multi_contract_plans:
            warnings.append(
                "以下采购计划同时关联多个客户合同号，畅想详情没有提供逐行 PO 分摊字段："
                + "、".join(dict.fromkeys(multi_contract_plans))
                + "。"
            )
        if not unique_sales_orders:
            warnings.append("采购计划没有填写关联销售合同，无法给出客户销售货值。")
        elif sales_value_documents != len(unique_sales_orders):
            warnings.append(
                "部分关联销售合同未同时精确匹配客户 PO，未把这些合同计入销售货值。"
            )
        if multi_contract_sales_orders:
            warnings.append(
                "以下销售合同同时关联多个客户 PO，畅想没有提供逐行 PO 货值分摊字段，"
                "因此未把整张合同金额计入本 PO："
                + "、".join(dict.fromkeys(multi_contract_sales_orders))
                + "。"
            )
        if len(records) > MAX_RESULT_RECORDS:
            warnings.append(
                f"共 {len(records)} 条货品明细，页面仅展示前 {MAX_RESULT_RECORDS} 条。"
            )

        plan_label = "、".join(unique_plans)
        delivery_label = "、".join(unique_deliveries)
        purchase_due_label = "、".join(unique_purchase_due)
        customer_label = "、".join(unique_customers)
        return QueryAnswer(
            intent="customer_po_contents",
            category_label="客户 PO 与采购计划",
            answer=(
                f"客户 PO {customer_po} 精确匹配到 {len(unique_plans)} 张采购计划（{plan_label}），"
                f"客户为 {customer_label}，交货日期 {delivery_label}、采购交期 {purchase_due_label}；"
                f"当前要出 {active_line_count} 条货品，涉及 {len(active_item_numbers)} 个 Keycode，"
                f"数量合计 {quantity_label}；销售货值合计 {sales_value_label}。"
                + (f"另有 {inactive_line_count} 条数量非正数，不计入当前要出。" if inactive_line_count else "")
            ),
            facts=(
                {"label": "客户 PO", "value": customer_po},
                {"label": "采购计划", "value": plan_label},
                {"label": "当前有效货品", "value": f"{active_line_count} 条"},
                {"label": "当前产品数", "value": f"{len(active_item_numbers)} 个 Keycode"},
                {"label": "当前数量", "value": quantity_label},
                {"label": "销售货值", "value": sales_value_label},
            ),
            evidence=(
                "按 PurchasePlans.CustomerContractNo 的独立合同号精确匹配。",
                f"已校验并读取 {len(unique_plans)} 张采购计划的全部 {len(records)} 条 PurchasePlansDelivery 明细。",
                "仅将 OrderQty > 0 的明细计入当前要出数量；数量为 0 或负数的明细保留展示但不计入合计。",
                f"关联销售合同：{'、'.join(unique_sales_orders) or '未填写'}。",
                (
                    f"销售货值按 {sales_value_documents} 张关联销售合同的 TotalSalesAmount 汇总，"
                    f"并与全部 {sales_value_line_count} 条 SalesOrdersline.SalesAmount 明细逐单核对。"
                ),
            ),
            warnings=tuple(warnings),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "plan_no", "label": "采购计划"},
                {"key": "item_no", "label": "货号 / Keycode"},
                {"key": "item_name", "label": "品名"},
                {"key": "supplier", "label": "供应商"},
                {"key": "quantity", "label": "当前数量"},
                {"key": "status", "label": "状态"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=tuple(
                dict.fromkeys(
                    [
                        *(f"销售合同 {number} 当前状态和未出数量是多少？" for number in unique_sales_orders[:2]),
                        "下一个销售交期有多少订单要出？",
                    ]
                )
            ),
        )

    def _customer_open_orders(self, customer: str, *, as_of: date) -> QueryAnswer:
        reader = self._reader()
        module = self._module(reader, "SalesOrders")
        headers = self._rows(reader, module, "销售合同")
        candidates = [
            row for row in headers
            if _active_header(row, "SalesOrderStatus")
            and _party_matches(row, customer, ("CustomerShortName", "CustomerNo"))
        ]
        self._check_scope(candidates, "客户销售合同")
        records, line_count, quantities = self._sales_candidates(reader, module, candidates)
        records.sort(key=lambda row: (row["delivery"] == "—", row["delivery"], row["order_no"]))
        overdue = sum(
            1 for row in records
            if (delivery := _business_date(row["delivery"])) is not None and delivery < as_of
        )
        cutoff = _cutoff_label(module.activated_at)
        return QueryAnswer(
            intent="customer_open_orders",
            category_label="销售与交期",
            answer=(
                f"截至镜像发布时间 {cutoff}，客户条件“{customer}”匹配到 {len(records)} 张仍有未出数量的销售合同，"
                f"共 {line_count} 条未出产品明细，未出数量为 {_format_quantities(quantities)}。"
            ),
            facts=(
                {"label": "未完成合同", "value": f"{len(records)} 张"},
                {"label": "未出明细", "value": f"{line_count} 条"},
                {"label": "已过合同交期", "value": f"{overdue} 张"},
                {"label": "未出数量", "value": _format_quantities(quantities)},
            ),
            evidence=(
                "客户条件采用 CustomerShortName 或 CustomerNo 的包含匹配。",
                "排除已作废、取消及 archived 合同；仅统计正数 UnShippingQty。",
                f"共校验 {len(candidates)} 张客户候选合同详情。",
            ),
            warnings=(f"“已过合同交期”按服务器日期 {as_of.isoformat()} 辅助判断，不等同于已确认客户延误。",),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "delivery", "label": "交期"},
                {"key": "order_no", "label": "销售合同"},
                {"key": "customer", "label": "客户"},
                {"key": "status", "label": "状态"},
                {"key": "unshipped", "label": "未出数量"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=(f"未来 7 天客户 {customer} 有哪些销售订单要交货？", "未来 30 天有哪些待出运单？"),
        )

    def _customer_open_order_products(self, customer: str) -> QueryAnswer:
        reader = self._reader()
        module = self._module(reader, "SalesOrders")
        headers = self._rows(reader, module, "销售合同")
        candidates = [
            row
            for row in headers
            if _active_header(row, "SalesOrderStatus")
            and _party_matches(row, customer, ("CustomerShortName", "CustomerNo"))
        ]
        self._check_scope(candidates, "客户销售合同")

        product_totals: dict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
        product_orders: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        product_labels: dict[tuple[str, str, str], tuple[str, str, str]] = {}
        all_quantities: dict[str, Decimal] = defaultdict(Decimal)
        open_order_keys: set[str] = set()
        open_line_count = 0
        for header in candidates:
            order_no = _clean_text(header.get("SalesOrderNo")) or _rid(header)
            open_lines = self._open_sales_lines(
                _detail_rows(reader, module, _rid(header), "SalesOrdersline")
            )
            if not open_lines:
                continue
            open_order_keys.add(order_no.casefold())
            for line in open_lines:
                item_no = _clean_text(line.get("ItemNo")) or "—"
                product_name = (
                    _clean_text(line.get("CHNItemName"))
                    or _clean_text(line.get("ENGItemName"))
                    or "—"
                )
                unit = _unit(line)
                quantity = _decimal(
                    line.get("UnShippingQty"), field_name="UnShippingQty"
                )
                key = (item_no.casefold(), product_name.casefold(), unit)
                product_labels[key] = (item_no, product_name, unit)
                product_totals[key] += quantity
                product_orders[key].add(order_no.casefold())
                all_quantities[unit] += quantity
                open_line_count += 1

        records = [
            {
                "item_no": product_labels[key][0],
                "product_name": product_labels[key][1],
                "order_count": f"{len(product_orders[key])} 张",
                "unshipped": f"{_format_decimal(quantity)} {product_labels[key][2]}",
            }
            for key, quantity in product_totals.items()
        ]
        records.sort(key=lambda row: (row["item_no"] == "—", row["item_no"], row["product_name"]))
        cutoff = _cutoff_label(module.activated_at)
        if records:
            answer = (
                f"截至镜像发布时间 {cutoff}，客户条件“{customer}”的未完成销售订单中，"
                f"共有 {len(records)} 个待出产品、{open_line_count} 条未出产品明细，"
                f"涉及 {len(open_order_keys)} 张销售合同，未出数量为 {_format_quantities(all_quantities)}。"
            )
        else:
            answer = (
                f"截至镜像发布时间 {cutoff}，客户条件“{customer}”的销售合同中，"
                "没有找到仍有未出数量的产品。"
            )
        return QueryAnswer(
            intent="customer_open_order_products",
            category_label="销售与交期",
            answer=answer,
            facts=(
                {"label": "待出产品", "value": f"{len(records)} 个"},
                {"label": "未出明细", "value": f"{open_line_count} 条"},
                {"label": "关联销售合同", "value": f"{len(open_order_keys)} 张"},
                {"label": "未出数量", "value": _format_quantities(all_quantities)},
            ),
            evidence=(
                "客户条件采用 CustomerShortName 或 CustomerNo 的包含匹配。",
                "排除已作废、取消及 archived 合同；仅统计 UnShippingQty > 0 且 ShipingState 不等于“是”的产品明细。",
                f"共校验 {len(candidates)} 张客户候选合同详情，并按 Keycode、产品名称和单位汇总。",
            ),
            warnings=(
                "同一 Keycode 若产品名称或单位不同会分行显示；不同单位不会相互换算。",
            ),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "item_no", "label": "Keycode"},
                {"key": "product_name", "label": "产品名称"},
                {"key": "order_count", "label": "关联销售合同"},
                {"key": "unshipped", "label": "未出数量"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=(
                f"客户 {customer} 下一个销售交期是什么时候？",
                f"未来 30 天客户 {customer} 有哪些待出运单？",
            ),
        )

    def _purchase_order_status(self, order_no: str) -> QueryAnswer:
        reader = self._reader()
        module = self._module(reader, "PurchaseOrders")
        headers = self._rows(reader, module, "采购合同")
        matches = [
            row for row in headers
            if _clean_text(row.get("PurchaseOrderNo")).casefold() == order_no.casefold()
        ]
        cutoff = _cutoff_label(module.activated_at)
        if not matches:
            return QueryAnswer(
                intent="purchase_order_status",
                category_label="采购与工厂",
                answer=f"截至镜像发布时间 {cutoff}，没有找到采购合同 {order_no}。",
                facts=({"label": "查询单号", "value": order_no}, {"label": "匹配结果", "value": "0 张"}),
                evidence=("按 PurchaseOrderNo 完整单号、不区分大小写精确匹配。",),
                warnings=(),
                cutoff_label=cutoff,
                source_generation=module.generation_id,
                suggestions=("下一个采购交期有多少合同？",),
            )
        if len(matches) != 1:
            raise ChangxiangAIQueryError("同一采购合同号匹配到多张主记录，无法确定唯一口径。", code="source_ambiguous")
        header = matches[0]
        lines = _detail_rows(reader, module, _rid(header), "PurchaseOrdersLine")
        order_qty = _quantity_totals(lines, "OrderQty")
        shipped_qty = _quantity_totals(lines, "ShippingQty")
        unshipped_qty = _quantity_totals(lines, "UnShippingQty")
        records = [
            {
                "item_no": _clean_text(line.get("ItemNo")) or "—",
                "delivery": (_clean_text(line.get("PromiseDate")) or _clean_text(line.get("DeliveryDate")))[:10] or "—",
                "unit": _unit(line),
                "ordered": _format_decimal(_decimal(line.get("OrderQty"), field_name="OrderQty")),
                "shipped": _format_decimal(_decimal(line.get("ShippingQty"), field_name="ShippingQty")),
                "unshipped": _format_decimal(_decimal(line.get("UnShippingQty"), field_name="UnShippingQty")),
            }
            for line in lines
        ]
        supplier = _clean_text(header.get("SupplierShortName")) or _clean_text(header.get("SupplierNo")) or "—"
        return QueryAnswer(
            intent="purchase_order_status",
            category_label="采购与工厂",
            answer=(
                f"采购合同 {order_no} 当前状态为“{_clean_text(header.get('PurchaseOrderStatus')) or '未标状态'}”，"
                f"供应商为 {supplier}，合同交期为 {_clean_text(header.get('ShippingDate'))[:10] or '未填写'}；"
                f"订购 {_format_quantities(order_qty)}，已交 {_format_quantities(shipped_qty)}，未交 {_format_quantities(unshipped_qty)}。"
            ),
            facts=(
                {"label": "采购状态", "value": _clean_text(header.get("PurchaseOrderStatus")) or "未标状态"},
                {"label": "供应商", "value": supplier},
                {"label": "合同交期", "value": _clean_text(header.get("ShippingDate"))[:10] or "未填写"},
                {"label": "未交数量", "value": _format_quantities(unshipped_qty)},
            ),
            evidence=(
                "采购合同按 PurchaseOrderNo 完整单号精确匹配。",
                "数量分别汇总 PurchaseOrdersLine 的 OrderQty、ShippingQty、UnShippingQty。",
                f"已校验并读取该合同全部 {len(lines)} 条产品明细。",
            ),
            warnings=(),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "item_no", "label": "Keycode"},
                {"key": "delivery", "label": "明细交期"},
                {"key": "unit", "label": "单位"},
                {"key": "ordered", "label": "订购数"},
                {"key": "shipped", "label": "已交数"},
                {"key": "unshipped", "label": "未交数"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=(f"供应商 {supplier} 有哪些逾期采购合同？", "下一个采购交期有多少合同？"),
        )

    def _purchase_candidates(
        self,
        reader: CatalogReader,
        module: ActiveModule,
        headers: Sequence[dict[str, object]],
    ) -> tuple[list[dict[str, str]], int, dict[str, Decimal]]:
        records: list[dict[str, str]] = []
        line_count = 0
        quantities: dict[str, Decimal] = defaultdict(Decimal)
        for header in headers:
            lines = _detail_rows(reader, module, _rid(header), "PurchaseOrdersLine")
            open_lines = [
                line for line in lines
                if _decimal(line.get("UnShippingQty"), field_name="UnShippingQty") > 0
            ]
            if not open_lines:
                continue
            order_quantities = _quantity_totals(open_lines, "UnShippingQty")
            line_count += len(open_lines)
            for unit, value in order_quantities.items():
                quantities[unit] += value
            records.append(
                {
                    "shipping_date": _clean_text(header.get("ShippingDate"))[:10] or "—",
                    "order_no": _clean_text(header.get("PurchaseOrderNo")) or _rid(header),
                    "supplier": _clean_text(header.get("SupplierShortName")) or _clean_text(header.get("SupplierNo")) or "—",
                    "status": _clean_text(header.get("PurchaseOrderStatus")) or "—",
                    "unshipped": _format_quantities(order_quantities),
                }
            )
        return records, line_count, quantities

    def _purchase_due(self, *, as_of: date, include_today: bool, supplier: str) -> QueryAnswer:
        reader = self._reader()
        module = self._module(reader, "PurchaseOrders")
        headers = self._rows(reader, module, "采购合同")
        grouped: dict[date, list[dict[str, object]]] = defaultdict(list)
        for header in headers:
            if not _active_header(header, "PurchaseOrderStatus"):
                continue
            if not _party_matches(header, supplier, ("SupplierShortName", "SupplierNo")):
                continue
            shipping_date = _business_date(header.get("ShippingDate"))
            if shipping_date is None or shipping_date < as_of or (shipping_date == as_of and not include_today):
                continue
            grouped[shipping_date].append(header)
        selected: date | None = None
        records: list[dict[str, str]] = []
        line_count = 0
        quantities: dict[str, Decimal] = defaultdict(Decimal)
        checked = 0
        for shipping_date in sorted(grouped):
            self._check_count(checked + len(grouped[shipping_date]), "采购交期")
            checked += len(grouped[shipping_date])
            date_records, date_lines, date_quantities = self._purchase_candidates(
                reader, module, grouped[shipping_date]
            )
            if date_records:
                selected = shipping_date
                records = date_records
                line_count = date_lines
                quantities = date_quantities
                break
        records.sort(key=lambda row: row["order_no"])
        cutoff = _cutoff_label(module.activated_at)
        selected_label = selected.isoformat() if selected else "暂无"
        quantity_label = _format_quantities(quantities)
        answer = (
            f"截至镜像发布时间 {cutoff}，{f'供应商包含“{supplier}”的' if supplier else ''}下一个仍有未交数量的采购交期是 {selected_label}，"
            f"共有 {len(records)} 张采购合同、{line_count} 条未交产品明细，未交数量为 {quantity_label}。"
            if selected
            else f"截至镜像发布时间 {cutoff}，从 {as_of.isoformat()} 起没有找到仍有未交数量的有效采购合同。"
        )
        return QueryAnswer(
            intent="purchase_due",
            category_label="采购与工厂",
            answer=answer,
            facts=(
                {"label": "下一个采购交期", "value": selected_label},
                {"label": "待交采购合同", "value": f"{len(records)} 张"},
                {"label": "待交产品明细", "value": f"{line_count} 条"},
                {"label": "未交数量", "value": quantity_label},
            ),
            evidence=(
                "采购交期按采购合同主表 ShippingDate 统计。",
                "排除已作废、取消及 archived 合同；仅统计正数 UnShippingQty。",
                f"为确定最近有效采购交期，共校验 {checked} 张候选合同详情。",
            ),
            warnings=("合同主表交期可能与个别产品明细 PromiseDate/DeliveryDate 不同；明细日期会在单合同查询中展示。",),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "order_no", "label": "采购合同"},
                {"key": "supplier", "label": "供应商"},
                {"key": "shipping_date", "label": "合同交期"},
                {"key": "status", "label": "状态"},
                {"key": "unshipped", "label": "未交数量"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=("有哪些逾期采购合同？", "未来 7 天有哪些销售订单要交货？"),
        )

    def _purchase_overdue(self, *, as_of: date, supplier: str) -> QueryAnswer:
        reader = self._reader()
        module = self._module(reader, "PurchaseOrders")
        headers = self._rows(reader, module, "采购合同")
        candidates = [
            row for row in headers
            if _active_header(row, "PurchaseOrderStatus")
            and (shipping_date := _business_date(row.get("ShippingDate"))) is not None
            and shipping_date < as_of
            and _party_matches(row, supplier, ("SupplierShortName", "SupplierNo"))
        ]
        self._check_scope(candidates, "逾期采购合同")
        records, line_count, quantities = self._purchase_candidates(reader, module, candidates)
        records.sort(key=lambda row: (row["shipping_date"], row["order_no"]))
        max_days = max(
            ((as_of - parsed).days for row in records if (parsed := _business_date(row["shipping_date"])) is not None),
            default=0,
        )
        cutoff = _cutoff_label(module.activated_at)
        return QueryAnswer(
            intent="purchase_overdue",
            category_label="采购与工厂",
            answer=(
                f"截至镜像发布时间 {cutoff}，{f'供应商包含“{supplier}”的' if supplier else ''}采购合同中，"
                f"有 {len(records)} 张已过合同交期且仍有未交数量，共 {line_count} 条产品明细，未交数量为 {_format_quantities(quantities)}。"
            ),
            facts=(
                {"label": "逾期未交合同", "value": f"{len(records)} 张"},
                {"label": "未交产品明细", "value": f"{line_count} 条"},
                {"label": "最长已过交期", "value": f"{max_days} 天"},
                {"label": "未交数量", "value": _format_quantities(quantities)},
            ),
            evidence=(
                f"以服务器日期 {as_of.isoformat()} 对比采购合同 ShippingDate。",
                "排除已作废、取消及 archived 合同；仅统计正数 UnShippingQty。",
                f"供应商条件采用简称或编号的包含匹配；本次条件：{supplier or '全部供应商'}。",
            ),
            warnings=("“逾期”仅表示合同主表交期早于今天且仍有未交数，不等同于已完成供应商责任认定。",),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "shipping_date", "label": "合同交期"},
                {"key": "order_no", "label": "采购合同"},
                {"key": "supplier", "label": "供应商"},
                {"key": "status", "label": "状态"},
                {"key": "unshipped", "label": "未交数量"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=("下一个采购交期有多少合同？", "未来 30 天有哪些待出运单？"),
        )

    def _product_activity(
        self,
        *,
        as_of: date,
        customer: str,
        search_groups: Sequence[Sequence[str]],
        lookback_days: int,
        lookahead_days: int,
    ) -> QueryAnswer:
        if not search_groups:
            raise ChangxiangAIQueryError(
                "这个问题缺少产品品类、名称或材质条件。",
                code="query_parameter_required",
            )
        reader = self._reader()
        module = self._module(reader, "SalesOrders")
        headers = self._rows(reader, module, "销售合同")
        start = as_of - timedelta(days=lookback_days)
        end = as_of + timedelta(days=lookahead_days)
        candidates = [
            row
            for row in headers
            if _active_header(row, "SalesOrderStatus")
            and (delivery := _business_date(row.get("DeliveryDate"))) is not None
            and start <= delivery <= end
            and _party_matches(row, customer, ("CustomerShortName", "CustomerNo"))
        ]
        self._check_scope(candidates, "品类在出销售合同")

        records: list[dict[str, str]] = []
        quantities: dict[str, Decimal] = defaultdict(Decimal)
        product_keys: set[str] = set()
        order_keys: set[str] = set()
        customer_keys: set[str] = set()
        delivery_dates: list[date] = []
        for header in candidates:
            delivery = _business_date(header.get("DeliveryDate"))
            if delivery is None:
                continue
            lines = _detail_rows(reader, module, _rid(header), "SalesOrdersline")
            for line in self._open_sales_lines(lines):
                if not _product_matches(line, search_groups):
                    continue
                unshipped = _decimal(
                    line.get("UnShippingQty"), field_name="UnShippingQty"
                )
                unit = _unit(line)
                item_no = _clean_text(line.get("ItemNo")) or "—"
                order_no = _clean_text(header.get("SalesOrderNo")) or _rid(header)
                customer_label = _clean_text(header.get("CustomerShortName")) or "—"
                product_name = (
                    _clean_text(line.get("CHNItemName"))
                    or _clean_text(line.get("ENGItemName"))
                    or "—"
                )
                quantities[unit] += unshipped
                product_keys.add(primary_keycode(line).casefold())
                order_keys.add(order_no.casefold())
                customer_keys.add(customer_label.casefold())
                delivery_dates.append(delivery)
                records.append(
                    {
                        "item_no": item_no,
                        "product_name": product_name,
                        "customer_po": _clean_text(header.get("CustomerContractNo")) or "—",
                        "order_no": order_no,
                        "customer": customer_label,
                        "delivery": delivery.isoformat(),
                        "status": _clean_text(header.get("SalesOrderStatus")) or "—",
                        "unshipped": f"{_format_decimal(unshipped)} {unit}",
                    }
                )

        records.sort(
            key=lambda row: (
                abs((_business_date(row["delivery"]) or date.max) - as_of),
                row["delivery"],
                row["order_no"],
                row["item_no"],
            )
        )
        quantity_label = _format_quantities(quantities)
        keyword_label = _search_groups_label(search_groups)
        scope = f"、客户包含“{customer}”" if customer else ""
        cutoff = _cutoff_label(module.activated_at)
        nearest_delivery = (
            min(delivery_dates, key=lambda value: (abs(value - as_of), value)).isoformat()
            if delivery_dates
            else "暂无"
        )
        if records:
            answer = (
                f"截至镜像发布时间 {cutoff}，按“{keyword_label}”{scope}检索，"
                f"在 {start.isoformat()} 至 {end.isoformat()} 的销售交期内找到 "
                f"{len(product_keys)} 个 Keycode、{len(records)} 条仍有未出数量的产品明细，"
                f"涉及 {len(order_keys)} 张销售合同，未出合计 {quantity_label}。"
            )
        else:
            answer = (
                f"截至镜像发布时间 {cutoff}，按“{keyword_label}”{scope}检索，"
                f"在 {start.isoformat()} 至 {end.isoformat()} 的销售交期内没有找到仍有未出数量的匹配产品。"
            )
        primary_label = "".join(group[0] for group in search_groups)
        return QueryAnswer(
            intent="product_activity",
            category_label="产品与在出订单",
            answer=answer,
            facts=(
                {"label": "交期范围", "value": f"{start.isoformat()} 至 {end.isoformat()}"},
                {"label": "匹配 Keycode", "value": f"{len(product_keys)} 个"},
                {"label": "待出销售合同", "value": f"{len(order_keys)} 张"},
                {"label": "未出数量", "value": quantity_label},
                {"label": "最近交期", "value": nearest_delivery},
            ),
            evidence=(
                "DeepSeek 只把问题转成受限的产品同义词组、日期范围和可选客户条件；镜像记录与统计结果不会发给模型。",
                f"产品条件按销售明细 {len(PRODUCT_SEARCH_FIELDS)} 个名称、规格和自定义字段做“组间且、组内或”的包含匹配；本次条件：{keyword_label}。",
                "排除已作废、取消及 archived 销售合同；仅统计 UnShippingQty > 0 且 ShipingState 不等于“是”的产品明细。",
                f"本次校验并只读读取 {len(candidates)} 张交期范围内的候选销售合同详情。",
            ),
            warnings=(
                f"“最近在出”按服务器日期 {as_of.isoformat()} 的前 {lookback_days} 天到后 {lookahead_days} 天、销售合同 DeliveryDate 口径计算；过期但仍未出的合同也保留。",
                "品类采用受控关键词同义词匹配，不等同于人工维护的产品分类；如名称写法特殊，可改用具体中文名、英文名或 Keycode 追问。",
            ),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "item_no", "label": "Keycode"},
                {"key": "product_name", "label": "产品名称"},
                {"key": "customer_po", "label": "客户 PO"},
                {"key": "order_no", "label": "销售合同"},
                {"key": "customer", "label": "客户"},
                {"key": "delivery", "label": "交期"},
                {"key": "status", "label": "状态"},
                {"key": "unshipped", "label": "未出数量"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=(
                f"未来 90 天在出的{primary_label}有哪些？",
                f"客户 TARGET 最近在出的{primary_label}有哪些？",
            ),
        )

    def _stock_lookup(self, keycode: str) -> QueryAnswer:
        reader = self._reader()
        module = self._module(reader, "Stock")
        rows = self._rows(reader, module, "库存信息")
        matched = [
            row for row in rows
            if matches_keycode(row, keycode)
        ]
        if len({primary_keycode(row).casefold() for row in matched}) > 1:
            raise ChangxiangAIQueryError("该编号对应多个不同产品，无法合并库存，请指定完整产品编号。", code="source_ambiguous")
        cutoff = _cutoff_label(module.activated_at)
        if not matched:
            return QueryAnswer(
                intent="stock_lookup",
                category_label="产品与库存",
                answer=(
                    f"截至镜像发布时间 {cutoff}，没有找到 keycode {keycode} 的库存记录，"
                    "因此无法确定当前库存 QTY；没有记录不能解释为库存为 0。"
                ),
                facts=(
                    {"label": "库存匹配记录", "value": "0 条"},
                    {"label": "当前库存 QTY", "value": "无法确定"},
                ),
                evidence=(
                    "按 Stock 原始产品编号及已确认双编号别名完整匹配，不按子串匹配。",
                    "Stock 没有匹配记录时停止数量汇总，不把缺失证据转换为业务零值。",
                    "库存镜像记录身份由导入层按 rid + sid 保持，不把同一主记录下的子行合并。",
                ),
                warnings=(
                    "请确认 keycode 是否正确，或在畅想库存模块核对该产品是否尚未建立库存记录。",
                ),
                cutoff_label=cutoff,
                source_generation=module.generation_id,
                record_columns=(),
                records=(),
                record_count=0,
                suggestions=(
                    f"keycode {keycode} 到现在一共出了多少次货？",
                    "最近在出的不锈钢饭盒有哪些？",
                ),
                verification_status="insufficient",
            )
        by_warehouse: dict[str, Decimal] = defaultdict(Decimal)
        for row in matched:
            warehouse = _clean_text(row.get("Warehouse")) or "未标仓库"
            by_warehouse[warehouse] += _decimal(row.get("QTY"), field_name="QTY")
        total = sum(by_warehouse.values(), Decimal(0))
        records = [
            {"warehouse": warehouse, "quantity": _format_decimal(quantity)}
            for warehouse, quantity in sorted(by_warehouse.items())
        ]
        return QueryAnswer(
            intent="stock_lookup",
            category_label="产品与库存",
            answer=(
                f"截至镜像发布时间 {cutoff}，keycode {keycode} 的当前库存 QTY 合计为 {_format_decimal(total)}，"
                f"分布在 {len(by_warehouse)} 个仓库；该结果由 {len(matched)} 条库存变动记录汇总。"
            ),
            facts=(
                {"label": "库存 QTY", "value": _format_decimal(total)},
                {"label": "涉及仓库", "value": f"{len(by_warehouse)} 个"},
                {"label": "库存变动记录", "value": f"{len(matched)} 条"},
            ),
            evidence=(
                "按 Stock 原始产品编号及已确认双编号别名完整匹配，不按子串匹配。",
                "当前库存按所有匹配记录的 QTY 求和，并按 Warehouse 分组。",
                "库存镜像记录身份由导入层按 rid + sid 保持，不把同一主记录下的子行合并。",
            ),
            warnings=("库存 QTY 没有跨单位换算；本结果使用畅想库存表自身数量口径。",),
            cutoff_label=cutoff,
            source_generation=module.generation_id,
            record_columns=(
                {"key": "warehouse", "label": "仓库"},
                {"key": "quantity", "label": "库存 QTY"},
            ),
            records=_record_slice(records),
            record_count=len(records),
            suggestions=(f"keycode {keycode} 到现在一共出了多少次货？", "未来 30 天有哪些待出运单？"),
        )
