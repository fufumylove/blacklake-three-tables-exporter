import io
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from PIL import Image
from portal_tools.materials_erp.inventory_store import add_master, initialize
from portal_tools.materials_erp.master_store import record, update_master
from portal_tools.materials_erp.product_fields import next_code
from portal_tools.materials_erp.sales_store import connect
from tests import test_materials_erp_master_v2 as master_tests


class ProductFieldsTest(unittest.TestCase):
    client = master_tests.MasterTest.client

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'erp.db'
        initialize(self.path)

    def create(self, category='A', **values):
        return add_master(self.path, 'product', code=values.pop('code', ''), name='面料', unit='米', fields={'category':category, **values}, actor_id=1)

    def test_numbering_and_concurrent_saves(self):
        add_master(self.path, 'product', code='A00009', name='旧面料', unit='米', actor_id=1)
        add_master(self.path, 'product', code='DA00999', name='织带', unit='米', actor_id=1)
        with connect(self.path) as db:
            db.execute("UPDATE erp_products_v2 SET active=0 WHERE code='A00009'")
            self.assertEqual(next_code(db, 'A'), 'A00010')
            self.assertEqual(next_code(db, 'CP'), '')
        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda _: self.create(), range(2)))
        with connect(self.path) as db:
            self.assertEqual({record(db,'product',i)['code'] for i in ids}, {'A00010','A00011'})
        with self.assertRaises(ValueError): self.create('CP')
        self.create('CP', code='43751068')

    def test_validation_and_optional_relations(self):
        for fields in ({'category':''}, {'price':'NaN'}, {'price':'-1'}, {'supplier_id':999}, {'buyer_id':'x'}):
            with self.assertRaises(ValueError): self.create(**fields)
        supplier = add_master(self.path, 'supplier', code='S1', name='供应商', actor_id=1)
        product = self.create(price='12.50', supplier_id=supplier)
        with connect(self.path) as db:
            saved = dict(record(db,'product', product))
        self.assertEqual(saved['price'], '12.50')
        update_master(self.path, 'product', product, values={**saved, 'price':''}, expected_revision=0, actor_id=1)
        with connect(self.path) as db:
            self.assertEqual(record(db,'product',product)['price'], '')
            self.assertEqual(record(db,'product',product)['supplier_id'], supplier)

    def png(self):
        stream = io.BytesIO()
        Image.new('RGB',(10,10),'red').save(stream,format='PNG')
        stream.seek(0)
        return stream

    def test_http_image_and_atomic_failure(self):
        client = self.client()
        url = '/materials-erp/v2/master?kind=product&create=1'
        data = dict(csrf_token='csrf', category='A', name='图片商品', unit='米')
        self.assertEqual(client.get(url+'&category_code=A').json['code'],'A00001')
        self.assertEqual(client.post(url,data={**data, 'image':(io.BytesIO(b'bad'),'bad.png')}).status_code,400)
        self.assertEqual(client.post(url,data={**data,'image':(self.png(),'a.png')}).status_code,302)
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_products_v2').fetchone()[0],1)
            item = dict(db.execute('SELECT * FROM erp_products_v2').fetchone())
        detail = f"/materials-erp/v2/master/product/{item['id']}"
        image = client.get(detail+'?image=1')
        self.assertEqual(image.status_code,200)
        self.assertEqual(image.mimetype,'image/png')
        self.assertIn('no-store',image.headers['Cache-Control'])
        update = {**data, 'code':item['code'], 'action':'save', 'revision':'99','name':'不应保存','image':(self.png(),'new.png')}
        self.assertEqual(client.post(detail,data=update).status_code,400)
        with connect(self.path) as db:
            self.assertEqual(record(db,'product',item['id'])['name'],'图片商品')
        self.assertEqual(client.get(detail+'?image=1').data,image.data)
        self.assertEqual(client.post(url,data={**data,'csrf_token':'bad','image':(self.png(),'a.png')}).status_code,403)
        self.actions={'view','print'}
        self.assertEqual(client.post(url,data=data).status_code,403)
        self.assertIn('商品图片',client.get(detail).get_data(as_text=True))

    def test_extended_form_roundtrip_and_validation(self):
        client = self.client()
        url = '/materials-erp/v2/master?kind=product&create=1'
        values = dict(csrf_token='csrf', category='A', name='多单位商品', unit='个',
                      specification='24个装', details='商品描述', multi_unit='1', alt_unit_1='箱',
                      alt_ratio_1='24', purchase_unit='箱', sale_unit='个', stock_unit='个',
                      price='2.5', retail_price='5', stock_days='7')
        for changes in ({'alt_ratio_1':'0'}, {'alt_unit_1':'个'}, {'purchase_unit':'包'},
                        {'stock_days':'1.5'}, {'retail_price':'NaN'}):
            self.assertEqual(client.post(url, data={**values, **changes}).status_code, 400)
        self.assertEqual(client.post(url, data=values).status_code, 302)
        with connect(self.path) as db:
            item = dict(db.execute('SELECT * FROM erp_products_v2').fetchone())
            self.assertEqual(db.execute('SELECT count(*) FROM erp_products_v2').fetchone()[0], 1)
        for key in ('specification', 'details', 'multi_unit', 'alt_unit_1', 'alt_ratio_1',
                    'purchase_unit', 'retail_price', 'stock_days'):
            self.assertEqual(item[key], values[key])
        detail = f"/materials-erp/v2/master/product/{item['id']}"
        body = client.get(detail).get_data(as_text=True)
        self.assertIn('value="24个装"', body)
        self.assertIn('value="24"', body)
        self.assertEqual(body.count('name="details"'), 1)
        update = {**values, 'code':item['code'], 'revision':'0', 'action':'save', 'multi_unit':'', 'stock_days':'0'}
        self.assertEqual(client.post(detail, data=update).status_code, 302)
        with connect(self.path) as db:
            saved = record(db, 'product', item['id'])
            self.assertEqual(saved['alt_unit_1'], '')
            self.assertEqual(saved['purchase_unit'], '')
            self.assertEqual(saved['stock_days'], '0')
