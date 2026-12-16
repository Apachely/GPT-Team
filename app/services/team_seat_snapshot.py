"""Validate one provider seat snapshot and apply it without touching customer records."""
import json
from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo('Asia/Shanghai')

class SnapshotError(ValueError):
    pass

def integer(value):
    if isinstance(value,bool) or value is None:raise SnapshotError('INVALID_COUNT')
    try:
        result=int(value)
    except (ValueError,TypeError,OverflowError):raise SnapshotError('INVALID_COUNT') from None
    if result<0 or str(result)!=str(value).strip():raise SnapshotError('INVALID_COUNT')
    return result

def remote_expiry(value):
    try:
        date=datetime.fromisoformat(str(value).replace('Z','+00:00'))
        if date.tzinfo is None:raise ValueError()
        return date.astimezone(BEIJING).replace(tzinfo=None).isoformat(sep=' ')
    except (TypeError,ValueError):raise SnapshotError('EXPIRY_TIMEZONE_UNKNOWN') from None

def billing_period(subscription, account):
    # Billing cycle boundaries are not entitlement expiry (which may be later).
    invalid_source = None
    for source, value in (('subscription.active_until', subscription.get('active_until')),
                          ('entitlement.renews_at', account.get('renews_at'))):
        if value:
            try:
                return {'period_ends_at': remote_expiry(value), 'source': source, 'error': None}
            except SnapshotError:
                invalid_source = source
    if invalid_source:
        return {'period_ends_at': None, 'source': invalid_source, 'error': 'BILLING_TIMEZONE_UNKNOWN'}
    return {'period_ends_at': None, 'source': None, 'error': 'BILLING_DATE_MISSING'}

def member_email(row):
    profile=row.get('profile') if isinstance(row.get('profile'),dict) else {}
    return str(row.get('email') or row.get('email_address') or row.get('user_email') or profile.get('email') or '').strip().lower()

def seat_type(row):
    # The provider omits the type for default seats. Joined counts are checked
    # against both surrounding official counters before accepting this default.
    value=str(row.get('seat_type') or row.get('pending_seat_type') or 'default').strip().lower()
    return {'standard':'default','premium':'prolite'}.get(value,value)

def membership_counts(members,invites):
    joined=Counter();pending=Counter();identities={};emails=set()
    for row in members:
        email=member_email(row);identity=str(row.get('id') or row.get('user_id') or email)
        if not identity:raise SnapshotError('MEMBER_IDENTITY_UNKNOWN')
        kind=seat_type(row)
        if identity in identities:
            if identities[identity]!=kind:raise SnapshotError('MEMBER_SEAT_CONFLICT')
            continue
        identities[identity]=kind;joined[kind]+=1
        if email:emails.add(email)
    invitations={}
    for row in invites:
        raw=next((row.get(key) for key in ('invite_status','state','status') if row.get(key) not in (None,'')),None)
        state=str(raw).strip().lower() if raw is not None else ''
        if not state:raise SnapshotError('INVITE_STATUS_UNKNOWN')
        if state not in {'2','pending','invited','sent','open','active'}:continue
        email=member_email(row)
        if not email:raise SnapshotError('INVITE_EMAIL_UNKNOWN')
        if email in emails or str(row.get('user_id') or '') in identities:continue
        kind=seat_type(row)
        if email in invitations and invitations[email]!=kind:raise SnapshotError('INVITE_SEAT_CONFLICT')
        invitations[email]=kind
    pending.update(invitations.values())
    return dict(joined),dict(pending)

def build_snapshot(counts,subscription,account,*,members,invites,counts_after=None):
    maximum=integer(counts.get('maximum_seats'))
    entitled=integer(subscription.get('seats_entitled'))
    capacities={}
    for raw in subscription.get('seat_capacity') or []:
        if not isinstance(raw,dict):raise SnapshotError('INVALID_CAPACITY')
        key=str(raw.get('type') or '').lower()
        if key in capacities:raise SnapshotError('DUPLICATE_SEAT_TYPE')
        item={name:integer(raw[name]) for name in ('paid','available') if name in raw}
        if len(item)!=2 or item['available']>item['paid']:raise SnapshotError('INCOMPLETE_CAPACITY')
        for name in ('held','renewal_requested','pending_unoccupied_removal'):
            if name in raw:item[name]=integer(raw[name])
        capacities[key]=item
    if not {'default','prolite'}<=set(capacities):raise SnapshotError('MISSING_SEAT_TYPE')
    if sum(capacities[key]['paid'] for key in capacities)>maximum:raise SnapshotError('CAPACITY_EXCEEDS_MAXIMUM')
    reported=counts.get('seat_type_counts')
    if not isinstance(reported,dict):raise SnapshotError('MISSING_MEMBER_COUNTS')
    reported={str(key):integer(value) for key,value in reported.items()}
    joined,pending=membership_counts(members,invites)
    after=(counts_after or counts).get('seat_type_counts') or {}
    for kind in ('default','prolite'):
        if kind not in reported or kind not in after:raise SnapshotError('MISSING_MEMBER_COUNTS')
        if reported[kind]!=integer(after[kind]) or reported[kind]!=joined.get(kind,0):raise SnapshotError('MEMBERS_CHANGED_DURING_SYNC')
        details=capacities[kind]
        details['joined']=joined.get(kind,0)
        details['pending_invites']=pending.get(kind,0)
        details['occupied']=details['joined']+details['pending_invites']
        # Keep provider availability intact; expose operational free capacity separately.
        # Pending invitations consume a seat on acceptance and provider-held seats
        # belong to former members, so neither may be offered as available again.
        details['operational_available']=max(0,min(details['available'],details['paid']-details['occupied']-details.get('held',0)))
    return {'maximum':maximum,'entitled':entitled,'capacity':capacities,'counts':reported,'expires_at':remote_expiry(account.get('expires_at')),
            'billing':billing_period(subscription, account),
            'active_subscription':account.get('has_active_subscription') is True,
            'delinquent':account.get('is_delinquent') is True}

