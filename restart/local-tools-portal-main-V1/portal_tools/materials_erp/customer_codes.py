"""Additional customer codes owned by the materials ERP import.

Keep the ERP prefix separate from the legacy Kingdee CST code allocation.
Explicit customer numbers supplied in a workbook still take precedence.
"""

PURCHASE_PLAN_CUSTOMERS = {
    'TARGET 048（KH）': 'ERP-TARGET-048-KH',
    'TARGET 040（TH）': 'ERP-TARGET-040-TH',
    'KMART 048（KH）': 'ERP-KMART-048-KH',
    'KMART 076（KH）': 'ERP-KMART-076-KH',
    'KMART 022': 'ERP-KMART-022',
    'KMART 028': 'ERP-KMART-028',
}
