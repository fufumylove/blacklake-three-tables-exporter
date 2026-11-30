"""Durable, single-builder maintenance of disposable report read models.

Called by an independent scheduled process, never the web request path. Status
is not source authority: requests still authenticate the index and recheck CAS.
Each scheduled pass authenticates both artifacts against the current binding;
persistent status controls retry timing only, never index trust.
"""
from __future__ import annotations
from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import shutil
import stat
import time
import uuid

from .report_read_model import ReadModelStore, _binding, _json, _modules, _same_sources

STATUS_VERSION = 'report-read-model-maintenance-v1'
BACKOFF_INITIAL_SECONDS = 60
BACKOFF_MAX_SECONDS = 60 * 60
BUILD_BUDGET_SECONDS = 8 * 60
MIN_FREE_BYTES = 512 * 1024 * 1024
MAX_STATUS_BYTES = 64 * 1024
_STATUS_PURPOSE = b'local-tools-portal:report-read-model-maintenance:v1'


class ReadModelMaintenanceError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class MaintenanceStore:
    def __init__(self, state_dir, *, secret=None):
        self.state_dir = Path(state_dir)
        secret = os.environ.get('PORTAL_SECRET_KEY', '') if secret is None else secret
        if not secret:
            raise ReadModelMaintenanceError('explicit_signing_key_required')
        self.secret = secret
        self.key = hmac.new(secret.encode(), _STATUS_PURPOSE, hashlib.sha256).digest()

    @contextmanager
    def directory(self, *, create=False):
        handles=[]
        try:
            root=self.state_dir.resolve(strict=True)
            if not root.is_dir() or root.stat().st_uid != os.geteuid():
                raise ReadModelMaintenanceError('run_as_mirror_state_owner')
            flags=os.O_RDONLY|getattr(os,'O_DIRECTORY',0)|getattr(os,'O_NOFOLLOW',0)
            fd=os.open(root,flags);handles.append(fd)
            # The lease is outside the index format directory, so a format
            # rollout cannot start two builders through different namespaces.
            for part in ('ai_report_read_model','maintenance'):
                if create:
                    try:os.mkdir(part,0o700,dir_fd=fd)
                    except FileExistsError:pass
                fd=os.open(part,flags,dir_fd=fd);handles.append(fd)
                info=os.fstat(fd)
                if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)&0o077:
                    raise ReadModelMaintenanceError('maintenance_directory_unsafe')
            yield fd
        finally:
            for fd in reversed(handles):os.close(fd)

    @contextmanager
    def lease(self):
        with self.directory(create=True) as directory:
            fd=os.open('build.lock',os.O_RDWR|os.O_CREAT|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_CLOEXEC',0),0o600,dir_fd=directory)
            try:
                info=os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or stat.S_IMODE(info.st_mode)&0o077:
                    raise ReadModelMaintenanceError('maintenance_lock_unsafe')
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError as exc:raise ReadModelMaintenanceError('report_read_model_busy') from exc
                try:yield
                finally:fcntl.flock(fd,fcntl.LOCK_UN)
            finally:os.close(fd)

    def read(self):
        try:
            with self.directory() as directory:
                fd=os.open('status.json',os.O_RDONLY|getattr(os,'O_NOFOLLOW',0),dir_fd=directory)
                with os.fdopen(fd,'rb') as handle:
                    info=os.fstat(handle.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink>1 or stat.S_IMODE(info.st_mode)&0o077 or not 1<=info.st_size<=MAX_STATUS_BYTES:
                        return {}
                    raw=handle.read(MAX_STATUS_BYTES+1)
            envelope=json.loads(raw)
            payload=envelope['payload']
            if (len(raw)!=info.st_size or payload.get('version')!=STATUS_VERSION
                    or not hmac.compare_digest(envelope['signature'],hmac.new(self.key,_json(payload),hashlib.sha256).hexdigest())):
                return {}
            return payload
        except (OSError,ValueError,TypeError,KeyError,AttributeError):
            return {}

    def write(self, payload):
        payload={**payload,'version':STATUS_VERSION}
        raw=_json({'payload':payload,'signature':hmac.new(self.key,_json(payload),hashlib.sha256).hexdigest()})
        if len(raw)>MAX_STATUS_BYTES:
            raise ReadModelMaintenanceError('maintenance_status_too_large')
        with self.directory(create=True) as directory:
            name=f'.status.{uuid.uuid4().hex}.tmp'
            try:
                fd=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600,dir_fd=directory)
                with os.fdopen(fd,'wb') as handle:
                    handle.write(raw);handle.flush();os.fsync(handle.fileno())
                os.replace(name,'status.json',src_dir_fd=directory,dst_dir_fd=directory)
                os.fsync(directory)
            finally:
                try:os.unlink(name,dir_fd=directory)
                except FileNotFoundError:pass


def _artifact_fingerprint(store):
    """Read only protected file metadata; never used as a source/CAS proof."""
    try:
        with store.directory() as directory:
            fd=os.open(store.name,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0),dir_fd=directory)
            try:info=os.fstat(fd)
            finally:os.close(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink>1 or stat.S_IMODE(info.st_mode)&0o077:
            return None
        return {name:getattr(info,name) for name in ('st_dev','st_ino','st_size','st_mtime_ns','st_ctime_ns')}
    except OSError:return None


def _verified_fingerprint(store, binding):
    before=_artifact_fingerprint(store)
    if before is None:return None
    db=store.load(binding,{})
    if db is None:return None
    try:
        # Full signed contents and SQLite schema were verified by load. A
        # concurrent atomic replacement cannot inherit the previous proof.
        after=_artifact_fingerprint(store)
        return after if after==before else None
    finally:db.close()


def _clock_value(value, default=0.0):
    return float(value) if type(value) in (int,float) and 0<=value<1e12 else default


def _error_code(exc):
    if isinstance(exc,ReadModelMaintenanceError):return exc.code
    if isinstance(exc,TimeoutError):return 'report_read_model_build_timeout'
    # Never persist SQL, business records, absolute paths, or exception text.
    return 'report_read_model_build_failed'


def _maintain_locked(store, *, roles, force=False, reader=None, now=None):
    from .access import AuthorizedCatalogReader
    from .report_read_model import _build_report_read_model
    began=time.monotonic();deadline=began+BUILD_BUDGET_SECONDS
    timestamp=time.time() if now is None else now
    status=store.read();states=status.get('roles',{})
    if not isinstance(states,dict):states={}
    outcomes=[]
    for administrator in roles:
        role='admin' if administrator else 'standard'
        authorized=AuthorizedCatalogReader(store.state_dir,administrator=administrator,reader=reader)
        try:
            modules=_modules(authorized);binding=_binding(authorized,modules)
        except MemoryError:
            raise
        except Exception as exc:
            states[role]={'state':'unavailable','updated_at':timestamp,'last_error_code':_error_code(exc)}
            outcomes.append({'role':role,'action':'unavailable','code':_error_code(exc)})
            if force:
                store.write({'roles':states,'updated_at':timestamp})
                raise
            continue
        target=hashlib.sha256(_json(binding)).hexdigest()
        previous=states.get(role,{})
        if not isinstance(previous,dict) or previous.get('binding')!=target:previous={}
        next_retry=_clock_value(previous.get('next_retry_at'))
        # Clamp durable retry state to a finite window even after clock shifts.
        if not force and timestamp<next_retry<=timestamp+BACKOFF_MAX_SECONDS:
            outcomes.append({'role':role,'action':'backoff','retry_at':next_retry})
            continue
        index=ReadModelStore(store.state_dir,policy=authorized.policy_fingerprint,secret=store.secret)
        # A status record never proves current contents. Even an unchanged
        # file is fully authenticated on every scheduled pass.
        current=None if force else _verified_fingerprint(index,binding)
        if current is not None:
            try:
                _same_sources(authorized,binding)
            except MemoryError:
                raise
            except Exception as exc:
                # Authentication belongs to the binding observed before the
                # read. A concurrent mirror publication invalidates readiness;
                # the next timer pass observes the new binding and retries.
                states[role]={'state':'unavailable','binding':target,'updated_at':timestamp,
                              'last_error_code':_error_code(exc)}
                outcomes.append({'role':role,'action':'unavailable','code':_error_code(exc)})
                continue
            states[role]={'state':'ready','binding':target,'artifact':current,'verified_at':timestamp,
                          'updated_at':timestamp,'failures':0,'next_retry_at':0}
            outcomes.append({'role':role,'action':'current'})
            continue
        failures=max(0,min(int(previous.get('failures',0)) if type(previous.get('failures')) is int else 0,20))+1
        delay=min(BACKOFF_MAX_SECONDS,BACKOFF_INITIAL_SECONDS*2**min(failures-1,6))
        entry={'state':'building','binding':target,'started_at':timestamp,'updated_at':timestamp,
               'failures':failures,'next_retry_at':timestamp+delay}
        states[role]=entry
        store.write({'roles':states,'updated_at':timestamp})
        try:
            if time.monotonic()>=deadline:raise TimeoutError()
            if shutil.disk_usage(store.state_dir).free<MIN_FREE_BYTES:
                raise ReadModelMaintenanceError('insufficient_cache_disk_space')
            metrics=_build_report_read_model(store.state_dir,administrator=administrator,secret=store.secret,
                                             reader=reader,deadline=deadline)
            _same_sources(authorized,binding)
            current=_verified_fingerprint(index,binding)
            if current is None:raise ReadModelMaintenanceError('report_read_model_readback_failed')
            _same_sources(authorized,binding)
            completed=time.time() if now is None else timestamp
            states[role]={'state':'ready','binding':target,'artifact':current,'verified_at':completed,
                          'updated_at':completed,'failures':0,'next_retry_at':0}
            outcomes.append({'role':role,'action':'rebuilt','metrics':metrics})
        except MemoryError:
            raise
        except Exception as exc:
            entry.update(state='failed',last_error_code=_error_code(exc))
            outcomes.append({'role':role,'action':'failed','code':_error_code(exc),'retry_at':entry['next_retry_at']})
            if force:
                store.write({'roles':states,'updated_at':timestamp})
                raise
    store.write({'roles':states,'updated_at':timestamp})
    return {'outcomes':outcomes,'seconds':round(time.monotonic()-began,3),
            'ok':all(item['action'] not in {'failed','unavailable'} for item in outcomes)}


def maintain_report_read_models(state_dir, *, secret=None, now=None, reader=None):
    """One scheduled pass; bounded status/backoff persists across process exits."""
    store=MaintenanceStore(state_dir,secret=secret)
    try:
        with store.lease():
            return _maintain_locked(store,roles=(True,False),now=now,reader=reader)
    except ReadModelMaintenanceError as exc:
        if exc.code=='report_read_model_busy':
            return {'ok':True,'outcomes':[{'action':'busy'}]}
        raise


def build_report_read_model_exclusive(state_dir, *, administrator=False, secret=None, reader=None):
    """Explicit/manual builds share exactly the scheduled builder's lease."""
    store=MaintenanceStore(state_dir,secret=secret)
    with store.lease():
        result=_maintain_locked(store,roles=(administrator,),force=True,reader=reader)
        outcome=result['outcomes'][0]
        if outcome['action']!='rebuilt':
            raise ReadModelMaintenanceError(outcome.get('code','report_read_model_build_failed'))
        return outcome['metrics']


def inspect_report_read_model_maintenance(state_dir, *, secret=None):
    """Observe authenticated maintenance status without creating any files."""
    return MaintenanceStore(state_dir,secret=secret).read()
