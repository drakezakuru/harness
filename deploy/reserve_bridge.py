#!/usr/bin/env python3
"""Exact owner route; retry connect-only failures, never replay an HTTP dispatch.

Reserve instance for L10-SMALL-MODEL (port 12082, gpt-6.1-sol). Identical transport to the
primary exact bridge; ROOT and port come from the environment so the two instances never
share a ledger or a route file. No model alias or fallback is introduced here.
"""
import datetime as dt
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import ssl
import stat
import threading
import time

ROOT=Path(os.environ.get('RESERVE_BRIDGE_ROOT','/opt/small-model-reserve-12082'))
ROUTE_FILE=ROOT/'route.json'
PORT=int(os.environ.get('RESERVE_BRIDGE_PORT','12082'))
_route=json.loads(ROUTE_FILE.read_text())if ROUTE_FILE.is_file()else{}
MODEL=str(_route.get('out_model')or'gpt-6.1-sol')
ACCEPTED=str(_route.get('in_model')or'gpt-6.1-sol')
RETURNED_MODELS=frozenset(x for x in (MODEL,ACCEPTED,_route.get('verified_response_model'))if x)
HOST='api.drakezakuru.com'
MAX_BODY=4*1024*1024
MAX_RESPONSE=16*1024*1024
# 429 — полный отказ до генерации: повтор безопасен, но ограничен и только здесь.
RATE_ATTEMPTS=4
RATE_WAIT_MAX=20.0
RETRY_STATUSES=frozenset({429,502,503,504})


