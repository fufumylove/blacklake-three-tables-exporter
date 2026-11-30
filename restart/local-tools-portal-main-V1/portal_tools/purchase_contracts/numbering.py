"""Allocate shared annual contract numbers inside the caller's write transaction."""
import json
import re


class ContractNumbers:
    def __init__(self, db, manual_numbers=()):
        # Deleted/cancelled contracts and original Q8 numbers remain occupied.
        self.occupied = set()
        for row in db.execute('SELECT number,body FROM contracts'):
            self.occupied.add(row['number'].strip().upper())
            self.occupied.add(str(json.loads(row['body']).get('source_number') or '').strip().upper())
        self.occupied.update(row['number'].strip().upper() for row in db.execute('SELECT number FROM q8_contracts'))
        used = self.occupied | {str(n).strip().upper() for n in manual_numbers}
        # Imported plans can refer to historical contracts not yet migrated.
        # Reserve these for automatic allocation, while retaining manual entry
        # of an original plan number when no contract already owns it.
        for row in db.execute('SELECT body FROM plans'):
            used.update(str(p.get('采购合同') or '').strip().upper() for p in json.loads(row['body']))
        self.highest = {}
        for number in used:
            match = re.fullmatch(r'ALX([0-9]{2})([0-9]{4})', number)
            if match:
                year, serial = match.groups()
                self.highest[year] = max(self.highest.get(year, 0), int(serial))

    def next(self, signed_date):
        year = f'{signed_date.year % 100:02d}'
        serial = self.highest.get(year, 0) + 1
        if serial > 9999:
            raise ValueError(f'{signed_date.year} 年采购合同四位流水号已用完，请联系管理员确认编号规则。')
        self.highest[year] = serial
        return f'ALX{year}{serial:04d}'
