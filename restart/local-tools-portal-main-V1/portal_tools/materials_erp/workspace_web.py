"""Persistent ERP workspace and permission-aware direct module menus."""
from flask import abort, render_template, url_for


def register_workspace_v2(app, *, require_access, current_user_id, can_action, can_write):
    @app.get('/materials-erp/v2/workspace')
    def materials_erp_v2_workspace():
        denied = require_access('materials_erp', url_for('materials_erp_v2_workspace'))
        if denied is not None:
            return denied
        if current_user_id() is None:
            abort(403)
        groups = []

        def item(label, module, endpoint, **params):
            if not can_action(module, 'view'):
                return None
            return dict(label=label, url=url_for(endpoint, **params))

        def group(label, entries):
            visible = [entry for entry in entries if entry]
            if visible:
                groups.append(dict(label=label, entries=visible))

        def stock(label):
            return item(label, 'inventory', 'materials_erp_v2_inventory', kind=label)

        group('销售管理', [item('销售订单', 'sales', 'materials_erp_sales_v2'), stock('销售出库'), item('畅想同步 · 待核对', 'sales', 'materials_erp_q8_sync', kind='sales')])
        group('采购管理', [item('采购计划单', 'purchase', 'materials_erp_v2_purchase_plans'), item('采购订单', 'purchase', 'materials_erp_v2_purchase'), stock('采购入库'),
            item('付款单', 'purchase', 'materials_erp_v2_payments', kind='payment'),
            item('预付款单', 'purchase', 'materials_erp_v2_payments', kind='prepayment'), item('畅想同步 · 待核对', 'purchase', 'materials_erp_q8_sync', kind='purchase')])
        group('生产管理', [item('BOM', 'production', 'materials_erp_v2_production', view='bom'), item('生产任务单', 'production', 'materials_erp_v2_production', view='tasks'), stock('生产领料'), stock('完工入库')])
        group('库存管理', [item('即时库存', 'inventory', 'materials_erp_v2_inventory', view='stock'), stock('其他入库'), stock('其他出库'), stock('物料清点'), item('仓库管理', 'master', 'materials_erp_v2_master', kind='warehouse')])
        group('基础资料', [item(label, 'master', 'materials_erp_v2_master', kind=kind) for kind, label in [('product','商品资料'),('supplier','供应商信息'),('department','部门'),('employee','职员'),('warehouse','仓库'),('location','仓位'),('currency','货币'),('unit','计量单位')]])
        if can_write():
            group('系统设置', [dict(label=label, url=url_for('materials_erp_v2_settings', view=view)) for view, label in [('roles','岗位权限'),('print','打印设置'),('logs','操作日志')]])
        return render_template('materials_erp_v2_workspace.html', groups=groups)
