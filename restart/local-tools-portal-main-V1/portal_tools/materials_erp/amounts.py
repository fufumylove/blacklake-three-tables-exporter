"""Money calculations for tax-inclusive ERP document lines."""
from decimal import Decimal, ROUND_HALF_UP


def gross_amount(quantity, tax_price):
    return (Decimal(str(quantity)) * Decimal(str(tax_price))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
