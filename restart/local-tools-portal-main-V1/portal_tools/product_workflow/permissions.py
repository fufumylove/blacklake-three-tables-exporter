from auth_store import is_guest_account, is_user_expired


def internal(actor):
    return bool(actor and actor.get('is_active', True) and not is_guest_account(actor) and not is_user_expired(actor))


def manager(actor, project):
    return internal(actor) and (actor.get('role') == 'admin' or actor['id'] == project['owner_id'])


def editor(actor, project, step):
    return manager(actor, project) or actor['id'] in [step.get('owner_id'), *step.get('collaborators', [])]