def decode(value):
    try:
        result=json.loads(value or '{}')
        return result if isinstance(result,dict) else {}
    except (ValueError,TypeError):return {}

def timestamp(value):
    if not value:return None
    try:
        date=datetime.fromisoformat(str(value).replace('Z','+00:00'))
        return date.replace(tzinfo=BEIJING) if date.tzinfo is None else date
    except ValueError:return None

def persist(db, expected, started_at, snapshot=None, error_code=None, status='failed'):
    db.execute('BEGIN IMMEDIATE')
    try:
        row=db.execute('SELECT * FROM teams WHERE id=?',(expected['id'],)).fetchone()
        if row is None or row['status'] in {'deleted','banned','deactivated'} or row['account_id']!=expected['account_id'] or row['access_token_encrypted']!=expected['access_token_encrypted']:
            db.rollback();return 'superseded'
        capacity=decode(row['remote_seat_capacity']);old_sync=capacity.get('_sync') or {}
        newer=timestamp(old_sync.get('attempt_started_at')) or timestamp(row['remote_seat_synced_at'])
        if newer and newer>started_at:
            db.rollback();return 'superseded'
        now=datetime.now(BEIJING)
        last_success=old_sync.get('last_success_at') or (timestamp(row['remote_seat_synced_at']).isoformat() if timestamp(row['remote_seat_synced_at']) else None)
        sync={'source':'team-seat-sync','status':'synced' if snapshot else status,'attempt_started_at':started_at.isoformat(),
              'last_attempt_at':now.isoformat(),'last_success_at':now.isoformat() if snapshot else last_success,
              'error_code':None if snapshot else error_code,'interval_seconds':60}
        if not snapshot and status=='throttled':
            deadline = now + timedelta(minutes=3)
            sync['next_attempt_at'] = deadline.isoformat()
            # Back off only the snapshot reader; never close redemption or
            # change account health because an upstream request was throttled.
        if not snapshot:
            capacity['_sync']=sync
            now_text = now.replace(tzinfo=None).isoformat(sep=' ')
            if error_code == 'INVALID_ACCOUNT_ID':
                db.execute(
                    "UPDATE teams SET remote_seat_capacity=?,identity_status='invalid',"
                    "identity_error=?,identity_checked_at=? WHERE id=?",
                    (json.dumps(capacity, separators=(',', ':')), error_code, now_text, row['id']),
                )
            else:
                db.execute(
                    "UPDATE teams SET remote_seat_capacity=?,identity_checked_at=? WHERE id=?",
                    (json.dumps(capacity, separators=(',', ':')), now_text, row['id']),
                )
            db.commit();return status
        capacity=snapshot['capacity'];capacity['_sync']=sync
        capacity['_billing']={**snapshot.get('billing', {}), 'checked_at': now.isoformat()}
        standard=capacity['default'];premium=capacity['prolite']
        pool=db.execute("SELECT * FROM team_seat_pools WHERE team_id=? AND seat_type='premium'",(row['id'],)).fetchone()
        occupied_standard=standard['occupied']
        occupied_premium=premium['occupied']
        if pool:
            limit=premium['paid'] if pool['limit_source']=='official' else pool['manual_limit']
            db.execute('UPDATE team_seat_pools SET remote_member_count=?,manual_limit=?,updated_at=? WHERE id=?',
                       (occupied_premium,limit,now.replace(tzinfo=None).isoformat(sep=' '),pool['id']))
            premium_available=bool(pool['enabled']) and min(premium['operational_available'],limit-occupied_premium)>0
        else:
            premium_available=premium['operational_available']>0
        state=row['status']
        if snapshot.get('delinquent'):state='delinquent'
        elif timestamp(snapshot['expires_at'])<=now:state='expired'
        elif state in {'active','full'} or state in {'expired','error','delinquent'} and snapshot.get('active_subscription'):
            state='active' if standard['operational_available']>0 or premium_available else 'full'
        if ('redemption_enabled' in row.keys() and not bool(row['redemption_enabled'])
                and state in {'active', 'full'}):
            # The administrator's sale switch is independent from provider
            # health; a successful snapshot must never reopen a disabled Team.
            state='error'
        db.execute('''UPDATE teams SET remote_maximum_seats=?,remote_seats_entitled=?,remote_seat_type_counts=?,
                      remote_seat_capacity=?,remote_seat_synced_at=?,max_members=?,current_members=?,seat_source='official',expires_at=?,status=? WHERE id=?''',
                   (snapshot['maximum'],snapshot['entitled'],json.dumps(snapshot['counts']),json.dumps(capacity,separators=(',',':')),
                    now.replace(tzinfo=None).isoformat(sep=' '),standard['paid'],occupied_standard,snapshot['expires_at'],state,row['id']))
        db.execute(
            "UPDATE teams SET identity_status='valid',identity_error=NULL,identity_checked_at=? WHERE id=?",
            (now.replace(tzinfo=None).isoformat(sep=' '), row['id']),
        )
        db.commit();return 'synced'
    except Exception:
        db.rollback();raise
