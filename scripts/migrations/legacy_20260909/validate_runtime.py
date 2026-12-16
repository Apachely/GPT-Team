"""Exercise migrations and expiry calculation on a disconnected copy only."""
import asyncio,hashlib,json,logging,pathlib,sqlite3,sys,zlib
from datetime import datetime
logging.disable(logging.CRITICAL)
from sqlalchemy import select,text
from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker
from app.config import settings
import app.register.models
from app.models import RedemptionCode,RedemptionRecord,Team,Setting
from app.db_migrations import run_auto_migration
from app.services.warranty import warranty_service
from app.services.encryption import encryption_service
from app.services.settings import settings_service

path=pathlib.Path(sys.argv[1]);oracle=json.loads(pathlib.Path(sys.argv[2]).read_text())
settings.database_url='sqlite+aiosqlite:///'+str(path)
def columns(db):return {r[0]:[c[1] for c in db.execute('pragma table_info("'+r[0]+'")')] for r in db.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%'").fetchall()}
def table_hashes(schema):
 result={}
 with sqlite3.connect(path) as db:
  for table,cols in schema.items():
   digest=hashlib.sha256();count=0
   for row in db.execute('select '+','.join('"'+c+'"' for c in cols)+' from "'+table+'" order by '+','.join('"'+c+'"' for c in cols if c in ('id','source','table_name','old_id')) if any(c in ('id','source','table_name','old_id') for c in cols) else 'select * from "'+table+'" order by rowid'):
    digest.update(json.dumps(list(row),ensure_ascii=False,separators=(',',':'),default=lambda v:{'blob_sha256':hashlib.sha256(v).hexdigest()}).encode());count+=1
   result[table]=(count,digest.hexdigest())
 return result
with sqlite3.connect(path) as db:schema=columns(db)
before=table_hashes(schema)
run_auto_migration();run_auto_migration()
after=table_hashes(schema)
changed=[t for t in before if before[t]!=after[t]]
assert not changed,'Startup migration changed existing data in '+str(changed)
async def main():
 engine=create_async_engine('sqlite+aiosqlite:///'+str(path));Session=async_sessionmaker(engine,expire_on_commit=False)
 async with Session() as db:
  await db.execute(text('PRAGMA query_only=ON'))
  maps=(await db.execute(text("select old_id,new_id from legacy_migration_rows where table_name='redemption_codes'"))).all();mapping=dict(maps)
  expected={r['id']:r for r in oracle['codes']};mismatches=[]
  for old_id,new_id in mapping.items():
   code=await db.get(RedemptionCode,new_id)
   actual=await warranty_service._resolve_auto_kick_expiry_date(db,code,expiration_mode=oracle['mode'],usage_period_days=30)
   if (actual.isoformat() if actual else None)!=expected[old_id]['expiry']:mismatches.append(old_id)
  assert not mismatches,'Deadline mismatches old IDs '+str(mismatches[:20])
  active=(await db.scalars(select(RedemptionRecord).where(RedemptionRecord.status=='active'))).all()
  assert len(active)==oracle['active_count']
  for rec in active:
   team=await db.get(Team,rec.team_id);assert team and team.account_id==rec.account_id
  scan=await warranty_service.scan_expired_warranty_codes(db)
  smtp=await db.scalar(select(Setting.value).where(Setting.key=='smtp_password_encrypted'))
  if smtp:assert encryption_service.decrypt_token(smtp)
  # Verify every compressed source row survives byte for byte.
  archive_count=0
  with sqlite3.connect(path) as raw:
   for compressed,expected_hash in raw.execute('select original_zlib,original_sha256 from legacy_migration_rows where original_zlib is not null'):
    assert hashlib.sha256(zlib.decompress(compressed)).hexdigest()==expected_hash;archive_count+=1
   if raw.execute("select 1 from sqlite_master where name='legacy_migration_archives'").fetchone():
    for source,table,compressed,expected_hash,count in raw.execute('select source,table_name,rows_zlib,original_sha256,row_count from legacy_migration_archives'):
     original=zlib.decompress(compressed);assert hashlib.sha256(original).hexdigest()==expected_hash
     values=json.loads(original);assert len(values)==count
     hashes=dict(raw.execute('select old_id,original_sha256 from legacy_migration_rows where source=? and table_name=?',(source,table)))
     for value in values:assert hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()==hashes[value['id']]
     archive_count+=count
   assert raw.execute('pragma integrity_check').fetchone()[0]=='ok'
   assert not raw.execute('pragma foreign_key_check').fetchall()
  result={'passed':True,'startup_migrations_repeated':2,'all_before_values_preserved':True,'legacy_deadlines_matched':len(mapping),'active_bindings_verified':len(active),'archived_source_rows_verified':archive_count,'scan_success':scan.get('success'),'smtp_decryption':bool(smtp)}
  print(json.dumps(result));path.with_suffix('.runtime-validation.json').write_text(json.dumps(result,indent=2))
  await db.rollback()
 await engine.dispose()
asyncio.run(main())
