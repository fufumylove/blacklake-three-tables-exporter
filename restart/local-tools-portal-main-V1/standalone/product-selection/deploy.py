"""Run on the existing server after uploading this exact source directory.
No portal code is deployed. Nginx configuration is backed up and restored on failure.
"""
import os, shutil, subprocess, secrets, time, urllib.request
from pathlib import Path
run=lambda *args: subprocess.run(args,check=True)
base=Path('/var/lib/local-tools-portal')
assert os.path.ismount(base) and base.stat().st_dev!=Path('/').stat().st_dev
source=Path(__file__).resolve().parent
assert str(source).startswith('/opt/website-selection.releases/')
root=base/'website-selection';root.mkdir(exist_ok=True)
run('chown','localtoolsportal:localtoolsportal',str(root));run('chmod','750',str(root))
venv=source/'.venv'
if not venv.exists(): shutil.copytree('/opt/local-tools-portal/.venv',venv,symlinks=True)
run(str(venv/'bin/python'),'-m','unittest','-v','test_selection')
env=Path('/etc/website-selection.env')
if not env.exists():
    env.write_text('SELECTION_SECRET='+secrets.token_hex(48)+'\nSELECTION_DATA='+str(root)+'\nSELECTION_AUTH_DB='+str(base/'auth/users.db')+'\n')
    env.chmod(0o600)
unit=Path('/etc/systemd/system/website-selection.service')
assert not unit.exists(), 'Existing service requires an explicit update/rollback procedure'
unit.write_text('''[Unit]
Description=Orientgrow internal product selection library
After=network.target
RequiresMountsFor=/var/lib/local-tools-portal
[Service]
User=localtoolsportal
Group=localtoolsportal
WorkingDirectory='''+str(source)+'''
EnvironmentFile=/etc/website-selection.env
Environment=TMPDIR=/var/lib/local-tools-portal/tmp
Environment=SQLITE_TMPDIR=/var/lib/local-tools-portal/tmp
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart='''+str(venv/'bin/python')+''' -m gunicorn --workers 2 --bind 127.0.0.1:8776 --timeout 90 --worker-tmp-dir /var/lib/local-tools-portal/tmp 'server:create_app()'
Restart=on-failure
UMask=0027
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths='''+str(root)+''' /var/lib/local-tools-portal/tmp
ProtectHome=true
[Install]
WantedBy=multi-user.target
''')
nginx=Path('/etc/nginx/conf.d/local-tools-portal.conf');original=nginx.read_text()
backup=base/'ops-backups/website-selection';backup.mkdir(parents=True,exist_ok=True);shutil.copy2(nginx,backup/'nginx-before.conf')
marker='    server_name orientgrow.com www.orientgrow.com;'
assert original.count(marker)==1
old='^(/tools(/|\\?|$)|/\\.well-known/acme-challenge/)'
assert original.count(old)==1
location='''
    # Unlisted authenticated product selection workspace.
    location = /selection { return 302 /selection/; }
    location ^~ /selection/ {
        client_max_body_size 65m;
        proxy_pass http://127.0.0.1:8776;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
    }
'''
updated=original.replace(marker,marker+location).replace(old,'^(/selection(/|\\?|$)|/tools(/|\\?|$)|/\\.well-known/acme-challenge/)')
try:
    run('systemctl','daemon-reload');run('systemctl','start','website-selection')
    for i in range(20):
        try:
            assert urllib.request.urlopen('http://127.0.0.1:8776/selection/health').status==200;break
        except Exception:
            if i==19:raise
            time.sleep(.5)
    nginx.write_text(updated);run('nginx','-t');run('systemctl','reload','nginx')
    assert urllib.request.urlopen('https://orientgrow.com/selection/login').status==200
    run('systemctl','enable','website-selection')
except Exception:
    nginx.write_text(original);run('nginx','-t');run('systemctl','reload','nginx');run('systemctl','stop','website-selection');raise
print('DEPLOYED https://orientgrow.com/selection/')
