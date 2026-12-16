"""Merge immutable SQLite snapshots. Never opens a production DB or calls upstream."""
import argparse,base64,collections,datetime,hashlib,hmac,json,pathlib,re,sqlite3,zlib
from cryptography.fernet import Fernet
from dotenv import dotenv_values
SOURCE='legacy-154.40.43.14-20260909'
MAIL_SETTINGS={'smtp_host','smtp_port','smtp_username','smtp_password_encrypted','smtp_from_email','smtp_from','smtp_from_name','smtp_tls','smtp_starttls','verification_code_ttl_seconds','verification_send_interval_seconds','verification_daily_limit','verification_max_attempts'}
def j(value):return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))
def digest(raw):return hashlib.sha256(raw).hexdigest()
def qi(name):return '"'+name.replace('"','""')+'"'
def connect(path):
 # Inputs are standalone SQLite backup-API snapshots, with no external WAL.
 # immutable prevents SQLite trying to create -shm on the read-only mount.
 db=sqlite3.connect('file:'+str(path)+'?mode=ro&immutable=1',uri=True);db.row_factory=sqlite3.Row;return db
def rows(db,table):return [dict(r) for r in db.execute('select * from '+qi(table))]
def tables(db):return [r[0] for r in db.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%'")]
def key(env,name):return env.get(name) or env.get('SECRET_KEY') or ''
def cipher(secret):return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))
def insert(db,table,row):
 names=list(row);db.execute('insert into '+qi(table)+' ('+','.join(qi(n) for n in names)+') values ('+','.join('?' for _ in names)+')',[row[n] for n in names])

