"""One bounded read-only upstream synchronization pass, run by a systemd timer."""
import argparse
import asyncio
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows uses msvcrt below
    fcntl = None
import json
import logging
import os
import signal
import sqlite3
from datetime import datetime
from pathlib import Path
from urllib.parse import quote,urlencode

from app.config import settings
from app.database import AsyncSessionLocal,close_db
from app.services.chatgpt import ChatGPTService
from app.services.encryption import encryption_service
from app.services.team_seat_snapshot import BEIJING,SnapshotError,build_snapshot,decode,integer,persist,timestamp
from app.utils.team_identity import is_usable_account_id


def _try_lock(lock) -> bool:
    """Acquire the per-database lock without a platform-specific import failure."""
    if fcntl is not None:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
    import msvcrt
    lock.seek(0, os.SEEK_END)
    if lock.tell() == 0:
        lock.write(b"\0")
        lock.flush()
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def _unlock(lock) -> None:
    if fcntl is not None:
        fcntl.flock(lock, fcntl.LOCK_UN)
        return
    import msvcrt
    try:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass

class ReadOnlyProvider(ChatGPTService):
    MAX_RETRIES=1
    async def _create_session(self,db_session):
        session=await super()._create_session(db_session)
        session.verify=True
        session.timeout=15
        return session
    async def _make_request(self,method,url,headers,json_data=None,db_session=None,identifier='default'):
        if method!='GET' or not url.startswith(self.BASE_URL+'/'):raise SnapshotError('UNEXPECTED_REQUEST')
        return await super()._make_request(method,url,headers,json_data,db_session,identifier)
    async def paged_items(self,path,headers,session,identity):
        rows=[];expected=None;offset=0
        while True:
            result=await self._make_request('GET',self.BASE_URL+path+'?'+urlencode({'limit':50,'offset':offset}),dict(headers),db_session=session,identifier=identity)
            if not result.get('success'):raise SnapshotError('MEMBERS_HTTP_'+str(result.get('status_code') or 0))
            data=result.get('data') or {};items=data.get('items')
            if not isinstance(items,list):raise SnapshotError('MEMBER_PAGE_INVALID')
            total=integer(data.get('total'))
            if expected is None:expected=total
            if total!=expected:raise SnapshotError('MEMBERS_CHANGED_DURING_SYNC')
            rows.extend(items)
            if len(rows)==total:return rows
            if not items or len(rows)>total or len(rows)>2000:raise SnapshotError('MEMBER_PAGE_INCOMPLETE')
            offset+=len(items)

def database_path():
    prefix='sqlite+aiosqlite:///'
    if not settings.database_url.startswith(prefix):raise SnapshotError('SQLITE_REQUIRED')
    return Path(settings.database_url[len(prefix):]).resolve()

async def one_team(row,db_path,dry_run=False):
    started=datetime.now(BEIJING)
    provider=ReadOnlyProvider();snapshot=None;error=None;state='failed'
    try:
        if not is_usable_account_id(row.get('account_id')):
            error = 'INVALID_ACCOUNT_ID'
            state = 'invalid_identity'
            if dry_run:
                return {'id':row['id'],'status':state,'error_code':error,
                        'snapshot':None,'upstream_methods':[],'production_written':False}
            db=sqlite3.connect(db_path,timeout=10);db.row_factory=sqlite3.Row
            try:
                return {'id':row['id'],'status':persist(db,row,started,error_code=error,status=state),'error_code':error}
            finally:
                db.close()
        token=encryption_service._fernet.decrypt(row['access_token_encrypted'].encode()).decode()
        identity='seat-sync-'+str(row['id'])
        async with AsyncSessionLocal() as session:
            if not dry_run:
                from app.models import Team
                from app.services.team import team_service
                team=await session.get(Team,row['id'])
                if team is None:raise SnapshotError('WORKSPACE_NOT_FOUND')
                token=await team_service.ensure_access_token(team,session)
                await session.commit()
                if not token:raise SnapshotError('CREDENTIAL_REFRESH_FAILED')
                row=dict(row,access_token_encrypted=team.access_token_encrypted,account_id=team.account_id)
            account_result=await provider.get_account_info(token,session,identifier=identity)
            if not dry_run and account_result.get('status_code')==401:
                token=await team_service.ensure_access_token(team,session,force_refresh=True)
                await session.commit()
                if not token:raise SnapshotError('CREDENTIAL_REFRESH_FAILED')
                row=dict(row,access_token_encrypted=team.access_token_encrypted)
                account_result=await provider.get_account_info(token,session,identifier=identity)
            if not account_result.get('success'):raise SnapshotError('ACCOUNT_HTTP_'+str(account_result.get('status_code') or 0))
            account=next((r for r in account_result.get('accounts',[]) if r.get('account_id')==row['account_id']),None)
            if account is None:raise SnapshotError('WORKSPACE_NOT_FOUND')
            headers={'Authorization':'Bearer '+token,'chatgpt-account-id':row['account_id']}
            counts_result=await provider._make_request('GET',provider.BASE_URL+'/accounts/'+quote(row['account_id'],safe='')+'/users/seat_type_counts',dict(headers),db_session=session,identifier=identity)
            if not counts_result.get('success'):raise SnapshotError('SEATS_HTTP_'+str(counts_result.get('status_code') or 0))
            subscription_result=await provider._make_request('GET',provider.BASE_URL+'/subscriptions?'+urlencode({'account_id':row['account_id']}),dict(headers),db_session=session,identifier=identity)
            if not subscription_result.get('success'):raise SnapshotError('SEATS_HTTP_'+str(subscription_result.get('status_code') or 0))
            account_path='/accounts/'+quote(row['account_id'],safe='')
            members=await provider.paged_items(account_path+'/users',headers,session,identity)
            invites=await provider.paged_items(account_path+'/invites',headers,session,identity)
            after=await provider._make_request('GET',provider.BASE_URL+account_path+'/users/seat_type_counts',dict(headers),db_session=session,identifier=identity)
            if not after.get('success'):raise SnapshotError('SEATS_HTTP_'+str(after.get('status_code') or 0))
            snapshot=build_snapshot(counts_result.get('data') or {},subscription_result.get('data') or {},account,
                                    members=members,invites=invites,counts_after=after.get('data') or {})
    except asyncio.CancelledError:raise
    except Exception as exc:
        error=str(exc) if isinstance(exc,SnapshotError) else type(exc).__name__
        if '429' in error:state='throttled'
    finally:await provider.close()
    if dry_run:
        return {'id':row['id'],'status':'synced' if snapshot else state,'error_code':error,
                'snapshot':snapshot,'upstream_methods':['GET'],'production_written':False}
    db=sqlite3.connect(db_path,timeout=10);db.row_factory=sqlite3.Row
    try:outcome=persist(db,row,started,snapshot,error,state)
    finally:db.close()
    return {'id':row['id'],'status':outcome,'error_code':error}

