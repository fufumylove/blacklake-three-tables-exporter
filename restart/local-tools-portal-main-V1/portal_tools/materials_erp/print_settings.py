"""ERP-only print identity and paper preferences; no portal-wide settings."""
from .sales_store import connect
from .inventory_store import initialize, _log

PAPERS = {
    'a4-landscape': {'label':'A4 横向', 'css':'A4 landscape', 'width':'273mm', 'height':'186mm', 'margin':'12mm'},
    'a4-portrait': {'label':'A4 纵向', 'css':'A4 portrait', 'width':'186mm', 'height':'273mm', 'margin':'12mm'},
    'third-a4': {'label':'A4 三等分（210 × 99 mm）', 'css':'210mm 99mm', 'width':'194mm', 'height':'83mm', 'margin':'8mm'},
}
DEFAULTS = {'company_name':'', 'company_address':'', 'company_phone':'', 'paper':'a4-landscape'}


def initialize_print_settings(path):
    initialize(path)
    with connect(path) as db:
        db.execute('CREATE TABLE IF NOT EXISTS erp_print_settings_v2 (key TEXT PRIMARY KEY, value TEXT NOT NULL)')


def read_print_settings(db):
    values = dict(DEFAULTS)
    # Read paths also support old ledgers without writing schema in a read transaction.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='erp_print_settings_v2'").fetchone():
        values.update({row['key']: row['value'] for row in db.execute('SELECT key,value FROM erp_print_settings_v2') if row['key'] in DEFAULTS})
    return values


def save_print_settings(path, values, actor_id):
    settings = {key:str(values.get(key, '')).strip() for key in DEFAULTS}
    for key in ('company_name', 'company_address', 'company_phone'):
        if len(settings[key]) > (300 if key == 'company_address' else 160):
            raise ValueError('打印抬头或联系信息过长')
    if settings['paper'] not in PAPERS:
        raise ValueError('打印纸张无效')
    initialize_print_settings(path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        for key, value in settings.items():
            db.execute('INSERT INTO erp_print_settings_v2(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))
        _log(db, 'settings', 0, '修改打印设置', actor_id)