def merge(old_path,new_path,old_env,new_env,output):
 assert not output.exists(),'Refusing to replace an existing rehearsal/result'
 old,new=connect(old_path),connect(new_path)
 odb={t:rows(old,t) for t in tables(old)};ndb={t:rows(new,t) for t in tables(new)}
 eold,enew=dotenv_values(old_env),dotenv_values(new_env)
 cold,cnew=cipher(key(eold,'ENCRYPTION_KEY')),cipher(key(enew,'ENCRYPTION_KEY'))
 out=sqlite3.connect(output);out.row_factory=sqlite3.Row;new.backup(out)
 out.execute('PRAGMA foreign_keys=OFF');out.execute('BEGIN IMMEDIATE')
 if 'legacy_usage_period_days' not in [r['name'] for r in out.execute('pragma table_info(redemption_codes)')]:out.execute('ALTER TABLE redemption_codes ADD COLUMN legacy_usage_period_days INTEGER')
 out.execute('CREATE TABLE legacy_migration_rows (source TEXT NOT NULL, table_name TEXT NOT NULL, old_id INTEGER NOT NULL, new_id INTEGER, disposition TEXT NOT NULL, original_zlib BLOB, original_sha256 TEXT NOT NULL, PRIMARY KEY(source,table_name,old_id))')
 out.execute('CREATE INDEX idx_legacy_migration_target ON legacy_migration_rows(table_name,new_id)')
 out.execute('CREATE TABLE legacy_migration_archives (source TEXT NOT NULL,table_name TEXT NOT NULL,rows_zlib BLOB NOT NULL,original_sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,PRIMARY KEY(source,table_name))')
 out.execute('CREATE TABLE legacy_migration_batches (source TEXT PRIMARY KEY, migrated_at TEXT NOT NULL, manifest_json TEXT NOT NULL)')
 maps={};merged={};archive_only=set();conflicts=[]
 for table,items in odb.items():
  assert table in ndb,table
  offset=max((r['id'] for r in ndb[table]),default=0)
  maps[table]={r['id']:r['id']+offset for r in items};merged[table]=set()
 # Natural identities are resolved first. Foreign keys are rewritten only after all maps exist.
 for table,fields in [('teams',('account_id','pool_type')),('accounts',('email',)),('agent_levels',('rank',)),('settings',('key',))]:
  lookup={tuple(str(r.get(k)).lower() if k=='email' else r.get(k) for k in fields):r for r in ndb[table]}
  for row in odb[table]:
   target=lookup.get(tuple(str(row.get(k)).lower() if k=='email' else row.get(k) for k in fields))
   if target:
    if table=='accounts':assert row['role']==target['role']=='super_admin','Unresolved account identity collision'
    if table=='agent_levels':assert all(row[k]==target[k] for k in ('rank','discount_bps','recharge_threshold','consumption_threshold','enabled')),'Conflicting rank rights'
    maps[table][row['id']]=target['id'];merged[table].add(row['id'])
   elif table=='settings' and row['key'] not in MAIL_SETTINGS:maps[table][row['id']]=None;archive_only.add((table,row['id']))
 for table,fields in [('team_accounts',('team_id','account_id')),('team_email_mappings',('team_id','email')),('team_seat_pools',('team_id','seat_type'))]:
  lookup={tuple(str(r[k]).lower() if k=='email' else r[k] for k in fields):r for r in ndb[table]}
  for row in odb[table]:
   values=tuple(maps['teams'][row[k]] if k=='team_id' else str(row[k]).lower() if k=='email' else row[k] for k in fields)
   if values in lookup:maps[table][row['id']]=lookup[values]['id'];merged[table].add(row['id'])
 def remap(table,value):
  if value is None:return None
  try:result=maps[table][int(value)]
  except (KeyError,ValueError,TypeError):raise RuntimeError('Unresolved reference '+table+' '+str(value))
  assert result is not None,'Reference to archived config'
  return str(result) if isinstance(value,str) else result
 def rewrite_idempotency(value):
  if not value:return value
  patterns=[(r'^recharge-card:(\d+)$',lambda m:'recharge-card:'+str(remap('recharge_cards',int(m[1])))),
   (r'^purchase:(\d+):(.*)$',lambda m:'purchase:'+str(remap('accounts',int(m[1])))+':'+m[2]),
   (r'^order:(\d+):commission:(\d+):(\d+)(.*)$',lambda m:'order:'+str(remap('agent_orders',int(m[1])))+':commission:'+str(remap('accounts',int(m[2])))+':'+str(remap('accounts',int(m[3])))+m[4]),
   (r'^order:(\d+):allocation:(\d+):(.*)$',lambda m:'order:'+str(remap('agent_orders',int(m[1])))+':allocation:'+str(remap('agent_code_allocations',int(m[2])))+':'+m[3]),
   (r'^order:(\d+):(.*)$',lambda m:'order:'+str(remap('agent_orders',int(m[1])))+':'+m[2])]
  for pattern,fn in patterns:
   found=re.fullmatch(pattern,value)
   if found:
    result=fn(found)
    if ':commission:' in result:result=re.sub(r':allocation:(\d+):',lambda x:':allocation:'+str(remap('agent_code_allocations',int(x[1])))+':',result)
    return result
  return value
 ref_tables={'agent_order':'agent_orders','recharge_card':'recharge_cards','agent':'accounts','agent_account':'accounts','agent_application':'agent_applications','agent_invite':'agent_invite_codes','agent_invite_code':'agent_invite_codes','agent_level':'agent_levels','agent_order_allocation':'agent_code_allocations','agent_price_policy':'agent_price_policies','agent_wallet':'agent_wallets','api_key':'api_keys','card_product':'card_products','recharge_card_batch':'recharge_card_batches','redemption_code':'redemption_codes','redemption_record':'redemption_records','team':'teams','setting':'settings','team_import_task':'team_import_tasks'}
 ref_tables.update({'admin_adjust':'accounts','super_admin':'accounts','admin_account':'accounts'})
 json_refs={'team_id':'teams','team_ids':'teams','replacement_team_id':'teams','product_id':'card_products','product_ids':'card_products','order_id':'agent_orders','order_item_id':'agent_order_items','allocation_id':'agent_code_allocations','redemption_code_id':'redemption_codes','agent_id':'accounts','agent_ids':'accounts','operator_id':'accounts','wallet_id':'agent_wallets','level_id':'agent_levels','policy_id':'agent_price_policies','price_policy_id':'agent_price_policies','invite_id':'agent_invite_codes','invite_code_id':'agent_invite_codes','application_id':'agent_applications','batch_id':'recharge_card_batches','api_key_id':'api_keys','old_key_id':'api_keys','owner_key_id':'api_keys','billing_parent_id':'accounts','root_agent_id':'accounts','record_id':'redemption_records','record_ids':'redemption_records','closed_record_ids':'redemption_records','evidence_log_id':'operation_logs'}
 unknown_json_refs=collections.Counter()
 def rewrite_json(value,table=None):
  if isinstance(value,list):return [rewrite_json(x,table) for x in value]
  if not isinstance(value,dict):return value
  result={}
  for k,v in value.items():
   target=json_refs.get(k)
   if target:
    def one(item):
     if isinstance(item,(int,str)) and str(item).isdigit() and int(item) in maps[target]:return remap(target,item)
     if isinstance(item,(int,str)) and str(item).isdigit() and int(item)!=0:
      unknown_json_refs[(k,target)]+=1
      return 'legacy:'+SOURCE+':'+target+':'+str(item)
     return item
    result[k]=[one(x) for x in v] if isinstance(v,list) else one(v)
   elif k=='id' and table=='product_snapshot':result[k]=remap('card_products',v)
   elif k=='result_id' and isinstance(v,str) and re.fullmatch(r'team:\d+',v):
    oldteam=int(v.split(':')[1]);result[k]='team:'+str(remap('teams',oldteam)) if oldteam in maps['teams'] else 'legacy:'+SOURCE+':'+v
   else:result[k]=rewrite_json(v,table)
  return result
 transformed={};reencrypted=collections.Counter()
 usage=next((int(r['value']) for r in odb['settings'] if r['key']=='auto_kick_usage_period_days'),30)
 for table,items in odb.items():
  destcols={r['name'] for r in out.execute('pragma table_info('+qi(table)+')')}
  fks=[dict(r) for r in old.execute('pragma foreign_key_list('+qi(table)+')')]
  transformed[table]={}
  allraw=j(items).encode();out.execute('INSERT INTO legacy_migration_archives VALUES (?,?,?,?,?)',(SOURCE,table,zlib.compress(allraw,9),digest(allraw),len(items)))
  for original in items:
   ident=original['id'];targetid=maps[table][ident]
   disposition='archived-setting' if (table,ident) in archive_only else 'merged-identity' if ident in merged[table] else 'inserted'
   raw=j(original).encode();out.execute('INSERT INTO legacy_migration_rows VALUES (?,?,?,?,?,?,?)',(SOURCE,table,ident,targetid,disposition,None,digest(raw)))
   if disposition!='inserted':continue
   row={k:v for k,v in original.items() if k in destcols};row['id']=targetid
   for fk in fks:
    if fk['to']=='id':row[fk['from']]=remap(fk['table'],row[fk['from']])
   for column,value in list(row.items()):
    if column.endswith('_encrypted') and value:
     plain=cold.decrypt(value.encode())
     if column=='request_payload_encrypted':plain=j(rewrite_json(json.loads(plain))).encode()
     row[column]=cnew.encrypt(plain).decode();assert cnew.decrypt(row[column].encode())==plain;reencrypted[table+'.'+column]+=1
    elif column.endswith('_json') and value:
     row[column]=j(rewrite_json(json.loads(value),'product_snapshot' if column=='product_snapshot_json' else None))
   if table in ('recharge_cards','agent_invite_codes'):
    plain=cold.decrypt(original['code_encrypted'].encode()).decode().strip()
    purpose='SESSION_SECRET_KEY' if table=='agent_invite_codes' else 'ENCRYPTION_KEY'
    assert hmac.new(key(eold,purpose).encode(),plain.encode(),hashlib.sha256).hexdigest()==original['code_hash']
    row['code_hash']=hmac.new(key(enew,purpose).encode(),plain.encode(),hashlib.sha256).hexdigest()
   if table=='settings' and row['key']=='smtp_password_encrypted' and row['value']:
    plain=cold.decrypt(row['value'].encode());row['value']=cnew.encrypt(plain).decode();assert cnew.decrypt(row['value'].encode())==plain;reencrypted['settings.smtp_password_encrypted']+=1
   if table=='redemption_codes':row['legacy_usage_period_days']=usage
   if table=='agent_orders' and row.get('request_fingerprint'):
    orderitems=[r for r in odb['agent_order_items'] if r['order_id']==ident]
    assert len(orderitems)==1,'Order fingerprint requires reviewed multi-item policy'
    item=orderitems[0];old_payload={'agent_id':original['agent_id'],'product_id':item['product_id'],'quantity':item['quantity']}
    assert digest(j(old_payload).encode())==original['request_fingerprint'],'Unknown original purchase fingerprint'
    payload=dict(old_payload,agent_id=maps['accounts'][original['agent_id']],product_id=maps['card_products'][item['product_id']]);row['request_fingerprint']=digest(j(payload).encode())
   if table in ('wallet_ledgers','agent_commission_ledgers'):row['idempotency_key']=rewrite_idempotency(row['idempotency_key'])
   if table in ('wallet_ledgers','agent_level_histories'):
    target=ref_tables.get(row.get('reference_type'))
    if target and str(row.get('reference_id','')).isdigit():row['reference_id']=remap(target,row['reference_id'])
   if table=='operation_logs':
    target='accounts' if row.get('target_type')=='agent_wallet' else ref_tables.get(row.get('target_type'));value=row.get('target_id')
    if target and str(value).isdigit() and int(value) in maps[target] and maps[target][int(value)] is not None:row['target_id']=remap(target,value)
    if row.get('actor_type') in ('admin','agent','account','super_admin') and str(row.get('actor_id')).isdigit() and int(row['actor_id']) in maps['accounts']:row['actor_id']=remap('accounts',row['actor_id'])
   try:insert(out,table,row)
   except sqlite3.IntegrityError as exc:raise RuntimeError('Insert conflict at '+table+' old_id='+str(ident)+': '+str(exc))
   transformed[table][targetid]=row
  print('merged '+table+' '+str(len(items)),flush=True)
 auth={'version':1,'sources':[{'source':SOURCE,'secret':key(eold,'ENCRYPTION_KEY'),'bindings':[{'id':maps['api_keys'][r['id']],'key_hash':r['key_hash']} for r in odb['api_keys']]}]}
 now=datetime.datetime.now(datetime.timezone.utc).astimezone(datetime.timezone(datetime.timedelta(hours=8))).replace(tzinfo=None).isoformat(sep=' ')
 authrow={'id':out.execute('select coalesce(max(id),0)+1 from settings').fetchone()[0],'key':'migration_api_key_hmac_v1','value':cnew.encrypt(j(auth).encode()).decode(),'description':'Imported API HMAC keys, encrypted and restricted to migrated key IDs','created_at':now,'updated_at':now}
 assert not out.execute('select 1 from settings where key=?',(authrow['key'],)).fetchone();insert(out,'settings',authrow)
 # Every existing target value must survive exactly, including JSON assets and financial entries.
 for table,items in ndb.items():
  for original in items:
   pk=[r['name'] for r in out.execute('pragma table_info('+qi(table)+')') if r['pk']]
   saved=dict(out.execute('select * from '+qi(table)+' where '+' AND '.join(qi(k)+' IS ?' for k in pk),[original[k] for k in pk]).fetchone())
   assert all(saved[k]==v for k,v in original.items()),'Existing target row changed: '+table
 for table,items in transformed.items():
  for ident,expected in items.items():
   saved=dict(out.execute('select * from '+qi(table)+' where id=?',(ident,)).fetchone())
   assert all(saved[k]==v for k,v in expected.items()),'Imported row changed'
 # Explicit user policy: all agents become direct platform agents at the same base rate.
 # Keep every original relation/grade in the source archive and add a grade-change history.
 baselevel=out.execute('select id,discount_bps from agent_levels where rank=0').fetchone();assert baselevel and baselevel['discount_bps']==10000
 agents=rows(out,'accounts');agents=[r for r in agents if r['role']=='agent'];changed_current=0
 for agent in agents:
  if agent['id'] in {r['id'] for r in ndb['accounts']}:
   raw=j(agent).encode();out.execute('INSERT INTO legacy_migration_rows VALUES (?,?,?,?,?,?,?)',('current-before-platform-policy','accounts',agent['id'],agent['id'],'user-requested-policy',zlib.compress(raw),digest(raw)));changed_current+=1
  out.execute('UPDATE accounts SET billing_parent_id=NULL,manual_level=0,current_level_rank=0,updated_at=? WHERE id=?',(now,agent['id']))
  referral=out.execute('select * from agent_referrals where agent_id=?',(agent['id'],)).fetchone()
  if referral:out.execute('UPDATE agent_referrals SET billing_parent_id=NULL,root_agent_id=agent_id,depth=1,updated_at=? WHERE agent_id=?',(now,agent['id']))
  else:
   newid=out.execute('select coalesce(max(id),0)+1 from agent_referrals').fetchone()[0]
   insert(out,'agent_referrals',{'id':newid,'agent_id':agent['id'],'billing_parent_id':None,'root_agent_id':agent['id'],'invite_code_id':None,'depth':1,'referral_code':'platform-'+agent['agent_uuid'],'status':agent['status'],'locked_at':now,'created_at':now,'updated_at':now})
  histid=out.execute('select coalesce(max(id),0)+1 from agent_level_histories').fetchone()[0]
  insert(out,'agent_level_histories',{'id':histid,'agent_id':agent['id'],'level_id':baselevel['id'],'previous_rank':agent['current_level_rank'],'new_rank':0,'source':'migration','reference_type':'system_migration','reference_id':SOURCE,'created_at':now})
 # Previously-issued agent invitations retain their owners and usage history, with a valid depth after flattening.
 out.execute("UPDATE agent_invite_codes SET depth=2,root_agent_id=agent_id,updated_at=? WHERE invite_type='agent' AND agent_id IS NOT NULL",(now,))
 markup=out.execute("select id from settings where key='agent_markup_disabled'").fetchone()
 if markup:out.execute("update settings set value='true',updated_at=? where id=?",(now,markup[0]))
 else:insert(out,'settings',dict(authrow,id=out.execute('select coalesce(max(id),0)+1 from settings').fetchone()[0],key='agent_markup_disabled',value='true',description='禁止代理加价：统一按平台基础价格销售'))
 assert out.execute("select count(*) from accounts where role='agent' and (billing_parent_id is not null or manual_level<>0 or current_level_rank<>0)").fetchone()[0]==0
 assert out.execute('select count(*) from agent_referrals where billing_parent_id is not null or depth<>1 or root_agent_id<>agent_id').fetchone()[0]==0
 assert not out.execute('PRAGMA foreign_key_check').fetchall(),'Merged FK violations'
 assert out.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
 report={'source':SOURCE,'old_counts':{t:len(v) for t,v in odb.items()},'new_before_counts':{t:len(v) for t,v in ndb.items()},'merged_counts':{t:out.execute('select count(*) from '+qi(t)).fetchone()[0] for t in odb},'deduplicated_counts':{t:len(v) for t,v in merged.items() if v},'archived_settings':len(archive_only),'all_original_rows_archived':sum(len(v) for v in odb.values()),'all_target_values_preserved_before_requested_policy':True,'platform_direct_agents':len(agents),'unified_discount_bps':10000,'markup_disabled':True,'current_policy_originals_archived':changed_current,'integrity':'ok','foreign_key_violations':0,'reencrypted':dict(reencrypted),'unresolved_json_reference_counts':{str(k):v for k,v in unknown_json_refs.items()}}
 out.execute('INSERT INTO legacy_migration_batches VALUES (?,?,?)',(SOURCE,now,j(report)));out.commit();out.execute('PRAGMA journal_mode=DELETE');out.close()
 output.with_suffix('.report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
 output.with_suffix('.maps.json').write_text(j(maps),encoding='utf-8')
 print(json.dumps(report,ensure_ascii=False))

if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('--old',type=pathlib.Path,required=True);p.add_argument('--new',type=pathlib.Path,required=True);p.add_argument('--output',type=pathlib.Path,required=True)
 a=p.parse_args();merge(a.old/'database.db',a.new/'database.db',a.old/'source.env',a.new/'source.env',a.output)