async def run(args):
    if settings.timezone!='Asia/Shanghai':raise SnapshotError('DATABASE_TIMEZONE_NOT_BEIJING')
    path=database_path()
    # Keep the lock beside the protected database for both modes.  A shared
    # world-writable /tmp path could be replaced by another local user between
    # creation and flock; the database directory is already restricted by the
    # deployment's umask and gives each instance its own lock namespace.
    lock=(path.parent/'.team-seat-sync-dry.lock' if args.dry_run else path.parent/'.team-seat-sync.lock').open('a+b')
    result_path=path.parent/'.team-seat-sync-result.json'
    requested=datetime.now(BEIJING)
    try:
        while True:
            if _try_lock(lock):
                break
            else:
                if not getattr(args,'ensure',False):return {'skipped':'already_running'}
                await asyncio.sleep(0.5)
        if getattr(args,'ensure',False) and result_path.exists():
            previous=decode(result_path.read_text())
            completed=timestamp(previous.get('checked_at'))
            started=timestamp(previous.get('started_at'))
            # Join a pass that completed while we waited, or reuse a just-started
            # minute's result. Multiple tabs do not multiply upstream traffic.
            if completed and (completed>=requested or started and (requested-started).total_seconds()<50):
                return previous
        started_at=datetime.now(BEIJING).isoformat()
        db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
        rows=[dict(row) for row in db.execute(
            "SELECT * FROM teams WHERE pool_type='normal' AND "
            "coalesce(identity_status,'valid') <> 'invalid' AND "
            "status IN ('active','full','expired','error','delinquent') "
            "ORDER BY coalesce(remote_seat_synced_at,''),id"
        )]
        db.close()
        if args.team_id is not None:rows=[row for row in rows if row['id']==args.team_id]
        if not args.dry_run:
            now = datetime.now(BEIJING)
            rows=[row for row in rows if not (
                timestamp((decode(row['remote_seat_capacity']).get('_sync') or {}).get('next_attempt_at'))
                or datetime.min.replace(tzinfo=BEIJING)
            ) > now]
        semaphore=asyncio.Semaphore(2)
        async def guarded(row):
            async with semaphore:
                started=datetime.now(BEIJING)
                try:return await asyncio.wait_for(one_team(row,path,args.dry_run),timeout=40)
                except asyncio.TimeoutError:
                    if not args.dry_run:
                        db=sqlite3.connect(path,timeout=10);db.row_factory=sqlite3.Row
                        try:persist(db,row,started,error_code='TIMEOUT')
                        finally:db.close()
                    return {'id':row['id'],'status':'timeout'}
        tasks=[asyncio.create_task(guarded(row)) for row in rows]
        if tasks:
            _,pending=await asyncio.wait(tasks,timeout=55)
            for task in pending:task.cancel()
        values=await asyncio.gather(*tasks,return_exceptions=True)
        results=[]
        for row,value in zip(rows,values):
            if isinstance(value,BaseException):
                error='TIMEOUT' if isinstance(value,asyncio.CancelledError) else 'SYNC_FAILED'
                if not args.dry_run:
                    db=sqlite3.connect(path,timeout=10);db.row_factory=sqlite3.Row
                    try:persist(db,row,timestamp(started_at),error_code=error)
                    finally:db.close()
                value={'id':row['id'],'status':'failed','error_code':error}
            results.append(value)
        outcome={'started_at':started_at,'checked_at':datetime.now(BEIJING).isoformat(),'total':len(rows),'results':results,'dry_run':args.dry_run,'tls_verification':True}
        if not args.dry_run and args.team_id is None:
            temporary=result_path.with_suffix('.tmp')
            temporary.write_text(json.dumps(outcome))
            temporary.replace(result_path)
        return outcome
    finally:
        _unlock(lock)
        lock.close()
        await close_db()

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--team-id',type=int);parser.add_argument('--dry-run',action='store_true');parser.add_argument('--ensure',action='store_true')
    args=parser.parse_args();os.umask(0o077)
    # Provider errors can contain upstream content. Emit only our bounded structured outcomes.
    logging.disable(logging.CRITICAL)
    if hasattr(signal, 'SIGALRM'):
        signal.signal(signal.SIGALRM,lambda *_:os._exit(124));signal.alarm(120 if args.ensure else 110)
    result=asyncio.run(run(args))
    if hasattr(signal, 'SIGALRM'):signal.alarm(0)
    print(json.dumps(result,ensure_ascii=False),flush=True)

if __name__=='__main__':main()
