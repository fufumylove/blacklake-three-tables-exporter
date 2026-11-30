"""Authenticated, CSRF-protected manual product association routes."""
from __future__ import annotations

import hmac
from flask import abort, flash, redirect, request, url_for, render_template

from packaging_approval_store import get_project, get_product_association, set_product_association


def register_packaging_product_routes(app, *, ensure_db, reader_factory, current_user,
                                      can_manage, csrf_token, can_read=lambda: False):
    def project_for(project_id):
        if not current_user():
            abort(401)
        project = get_project(ensure_db(), project_id)
        if not project or project.get('deleted_at'):
            abort(404)
        if not can_manage(project) or not can_read() or project.get('archived_at'):
            abort(403)
        return project

    def search(project_id):
        project = project_for(project_id)
        query = str(request.args.get('q') or '').strip()
        result = {'results': [], 'available': True, 'truncated': False}
        error = ''
        if query:
            try:
                result = reader_factory().search(query)
            except Exception:
                error = '无法搜索当前产品资料，请检查输入及镜像同步状态。'
        return render_template('packaging_product_link.html', project=project, query=query,
            result=result, error=error, csrf=csrf_token(),
            association=get_product_association(ensure_db(), project_id))

    def save(project_id):
        project_for(project_id)
        if not hmac.compare_digest(str(request.form.get('csrf_token') or ''), csrf_token()):
            abort(403)
        try:
            if request.form.get('action') == 'unlink':
                product = None
            else:
                product = reader_factory().read(request.form.get('module'), request.form.get('rid'))
                if product is None or product['generation_id'] != request.form.get('generation_id'):
                    raise ValueError('产品资料已更新，请重新搜索并确认。')
            set_product_association(ensure_db(), project_id=project_id, product=product,
                user_id=current_user()['id'], expected_linked_at=request.form.get('linked_at', '0'))
            flash('产品关联已保存，请重新运行 AI 预审。')
        except ValueError as exc:
            flash(str(exc))
        except Exception:
            flash('产品关联保存失败，当前关联未修改。')
        return redirect(url_for('packaging_product_search', project_id=project_id))

    app.add_url_rule('/packaging-approval/projects/<int:project_id>/product',
        endpoint='packaging_product_search', view_func=search, methods=['GET'])
    app.add_url_rule('/packaging-approval/projects/<int:project_id>/product',
        endpoint='packaging_product_link', view_func=save, methods=['POST'])
