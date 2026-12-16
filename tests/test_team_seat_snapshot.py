import copy
import json
import sqlite3
import unittest
from datetime import datetime,timedelta
from app.services.team_seat_snapshot import BEIJING,SnapshotError,build_snapshot,persist

class SeatSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.counts={'maximum_seats':1000,'seat_type_counts':{'default':1,'prolite':47}}
        self.subscription={'seats_entitled':99,'seat_capacity':[{'type':'default','paid':2,'available':1},{'type':'prolite','paid':97,'available':50}]}
        self.account={'expires_at':'2030-09-08T14:51:23Z'}
        self.members=[{'id':'owner','email':'owner@example.com','seat_type':'default'}]+[{'id':str(i),'email':f'm{i}@example.com','seat_type':'prolite'} for i in range(47)]
        self.invites=[]
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        self.db.executescript('''CREATE TABLE teams(id INTEGER PRIMARY KEY,account_id TEXT,access_token_encrypted TEXT,status TEXT,remote_seat_capacity TEXT,remote_seat_synced_at TEXT,remote_maximum_seats INTEGER,remote_seats_entitled INTEGER,remote_seat_type_counts TEXT,max_members INTEGER,current_members INTEGER,seat_source TEXT,expires_at TEXT,reserved_members INTEGER);
            CREATE TABLE team_seat_pools(id INTEGER PRIMARY KEY,team_id INTEGER,seat_type TEXT,manual_limit INTEGER,remote_member_count INTEGER,reserved_count INTEGER,enabled INTEGER,limit_source TEXT,updated_at TEXT);
            CREATE TABLE protected_orders(id INTEGER,amount INTEGER);
            INSERT INTO protected_orders VALUES(1,12345);
            INSERT INTO teams VALUES(1,'workspace','credential','active','{}',NULL,500,2,'{}',2,1,'official','2030-01-01',1);
            INSERT INTO team_seat_pools VALUES(1,1,'premium',20,2,3,1,'manual',NULL);''')
        self.db.executescript("""
            ALTER TABLE teams ADD COLUMN identity_status TEXT NOT NULL DEFAULT 'valid';
            ALTER TABLE teams ADD COLUMN identity_error TEXT;
            ALTER TABLE teams ADD COLUMN identity_checked_at TEXT;
        """)
        self.row=dict(self.db.execute('SELECT * FROM teams').fetchone());self.started=datetime.now(BEIJING)
    def tearDown(self):self.db.close()
    def snapshot(self):return build_snapshot(self.counts,self.subscription,self.account,members=self.members,invites=self.invites)
    def test_provider_maximum_is_not_current_paid_capacity(self):
        data=self.snapshot();self.assertEqual(data['maximum'],1000);self.assertEqual(data['capacity']['prolite']['paid'],97)
        self.assertEqual(data['expires_at'],'2030-09-08 22:51:23')
    def test_zero_is_known_but_missing_boolean_and_inconsistent_counts_fail(self):
        self.subscription['seat_capacity'][1].update(paid=0,available=0)
        self.assertEqual(self.snapshot()['capacity']['prolite']['paid'],0)
        for value in (None,True,-1,'oops'):
            bad=copy.deepcopy(self.counts);bad['maximum_seats']=value
            with self.assertRaises(SnapshotError):build_snapshot(bad,self.subscription,self.account,members=self.members,invites=self.invites)
        self.subscription['seat_capacity'][0]['available']=3
        with self.assertRaises(SnapshotError):self.snapshot()
    def test_timezone_must_be_explicit_on_remote_dates(self):
        self.account['expires_at']='2030-09-08T23:30:00-04:00'
        self.assertEqual(self.snapshot()['expires_at'],'2030-09-09 11:30:00')
        self.account['expires_at']='2030-09-08T14:51:23'
        with self.assertRaises(SnapshotError):self.snapshot()

    def test_billing_period_is_not_entitlement_expiry_and_persists_separately(self):
        self.subscription['active_until'] = '2030-09-08T08:51:23Z'
        snapshot = self.snapshot()
        self.assertEqual(snapshot['billing']['period_ends_at'], '2030-09-08 16:51:23')
        self.assertEqual(snapshot['expires_at'], '2030-09-08 22:51:23')
        persist(self.db, self.row, self.started, snapshot)
        row = self.db.execute('SELECT * FROM teams').fetchone()
        billing = json.loads(row['remote_seat_capacity'])['_billing']
        self.assertEqual(billing['source'], 'subscription.active_until')
        self.assertEqual(billing['period_ends_at'], '2030-09-08 16:51:23')
        self.assertEqual(row['expires_at'], '2030-09-08 22:51:23')

    def test_missing_or_naive_billing_date_never_falls_back_to_entitlement(self):
        self.assertIsNone(self.snapshot()['billing']['period_ends_at'])
        self.account['renews_at'] = '2030-09-08T08:51:23Z'
        self.assertEqual(self.snapshot()['billing']['period_ends_at'], '2030-09-08 16:51:23')
        self.subscription['active_until'] = '2030-09-08T08:51:23'
        self.assertEqual(self.snapshot()['billing']['period_ends_at'], '2030-09-08 16:51:23')
        self.account.pop('renews_at')
        self.assertIsNone(self.snapshot()['billing']['period_ends_at'])
        self.assertEqual(self.snapshot()['billing']['error'], 'BILLING_TIMEZONE_UNKNOWN')
    def test_success_updates_snapshot_but_preserves_manual_policy_reservations_and_orders(self):
        self.assertEqual(persist(self.db,self.row,self.started,self.snapshot()),'synced')
        pool=self.db.execute('SELECT * FROM team_seat_pools').fetchone()
        self.assertEqual(pool['manual_limit'],20);self.assertEqual(pool['remote_member_count'],47);self.assertEqual(pool['reserved_count'],3)
        self.assertEqual(self.db.execute('SELECT amount FROM protected_orders').fetchone()[0],12345)
        row=self.db.execute('SELECT * FROM teams').fetchone()
        self.assertEqual(row['expires_at'],'2030-09-08 22:51:23');self.assertEqual(row['reserved_members'],1)
    def test_failure_keeps_previous_snapshot_and_success_timestamp(self):
        persist(self.db,self.row,self.started,self.snapshot())
        original=dict(self.db.execute('SELECT * FROM teams').fetchone())
        persist(self.db,self.row,datetime.now(BEIJING)+timedelta(seconds=1),error_code='SEATS_HTTP_429',status='throttled')
        current=dict(self.db.execute('SELECT * FROM teams').fetchone())
        for key in ('remote_seat_synced_at','expires_at','remote_seat_type_counts','remote_maximum_seats'):self.assertEqual(current[key],original[key])
        cap=json.loads(current['remote_seat_capacity']);self.assertEqual(cap['prolite']['available'],50);self.assertEqual(cap['_sync']['status'],'throttled')
    def test_stale_result_cannot_overwrite_new_credential_or_newer_snapshot(self):
        self.db.execute("UPDATE teams SET access_token_encrypted='changed'");self.db.commit()
        self.assertEqual(persist(self.db,self.row,self.started,self.snapshot()),'superseded')
        self.db.execute("UPDATE teams SET access_token_encrypted='credential',remote_seat_synced_at=?",((self.started+timedelta(seconds=5)).replace(tzinfo=None).isoformat(),));self.db.commit()
        self.assertEqual(persist(self.db,self.row,self.started,self.snapshot()),'superseded')

    def test_pending_invites_count_once_and_joined_duplicates_are_excluded(self):
        self.invites=[{'email_address':'new@example.com','status':2,'seat_type':'prolite'},
                      {'email':'NEW@example.com','status':'pending','seat_type':'prolite'},
                      {'email':'m0@example.com','status':2,'seat_type':'prolite'},
                      {'email':'closed@example.com','status':2,'state':'accepted','seat_type':'prolite'}]
        value=self.snapshot();premium=value['capacity']['prolite']
        self.assertEqual((premium['joined'],premium['pending_invites'],premium['occupied']),(47,1,48))
        self.assertEqual(premium['available'],50);self.assertEqual(premium['operational_available'],49)
        persist(self.db,self.row,self.started,value)
        self.assertEqual(self.db.execute('SELECT remote_member_count FROM team_seat_pools').fetchone()[0],48)

    def test_moving_member_count_does_not_produce_mixed_snapshot(self):
        after=copy.deepcopy(self.counts);after['seat_type_counts']['prolite']=48
        with self.assertRaises(SnapshotError):
            build_snapshot(self.counts,self.subscription,self.account,members=self.members,invites=[],counts_after=after)

    def test_duplicate_member_pages_are_deduplicated_but_missing_members_fail(self):
        self.members.append(dict(self.members[0]))
        self.assertEqual(self.snapshot()['capacity']['default']['joined'],1)
        self.members=self.members[1:-1]
        with self.assertRaises(SnapshotError):self.snapshot()

    def test_conflicting_pending_seat_types_fail_closed(self):
        self.invites=[{'email':'new@example.com','status':2,'seat_type':'default'}, {'email':'new@example.com','status':2,'seat_type':'prolite'}]
        with self.assertRaises(SnapshotError):self.snapshot()

    def test_omitted_default_type_is_checked_against_provider_counters(self):
        self.members[0].pop('seat_type')
        self.assertEqual(self.snapshot()['capacity']['default']['joined'],1)
        self.members[1].pop('seat_type')
        with self.assertRaises(SnapshotError):self.snapshot()

