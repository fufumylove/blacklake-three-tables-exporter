#!/usr/bin/env python3
"""Install portal-only data-disk scratch paths and mount dependencies.

Does not restart services. Configuration backups are kept on the data disk.
"""
from __future__ import annotations

import argparse
import grp
import os
import pwd
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from portal_tools.runtime_storage import CANONICAL_RUNTIME, require_data_mount


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    require_data_mount(CANONICAL_RUNTIME)
    service_user = subprocess.check_output(['systemctl', 'show', 'local-tools-portal', '-p', 'User', '--value'], text=True).strip()
    account = pwd.getpwnam(service_user)
    nginx_account = pwd.getpwnam('nginx')
    if account.pw_uid == 0:
        raise RuntimeError('portal service must not run as root')
    directories = {
        'tmp': (account.pw_uid, account.pw_gid, 0o700),
        'cache': (account.pw_uid, account.pw_gid, 0o700),
        'deploy-tmp': (0, account.pw_gid, 0o750),
        'deployment-jobs': (0, 0, 0o700),
        'system-archives': (0, account.pw_gid, 0o750),
        'ops-backups': (0, account.pw_gid, 0o750),
        'nginx': (0, nginx_account.pw_gid, 0o750),
        'nginx/client_temp': (nginx_account.pw_uid, nginx_account.pw_gid, 0o700),
        'nginx/proxy_temp': (nginx_account.pw_uid, nginx_account.pw_gid, 0o700),
    }
    mount_unit = 'var-lib-local\\x2dtools\\x2dportal.mount'
    mount_policy = ('[Unit]\nRequiresMountsFor=/var/lib/local-tools-portal\n'
                    'ConditionPathIsMountPoint=/var/lib/local-tools-portal\n'
                    f'BindsTo={mount_unit}\nAfter={mount_unit}\n')
    temporary_policy = ('\n[Service]\n'
                        'Environment=TMPDIR=/var/lib/local-tools-portal/tmp\n'
                        'Environment=TMP=/var/lib/local-tools-portal/tmp\n'
                        'Environment=TEMP=/var/lib/local-tools-portal/tmp\n'
                        'Environment=SQLITE_TMPDIR=/var/lib/local-tools-portal/tmp\n'
                        'Environment=XDG_CACHE_HOME=/var/lib/local-tools-portal/cache\n'
                        'Environment=PYTHONDONTWRITEBYTECODE=1\n')
    units = ['local-tools-portal', 'local-tools-portal-packaging-reminders',
             'local-tools-portal-packaging-email-reminders', 'local-tools-portal-packaging-preview-cache-gc']
    configs = {Path(f'/etc/systemd/system/{name}.service.d/70-data-storage.conf'): mount_policy + temporary_policy for name in units}
    configs[Path('/etc/systemd/system/nginx.service.d/70-portal-data-storage.conf')] = mount_policy
    configs[Path('/etc/nginx/conf.d/00-local-tools-portal-storage.conf')] = (
        '# Portal upload and response buffers live on the mounted data disk.\n'
        'client_body_temp_path /var/lib/local-tools-portal/nginx/client_temp 1 2;\n'
        'proxy_temp_path /var/lib/local-tools-portal/nginx/proxy_temp 1 2;\n')
    print('directories=' + ', '.join(directories))
    print('configuration_files=' + str(len(configs)))
    if not args.apply:
        return 0
    if os.geteuid() != 0:
        raise RuntimeError('installation requires root')
    for name, (uid, gid, mode) in directories.items():
        path = CANONICAL_RUNTIME / name
        if path.is_symlink():
            raise RuntimeError('refusing a symlink storage directory')
        path.mkdir(exist_ok=True, mode=mode)
        if path.stat().st_dev != CANONICAL_RUNTIME.stat().st_dev:
            raise RuntimeError('storage directory is not on the data disk')
        os.chown(path, uid, gid)
        os.chmod(path, mode)
    backup = CANONICAL_RUNTIME / 'ops-backups' / ('storage-policy-' + time.strftime('%Y%m%d%H%M%S'))
    backup.mkdir(mode=0o700)
    for path, content in configs.items():
        if path.is_symlink():
            raise RuntimeError('refusing a symlink configuration file')
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            target = backup / str(path).lstrip('/')
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        staging = path.with_name(path.name + '.storage-new')
        with staging.open('w') as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        staging.chmod(0o644)
        staging.replace(path)
    subprocess.run(['nginx', '-t'], check=True)
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    print('storage_policy_installed=OK; service restart and nginx reload still required')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
