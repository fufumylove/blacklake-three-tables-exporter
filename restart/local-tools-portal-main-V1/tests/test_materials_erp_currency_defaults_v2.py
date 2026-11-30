import tempfile
import unittest
from pathlib import Path
from portal_tools.materials_erp.currency_defaults import install
from portal_tools.materials_erp.inventory_store import add_master
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.master_store import update_master


class CurrencyDefaultsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'erp.db'

    def test_install_and_preserve_changes(self):
        self.assertEqual(install(self.path), ['CNY', 'USD'])
        with connect(self.path) as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM erp_basic_records_v2 ORDER BY code")]
        self.assertEqual([(r['code'], r['amount_precision'], r['price_precision'], r['exchange_rate']) for r in rows],
                         [('CNY','3','4','1'), ('USD','2','2','7')])
        usd = rows[1]
        update_master(self.path, 'currency', usd['id'], values=dict(usd, exchange_rate='7.2'), expected_revision=0, actor_id=1)
        self.assertEqual(install(self.path), [])
        with connect(self.path) as db:
            self.assertEqual(db.execute("SELECT exchange_rate FROM erp_basic_records_v2 WHERE code='USD'").fetchone()[0], '7.2')
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_invalid_values_do_not_create_records(self):
        install(self.path)
        for fields in ({'exchange_rate':'NaN'}, {'exchange_rate':'0'}, {'exchange_rate':'-1'},
                       {'price_precision':'2.5'}, {'amount_precision':'9'}, {'show_symbol':'invalid'}):
            with self.assertRaises(ValueError):
                add_master(self.path, 'currency', code='BAD', name='bad', actor_id=1, fields=fields)
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_basic_records_v2').fetchone()[0], 2)
