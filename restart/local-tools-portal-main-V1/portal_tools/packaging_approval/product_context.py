"""Read only the explicitly selected product's packaging fields from the mirror."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from portal_tools.q8_data.active_catalog import ActiveCatalogReader

# Explicit projection applies even to administrators. Prices/personnel never leave here.
PRODUCT_FIELDS = {
    'ItemNo': '产品编号', 'khcpbh': '客户产品编号',
    'CHNItemName': '中文名称', 'ENGItemName': '英文名称',
    'CHNSpecification': '中文规格', 'ENGSpecification': '英文规格',
    'Barcode': '条码', 'Country': '产品资料国家字段', 'Unit': '单位',
}
SEARCH_FIELDS = ('ItemNo', 'khcpbh', 'Barcode', 'CHNItemName', 'ENGItemName')


def _text(value):
    return '' if value is None else str(value).strip()


class PackagingProductReader:
    def __init__(self, state_dir: Path, *, reader=None):
        self.reader = reader if reader is not None else ActiveCatalogReader(state_dir)

    def _modules(self):
        return tuple(m for m in self.reader.catalog() if m.table_name == 'Items')

    @staticmethod
    def _project(module, row):
        rid = _text(row.get('rid'))
        if not rid:
            return None
        fields = {key: _text(row.get(key))[:1000] for key in PRODUCT_FIELDS}
        return {
            'module': module.module_name, 'rid': rid, 'fields': fields,
            'field_rows': [{'key': key, 'label': label, 'value': fields[key]}
                           for key, label in PRODUCT_FIELDS.items()],
            'generation_id': module.generation_id,
            'synced_at': module.activated_at,
            'synced_label': datetime.fromtimestamp(module.activated_at, ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M'),
        }

    def search(self, query):
        query = _text(query)
        if not 2 <= len(query) <= 100:
            raise ValueError('请输入 2–100 个字符的产品编号、条码或名称。')
        results = []
        truncated = False
        modules = self._modules()
        for module in modules:
            payload = self.reader.read_query(table_name='Items', module_name=module.module_name,
                page=1, page_size=21, query=query,
                quick_search_fields=[field for field in SEARCH_FIELDS if field in module.fields])
            if not payload or payload.get('active_generation_id') != module.generation_id:
                raise ValueError('产品资料同步期间发生变化，请重新搜索。')
            truncated |= int(payload.get('filtered_count') or 0) > 20
            for row in payload['rows']:
                product = self._project(module, row)
                if product:
                    results.append(product)
        return {'results': results[:20], 'truncated': truncated or len(results) > 20,
                'available': bool(modules)}

    def read(self, module_name, rid):
        module_name, rid = _text(module_name), _text(rid)
        if not module_name or not rid or len(module_name) > 120 or len(rid) > 160:
            raise ValueError('产品关联信息无效。')
        module = next((m for m in self._modules() if m.module_name == module_name), None)
        if module is None:
            raise ValueError('关联产品在当前镜像中不存在，请重新选择。')
        payload = self.reader.read_query(table_name='Items', module_name=module_name,
            page=1, page_size=2, filters={'rid': rid},
            filter_definitions=({'id': 'rid', 'field': 'rid', 'type': 'exact'},))
        if not payload or payload.get('active_generation_id') != module.generation_id:
            raise ValueError('产品资料同步期间发生变化，请重新选择。')
        if payload.get('filtered_count') != 1 or len(payload['rows']) != 1:
            raise ValueError('关联产品在当前镜像中不存在或不唯一，请重新选择。')
        return self._project(module, payload['rows'][0])



def review_product_context(reader, association, *, can_read=True):
    if not can_read:
        return {"status": "denied", "message": "当前账号没有畅想镜像读取权限，无法通过镜像核实产品字段。"}
    if not association:
        return {'status': 'unlinked', 'message': '未关联畅想产品，产品编号、名称、规格和条码无法通过镜像核实。'}
    try:
        product = reader.read(association['module'], association['rid'])
    except Exception:
        return {'status': 'unavailable', 'message': '关联产品资料暂不可读取，请检查镜像同步状态或重新关联；本次无法通过镜像核实产品字段。'}
    return {'status': 'linked', 'message': '已读取手动确认的畅想产品。镜像资料并非实时数据。',
            'product': product, 'linked_at': association['linked_at'],
            'linked_by_user_id': association['linked_by_user_id']}