class PaginationTests(unittest.IsolatedAsyncioTestCase):
    async def test_placeholder_workspace_is_persisted_without_upstream_calls(self):
        from contextlib import closing
        from pathlib import Path
        import tempfile
        from unittest.mock import AsyncMock, patch
        from app.services.team_live_sync import ReadOnlyProvider, one_team
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.db"
            fixture = SeatSnapshotTests()
            fixture.setUp()
            try:
                with closing(sqlite3.connect(path)) as db:
                    db.executescript("\n".join(fixture.db.iterdump()))
                    db.execute("UPDATE teams SET account_id='default'")
                    db.commit()
                row = dict(fixture.row, account_id="default")
            finally:
                fixture.tearDown()
            with patch.object(ReadOnlyProvider, "_make_request", new_callable=AsyncMock) as request:
                dry = await one_team(row, path, dry_run=True)
                self.assertEqual(dry["status"], "invalid_identity")
                self.assertEqual(dry["upstream_methods"], [])
                result = await one_team(row, path)
                self.assertEqual(result["status"], "invalid_identity")
                request.assert_not_awaited()
            with closing(sqlite3.connect(path)) as db:
                saved = db.execute("SELECT identity_status,identity_error,current_members FROM teams").fetchone()
                self.assertEqual(saved, ("invalid", "INVALID_ACCOUNT_ID", 1))
                self.assertEqual(db.execute("SELECT amount FROM protected_orders").fetchone()[0], 12345)

    async def test_second_member_page_is_read(self):
        from unittest.mock import AsyncMock
        from app.services.team_live_sync import ReadOnlyProvider
        provider=ReadOnlyProvider()
        provider._make_request=AsyncMock(side_effect=[{'success':True,'data':{'items':[{'id':i} for i in range(50)],'total':60}},
                                                       {'success':True,'data':{'items':[{'id':i} for i in range(50,60)],'total':60}}])
        rows=await provider.paged_items('/accounts/test/users',{},None,'test')
        self.assertEqual(len(rows),60);self.assertIn('offset=50',provider._make_request.call_args.args[1])

    async def test_changed_total_during_pagination_is_rejected(self):
        from unittest.mock import AsyncMock
        from app.services.team_live_sync import ReadOnlyProvider
        provider=ReadOnlyProvider()
        provider._make_request=AsyncMock(side_effect=[{'success':True,'data':{'items':[{'id':i} for i in range(50)],'total':60}},
                                                       {'success':True,'data':{'items':[{'id':i} for i in range(50,59)],'total':59}}])
        with self.assertRaises(SnapshotError):await provider.paged_items('/accounts/test/users',{},None,'test')

if __name__=='__main__':unittest.main()
