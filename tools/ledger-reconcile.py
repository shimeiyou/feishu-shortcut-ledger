#!/usr/bin/env python3
"""Read-only preview of the unified ledger's monthly 生意净结余 transfer rows, plus private local snapshots.

GAS (apps-script/Code.gs) is the only writer of those rows. This tool reads Feishu with GET only and prints the
changes GAS would make, computed by common/ledger_core.py. --snapshot also saves records, fields and views to a
0600 file under the state dir before planning, so a ledger that needs review can still be backed up.

Feishu credentials are loaded from environment variables (FEISHU_APP_ID, FEISHU_APP_SECRET, FEISHU_APP_TOKEN,
FEISHU_TABLE_ID) and/or ~/.config/feishu-bookkeeping.json (env vars override file values).
"""
import argparse
import datetime as dt
from decimal import Decimal
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root, for common/ (resolves the ~/.local/bin symlink)
from common import ledger_core  # noqa: E402

TZ=ledger_core.TZ
HOME=Path.home()
STATE=HOME/'.local/share/ledger-reconcile'
CONFIG=HOME/'.config/feishu-bookkeeping.json'
AUTH_PATH='/auth/v3/tenant_access_token/internal'

def now():return dt.datetime.now(TZ).isoformat()
def yuan(c):return None if c is None else str((Decimal(c)/100).quantize(Decimal('.01')))

def _is_placeholder(val):
    return not isinstance(val, str) or not val.strip() or val.strip().startswith('YOUR_')

def load_feishu_config(config_path=None, env=None):
    """Load Feishu credentials from env vars and/or ~/.config/feishu-bookkeeping.json (env overrides file)."""
    path=Path(config_path) if config_path is not None else CONFIG
    environ=os.environ if env is None else env
    raw={}
    if path.exists():
        raw=json.loads(path.read_text(encoding='utf-8'))
    unified=raw.get('unified') if isinstance(raw.get('unified'), dict) else {}
    cfg={
        'app_id':(environ.get('FEISHU_APP_ID') or raw.get('app_id') or '').strip(),
        'app_secret':(environ.get('FEISHU_APP_SECRET') or raw.get('app_secret') or '').strip(),
        'app_token':(environ.get('FEISHU_APP_TOKEN') or unified.get('app_token') or raw.get('app_token') or '').strip(),
        'table_id':(environ.get('FEISHU_TABLE_ID') or unified.get('table_id') or raw.get('table_id') or '').strip(),
    }
    missing=[k for k,v in cfg.items() if _is_placeholder(v)]
    if missing:
        raise ValueError(
            'Missing or placeholder Feishu config ('+', '.join(missing)+'). '
            'Set FEISHU_APP_ID, FEISHU_APP_SECRET, FEISHU_APP_TOKEN, FEISHU_TABLE_ID '
            'or configure ~/.config/feishu-bookkeeping.json (mode 0600).'
        )
    expected=(environ.get('FEISHU_EXPECTED_TABLE_ID') or '').strip()
    if expected and cfg['table_id']!=expected:
        raise ValueError('Configured unified table_id does not match FEISHU_EXPECTED_TABLE_ID')
    return cfg

def plan(rows):
    """Changes GAS would make to the monthly transfer rows, amounts in yuan; raises when the ledger needs review."""
    return [{'month':c['month'],'action':'update' if c['record_id'] else 'create','record_id':c['record_id'],
             'before':yuan(c['before']),'after':yuan(c['after'])} for c in ledger_core.plan(rows)]

def fingerprint(rows):
    payload=sorted(rows,key=lambda r:r['record_id'])
    return hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def atomic(path,data):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd,temp=tempfile.mkstemp(dir=path.parent,prefix=path.name+'.',suffix='.tmp')
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            os.fchmod(fd,0o600)
            json.dump(data,f,ensure_ascii=False,indent=2);f.write('\n');f.flush();os.fsync(f.fileno())
        os.replace(temp,path)
    finally:
        Path(temp).unlink(missing_ok=True)