def private(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb')as f:
        meta=os.fstat(f.fileno())
        if not stat.S_ISREG(meta.st_mode)or meta.st_uid!=0 or stat.S_IMODE(meta.st_mode)!=0o600 or meta.st_size>16384:raise ValueError('invalid_private_file')
        return f.read(16385).decode().strip()


def transport_complete(response):
    return getattr(response,'length',None)in(None,0)


REJECTED_STATUSES=frozenset({400,401,402,403,404,405,413,415,422,429})
GATEWAY_STATUSES=frozenset({502,503,504})
def rejected(raw,status):
    """Отказ провайдера до генерации: полное тело без выбора, usage и finish_reason.

    4xx доказывает отказ самим кодом. Для 5xx шлюза требуем разбираемое тело:
    HTML-заглушка не доказывает, что генерации не было.
    """
    if status in GATEWAY_STATUSES:
        try:value=json.loads(raw)
        except ValueError:return False
        if not isinstance(value,dict)or value.get('error')is None:return False
        usage=value.get('usage')if isinstance(value.get('usage'),dict)else{}
        return not value.get('choices')and not usage.get('completion_tokens')
    if status not in REJECTED_STATUSES:return False
    try:value=json.loads(raw)
    except ValueError:return True
    if not isinstance(value,dict):return False
    choices=value.get('choices')or[]
    usage=value.get('usage')if isinstance(value.get('usage'),dict)else{}
    return not choices and not usage.get('completion_tokens')


def terminal(raw,status):
    values=[];done=False
    for line in raw.splitlines():
        if not line.startswith(b'data:'):continue
        data=line[5:].strip()
        if data==b'[DONE]':done=True;continue
        try:values.append(json.loads(data))
        except ValueError:return {'known':False,'reason':'invalid_stream'}
    if not values:
        try:values=[json.loads(raw)];done=True
        except ValueError:pass
    choices=[c for v in values if isinstance(v,dict)for c in v.get('choices',[])]
    finishes=[c.get('finish_reason')for c in choices if isinstance(c,dict)and c.get('finish_reason')]
    invalid_choice=any(not isinstance(c,dict)or c.get('index',0)!=0 for c in choices)
    if done and len(values)==1 and not raw.lstrip().startswith(b'data:'):
        invalid_choice=invalid_choice or len(choices)!=1
    errors=invalid_choice or any(not isinstance(v,dict)or v.get('error')for v in values)
    models=sorted({v['model']for v in values if isinstance(v,dict)and isinstance(v.get('model'),str)})
    usage=next((v.get('usage')for v in reversed(values)if isinstance(v,dict)and isinstance(v.get('usage'),dict)),{})
    usage={k:v for k,v in usage.items()if k in('prompt_tokens','completion_tokens','total_tokens')and type(v)is int and 0<=v<=10**9}
    # Полный ответ с usage: stop/tool_calls — обычный конец, length — обрезано лимитом,
    # content_filter — остановлено фильтром. Все три оплачены и известны.
    terminal_ok=finishes[-1]in('stop','tool_calls','length','content_filter')if finishes else False
    return {'known':bool(status==200 and done and terminal_ok and not errors and models and set(models)<=RETURNED_MODELS),
            'http_status':status,'stream_done':done,'finish_reason':finishes[-1]if finishes else None,
            'truncated':finishes[-1]=='length'if finishes else False,'returned_models':models,
            'usage':usage,'actual_cost_usd':None}


def rate_wait(response,attempt):
    """Пауза перед повтором 429: сначала Retry-After, иначе 2/4/8 с, но не больше RATE_WAIT_MAX."""
    header=(response.getheader('Retry-After')or'').strip()
    if header.isdigit() and int(header)>0:
        return min(float(int(header)),RATE_WAIT_MAX)
    return min(2.0**attempt,RATE_WAIT_MAX)


class Ledger:
    def __init__(self,path):
        self.db=sqlite3.connect(path)
        self.db.create_function('hex_terminal_sha',1,lambda value:hashlib.sha256(value.encode()).hexdigest()if isinstance(value,str)else'')
        self.db.execute('PRAGMA journal_mode=WAL');self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS calls(id TEXT PRIMARY KEY, client TEXT, request_sha TEXT, phase TEXT, connects INTEGER, terminal TEXT, at TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS corrections(call_id TEXT PRIMARY KEY REFERENCES calls(id), original_terminal_sha TEXT NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL)')
        self.db.commit()
    def blocked(self,client,raw=None):
        rows=self.db.execute("SELECT request_sha FROM calls c WHERE client=? AND phase NOT IN ('known','rejected','connect_failed') AND NOT EXISTS (SELECT 1 FROM corrections x WHERE x.call_id=c.id AND x.original_terminal_sha=hex_terminal_sha(c.terminal))",(client,)).fetchall()
        if not rows:return False
        # Неизвестный исход запрещает повтор ТОГО ЖЕ запроса, а не всю жизнь клиента:
        # новый запрос с другим телом — не повтор и не может оплатить дважды.
        if raw is None:return True
        sha=hashlib.sha256(raw).hexdigest()
        return any(row[0]==sha for row in rows)
    def reserve(self,client,raw):
        if self.blocked(client,raw):raise ValueError('client_unknown_hold')
        token=secrets.token_hex(16)
        self.db.execute('INSERT INTO calls VALUES (?,?,?,?,?,?,?)',(token,client,hashlib.sha256(raw).hexdigest(),'reserved',0,None,dt.datetime.now(dt.timezone.utc).isoformat()));self.db.commit();return token
    def phase(self,token,phase,attempt=None,result=None):
        self.db.execute('UPDATE calls SET phase=?,connects=coalesce(?,connects),terminal=coalesce(?,terminal) WHERE id=?',(phase,attempt,json.dumps(result)if result is not None else None,token));self.db.commit()
    def row(self,token):return self.db.execute('SELECT phase,connects,terminal FROM calls WHERE id=?',(token,)).fetchone()


class Route:
    def __init__(self,ledger,key,connect=None,sleep=time.sleep):
        self.ledger=ledger;self.key=key;self.connect=connect or(lambda:http.client.HTTPSConnection(HOST,timeout=15,context=ssl.create_default_context()));self.sleep=sleep
    def begin(self,client,body):
        if body.get('model')not in (MODEL,ACCEPTED):raise ValueError('exact_model_required')
        if type(body.get('n',1))is not int or body.get('n',1)!=1:raise ValueError('single_choice_required')
        raw=json.dumps(body,separators=(',',':')).encode()
        token=self.ledger.reserve(client,raw)
        conn=None;deadline=time.monotonic()+60
        for attempt in range(1,4):
            self.ledger.phase(token,'connecting',attempt)
            try:
                conn=self.connect();conn.connect();break
            except OSError:
                if conn:conn.close()
                self.ledger.phase(token,'connect_retryable',attempt)
                if attempt==3 or time.monotonic()+(1 if attempt==1 else 2)>=deadline:
                    self.ledger.phase(token,'connect_failed',attempt,{'upstream_dispatched':False,'reason':'connect_exhausted'});return token,None,503
                self.sleep(1 if attempt==1 else 2)
        # Persist intent BEFORE the first HTTP byte; no exception after this permits retry.
        self.ledger.phase(token,'dispatched')
        try:
            conn.sock.settimeout(180)
            conn.request('POST','/v1/chat/completions',body=raw,headers={'Authorization':'Bearer '+self.key,'Content-Type':'application/json','Accept':'text/event-stream'if body.get('stream')else'application/json'})
            response=conn.getresponse();return token,(conn,response),response.status
        except Exception:
            if conn:conn.close()
            self.ledger.phase(token,'unknown',result={'reason':'send_or_response_unknown','actual_cost_usd':None});return token,None,502
    def finish(self,token,raw,status):
        value=terminal(raw,status);value.update(response_sha256=hashlib.sha256(raw).hexdigest(),model_requested=MODEL,fallback=False)
        phase='known'if value['known']else('rejected'if rejected(raw,status)else'unknown')
        self.ledger.phase(token,phase,result=value);return value


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version='HTTP/1.0'
    def log_message(self,*args):pass
    def reply(self,status,value):
        raw=json.dumps(value).encode();self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def reply_raw(self,status,raw,content_type):
        self.send_response(status);self.send_header('Content-Type',content_type);self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def client(self):
        supplied=self.headers.get('Authorization','')
        for name,key in self.server.clients.items():
            if secrets.compare_digest(supplied,'Bearer '+key):return name
        return None
    def do_GET(self):
        client=self.client()
        if client is None:return self.reply(401,{'error':'unauthorized'})
        if self.path=='/v1/models':return self.reply(200,{'object':'list','data':[{'id':MODEL,'object':'model'}]})
        if self.path=='/healthz':return self.reply(200,{'model':MODEL,'held':self.server.route.ledger.blocked(client),'fallback':False,'max_connect_attempts':3})
        return self.reply(404,{'error':'not found'})
    def do_POST(self):
        self.connection.settimeout(210)
        client=self.client()
        if client is None:return self.reply(401,{'error':'unauthorized'})
        lengths=self.headers.get_all('Content-Length',[])
        if self.path!='/v1/chat/completions'or len(lengths)!=1 or not lengths[0].isdigit()or not 0<int(lengths[0])<=MAX_BODY or self.headers.get('Transfer-Encoding'):return self.reply(400,{'error':'invalid_request'})
        raw=self.rfile.read(int(lengths[0]))
        if len(raw)!=int(lengths[0]):return self.reply(400,{'error':'incomplete_body'})
        try:
            body=json.loads(raw)
            if not isinstance(body,dict):raise ValueError('invalid_body')
        except ValueError as e:return self.reply(409,{'error':str(e)})
        for attempt in range(1,RATE_ATTEMPTS+1):
            try:
                token,pair,status=self.server.route.begin(client,body)
            except ValueError as e:return self.reply(409,{'error':str(e)})
            if pair is None:return self.reply(status,{'error':'connect_failed_before_dispatch'if status==503 else'upstream_outcome_unknown','request_id':token})
            conn,response=pair
            if status in RETRY_STATUSES:
                data=bytearray();content=response.getheader('Content-Type','application/json');bounded=True
                try:
                    while chunk:=response.read1(65536):
                        data.extend(chunk)
                        if len(data)>MAX_RESPONSE:bounded=False;break
                except Exception:
                    conn.close()
                    self.server.route.ledger.phase(token,'unknown',result={'reason':'partial_or_client_disconnect','bytes':len(data),'actual_cost_usd':None});return
                conn.close()
                bounded=bounded and transport_complete(response)
                self.server.route.finish(token,bytes(data),status)
                # Повтор только отказа до генерации: пустой выбор, без usage.
                if attempt<RATE_ATTEMPTS and bounded and rejected(bytes(data),status):
                    self.server.route.sleep(rate_wait(response,attempt))
                    continue
                return self.reply_raw(status,bytes(data),content)
            data=bytearray()
            try:
                self.send_response(status);self.send_header('Content-Type',response.getheader('Content-Type','application/json'));self.send_header('X-Request-ID',token);self.end_headers()
                while chunk:=response.read1(65536):
                    data.extend(chunk)
                    if len(data)>MAX_RESPONSE:raise ValueError('response_bound')
                    self.wfile.write(chunk);self.wfile.flush()
                if not transport_complete(response):raise ValueError('truncated_http_body')
            except Exception:
                self.server.route.ledger.phase(token,'unknown',result={'reason':'partial_or_client_disconnect','bytes':len(data),'actual_cost_usd':None});return
            finally:conn.close()
            self.server.route.finish(token,bytes(data),status)
            return


def main():
    if os.geteuid()!=0:raise ValueError('root_required')
    config=json.loads(private(ROOT/'clients.json'));key=private(ROOT/'provider.key')
    if not config or any(not isinstance(v,str)or not v for v in config.values()):raise ValueError('invalid_clients')
    os.umask(0o077);ledger=Ledger(ROOT/'ledger.sqlite')
    server=http.server.HTTPServer(('127.0.0.1',PORT),Handler);server.clients=config;server.route=Route(ledger,key)
    # Остановка не рвёт запрос в полёте: SIGTERM только запрещает приём новых,
    # текущий доходит до терминальной квитанции, иначе появляется вечный unknown.
    stop=threading.Event()
    signal.signal(signal.SIGTERM,lambda *_:stop.set())
    signal.signal(signal.SIGINT,lambda *_:stop.set())
    server.timeout=1
    while not stop.is_set():server.handle_request()

if __name__=='__main__':main()