def audit(state,event,**details):
    fd=os.open(state/'audit.jsonl',os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
    with os.fdopen(fd,'a') as f:f.write(json.dumps({'at':now(),'event':event,**details},ensure_ascii=False)+'\n')

class Client:
    """Feishu client for the configured ledger table: GET requests plus the one token POST, nothing else."""
    def __init__(self,config_path=None,env=None):
        cfg=load_feishu_config(config_path=config_path,env=env)
        self.prefix=(
            '/bitable/v1/apps/'+urllib.parse.quote(cfg['app_token'],safe='')
            +'/tables/'+urllib.parse.quote(cfg['table_id'],safe='')
        )
        self.token=None
        payload={'app_id':cfg['app_id'],'app_secret':cfg['app_secret']}
        self.token=self.request('POST',AUTH_PATH,payload)['tenant_access_token']

    def request(self,method,path,body=None):
        reading=method=='GET' and (path==self.prefix or path.startswith(self.prefix+'/'))
        if not (reading or (method=='POST' and path==AUTH_PATH)):
            raise ValueError('Read-only client refuses '+str(method)+' outside ledger reads and token auth')
        headers={'Content-Type':'application/json; charset=utf-8'}
        if self.token:headers['Authorization']='Bearer '+self.token
        data=json.dumps(body,ensure_ascii=False,allow_nan=False).encode() if body is not None else None
        for attempt in range(3 if method=='GET' else 1):
            req=urllib.request.Request('https://open.feishu.cn/open-apis'+path,data=data,headers=headers,method=method)
            try:
                with urllib.request.urlopen(req,timeout=25) as res:payload=json.loads(res.read())
                if payload.get('code')!=0:raise RuntimeError('Feishu API code '+str(payload.get('code'))+': '+str(payload.get('msg')))
                return payload
            except (urllib.error.URLError,TimeoutError):
                if method!='GET' or attempt==2:raise
                time.sleep(1+attempt)

    def listing(self,kind,**params):
        rows=[];cursor=None;seen=set();totals=[]
        while True:
            query={'page_size':500 if kind=='records' else 100,**params}
            if cursor:query['page_token']=cursor
            data=self.request('GET',self.prefix+'/'+kind+'?'+urllib.parse.urlencode(query))['data']
            rows.extend(data.get('items') or [])
            if 'total' in data:totals.append(data['total'])
            if not data.get('has_more'):break
            cursor=data.get('page_token')
            if not cursor or cursor in seen:raise RuntimeError('Incomplete pagination')
            seen.add(cursor)
        if kind=='records':
            ids=[r['record_id'] for r in rows]
            if len(ids)!=len(set(ids)) or (totals and any(n!=len(ids) for n in totals)):
                raise RuntimeError('Record count/IDs changed during pagination')
        return rows

def backup(client,state,rows,label):
    digest=fingerprint(rows)
    day=dt.datetime.now(TZ).strftime('%Y%m%d')
    path=state/'snapshots'/(day+'-'+digest[:16]+'.json')
    if path.exists():return str(path)
    fields=client.listing('fields');views=client.listing('views')
    details=[client.request('GET',client.prefix+'/views/'+urllib.parse.quote(v['view_id'],safe=''))['data']['view'] for v in views]
    payload={'captured_at':now(),'records':rows,'fields':fields,'views':details,'label':label}
    atomic(path,payload)
    return str(path)

def execute(client,state,snapshot=False):
    rows=client.listing('records')
    saved=backup(client,state,rows,'snapshot') if snapshot else None  # before plan: review cases need a backup most
    result={'ok':True,'at':now(),'record_count':len(rows),'changes':plan(rows)}
    if saved:result['snapshot']=saved
    return result

def main():
    parser=argparse.ArgumentParser(description='Read-only preview of the monthly transfer rows; GAS is their only writer.')
    parser.add_argument('--snapshot',action='store_true',help='also save records, fields and views to a 0600 snapshot')
    parser.add_argument('--state-dir',type=Path,default=STATE)
    args=parser.parse_args();state=args.state_dir
    state.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd=os.open(state/'reconcile.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'a+') as lock:
        os.fchmod(fd,0o600)
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({'ok':True,'skipped':'another reconciliation holds the lock'}));return 0
        try:
            result=execute(Client(),state,args.snapshot)
            atomic(state/'last-run.json',result)
            print(json.dumps(result,ensure_ascii=False));return 0
        except Exception as e:
            result={'ok':False,'at':now(),'error':str(e),'error_type':type(e).__name__}
            atomic(state/'last-run.json',result);audit(state,'failed',**{'error':str(e),'error_type':type(e).__name__})
            print(json.dumps(result,ensure_ascii=False),file=sys.stderr);return 1

if __name__=='__main__':raise SystemExit(main())
