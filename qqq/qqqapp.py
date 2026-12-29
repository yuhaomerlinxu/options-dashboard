"""QQQ real-time (/qqq), multi-symbol K-line + key levels (/qqq/chart), options radar (/qqq/radar). Market data only via ../lbsafe."""
import os, sys, json, threading, subprocess, time
D = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, D)
os.environ.setdefault("LBSAFE", os.path.join(os.path.dirname(D), "lbsafe"))
import chartapi,spread_engine
from urllib.parse import urlparse,parse_qs
import json,subprocess,time,threading,os
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from datetime import datetime,timezone,timedelta
TOKEN=''
ALERTS=os.path.join(D,'alerts.jsonl')
BJ=timezone(timedelta(hours=8))
lock=threading.Lock();cache={'t':0,'d':None,'err':None}
def bj(ts):
    try:return datetime.fromisoformat(ts.replace('Z','+00:00')).astimezone(BJ).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:return ts
def quote():
    with lock:
        if time.time()-cache['t']<1:return cache['d'],cache['err']
        try:
            r=subprocess.run([os.environ['LBSAFE'],'quote','QQQ.US','--format','json'],capture_output=True,text=True,timeout=10)
            d=json.loads(r.stdout)[0]
            for k in('pre_market','post_market','overnight'):
                if d.get(k) and d[k].get('timestamp'):d[k]['time_bj']=bj(d[k]['timestamp'])
            best=None
            for k in('pre_market','post_market','overnight'):
                x=d.get(k)
                if x and x.get('timestamp') and (best is None or x['timestamp']>best[1]['timestamp']):best=(k,x)
            d['session_label']='常规时段'
            _n=datetime.now(__import__('zoneinfo').ZoneInfo('America/New_York'));_reg=_n.weekday()<5 and (9*60+30)<=_n.hour*60+_n.minute<16*60
            if best and not _reg:
                nm={'pre_market':'盘前','post_market':'盘后','overnight':'夜盘'}[best[0]]
                x=best[1];lp=float(x['last']);reg_last=d['last']
                # Longbridge keeps top-level last=last regular close and prev_close=prior day
                # until the next regular session. Extended-hours change must use last regular
                # close (session prev_close or d['last']), not d['prev_close'] (one day too old).
                try:pc=float(x['prev_close']) if x.get('prev_close') not in (None,'') else float(reg_last)
                except (TypeError,ValueError):pc=float(reg_last)
                d['session_label']=nm+' 实时';d['last']=x['last']
                d['prev_close']=x.get('prev_close') or reg_last
                if x.get('high') is not None:d['high']=x['high']
                if x.get('low') is not None:d['low']=x['low']
                d['change_value']='%+.3f'%(lp-pc)
                if pc:d['change_percentage']='%+.2f'%((lp/pc-1)*100)
            cache['d'],cache['err']=d,None
        except Exception as e:cache['err']=str(e)
        cache['t']=time.time();return cache['d'],cache['err']
def alerts(n=50):
    out=[]
    if os.path.exists(ALERTS):
        with open(ALERTS,errors='ignore') as f:lines=f.readlines()[-n:]
        for l in lines:
            try:out.append(json.loads(l))
            except Exception:pass
    return out[::-1]
kc={'t':0,'d':None};rp={'k':None,'v':[]}
import sys;pass
def replay(raw,day):
    key=(raw[-1]['time'],len(raw))
    if rp['k']==key:return rp['v']
    try:
        from signals import parse_bars,resample,Confirmer
        from zoneinfo import ZoneInfo
        ETz=ZoneInfo('America/New_York');cfg=json.load(open(os.path.join(D,'config.json')))
        ba=parse_bars(raw);warm=[b for b in ba if b['t'].astimezone(ETz).date()<day];bars=[b for b in ba if b['t'].astimezone(ETz).date()==day]
        c=Confirmer(cfg);out=[]
        for k in range(1,len(bars)+1):
            seen=warm+bars[:k];now=seen[-1]['t']+timedelta(minutes=1)
            for tf in cfg['timeframes']:
                rb=resample(seen,tf)
                if rb and rb[-1]['t']+timedelta(minutes=tf)==now:c.update(tf,rb)
            r=c.check(now)
            if r:out.append({'direction':r[0],'trigger_time_bj':now.astimezone(BJ).strftime('%Y-%m-%d %H:%M:%S'),'price':round(seen[-1]['c'],3),'replay':True,'timeframes':{k:v.get('trigger') if isinstance(v,dict) else v for k,v in r[1].items()}})
        rp['k'],rp['v']=key,out
    except Exception as e:rp['v']=[{'error':str(e)}];rp['k']=key
    return rp['v']
def ema(v,n):
    k=2/(n+1);o=[];e=None
    for x in v:e=x if e is None else x*k+e*(1-k);o.append(round(e,4))
    return o
OLD={'t':0,'b':[]}
DCL={'t':0,'m':{}}
def kline():
    with lock:
        if time.time()-kc['t']<3 and kc['d']:return kc['d']
    try:
        from zoneinfo import ZoneInfo;ET=ZoneInfo('America/New_York')
        def _lb(sess):
            try:
                r=subprocess.run([os.environ['LBSAFE'],'kline','QQQ.US','--period','1m','--count','1000','--session',sess,'--format','json'],capture_output=True,text=True,timeout=25)
                v=json.loads(r.stdout);return v if isinstance(v,list) else []
            except Exception as e:print('kline',sess,'failed:',e,flush=True);return []
        raw=_lb('intraday');bars=_lb('all')
        if not raw:raw=list(bars)  # fallback: derive regular session from all-session bars
        if not raw:raise RuntimeError('kline returned no bars (intraday and all)')
        for b in raw:b['ts']=int(datetime.fromisoformat(b['time'].replace('Z','+00:00')).timestamp())
        day=datetime.fromtimestamp(raw[-1]['ts'],ET).date()
        sess=[b for b in raw if datetime.fromtimestamp(b['ts'],ET).date()==day]
        try:
            if time.time()-OLD['t']>120 or not OLD['b']:
                sd=str(datetime.fromtimestamp(raw[-1]['ts'],ET).date()-__import__('datetime').timedelta(days=1 if datetime.now(ET).weekday()!=0 else 3))
                r3=subprocess.run([os.environ['LBSAFE'],'kline','history','QQQ.US','--period','1m','--start',sd,'--end',str(day),'--session','all','--format','json'],capture_output=True,text=True,timeout=25)
                OLD['b']=json.loads(r3.stdout);OLD['t']=time.time()
            m={x['time']:x for x in OLD['b']};m.update({x['time']:x for x in bars});bars=[m[k] for k in sorted(m)]
        except Exception:pass
        if not bars:bars=sess
        for b in bars:b['ts']=int(datetime.fromisoformat(b['time'].replace('Z','+00:00')).timestamp())
        bars=[b for b in bars if not(float(b['volume'])==0 and float(b['high'])==float(b['low']))]
        now_et=datetime.now(ET)
        _reg=now_et.weekday()<5 and (9*60+30)<=now_et.hour*60+now_et.minute<16*60
        if not _reg:
            today_all=[b for b in bars if datetime.fromtimestamp(b['ts'],ET).date()==now_et.date()]
            if today_all:
                day=now_et.date();sess=today_all
        c=[float(b['close']) for b in bars];out={}
        for n in(10,20,60,120):out['ema%d'%n]=ema(c,n)
        pv=vv=0;vw=[]
        for b in bars:
            dt=datetime.fromtimestamp(b['ts'],ET)
            if dt.hour==9 and dt.minute==30:pv=vv=0
            h,l,cl,v=float(b['high']),float(b['low']),float(b['close']),float(b['volume'])
            pv+=(h+l+cl)/3*v;vv+=v;vw.append(round(pv/vv,4) if vv else cl)
        d={'symbol':'QQQ.US','session_date_et':str(day),'bars':[{'t':b['ts'],'o':float(b['open']),'h':float(b['high']),'l':float(b['low']),'c':float(b['close']),'v':float(b['volume'])} for b in bars],'vwap':vw,**out,
           'day_high':max(float(b['high']) for b in sess),'day_low':min(float(b['low']) for b in sess),'error':None,'replay_signals':[]}
        try:
            if time.time()-DCL['t']>600:
                rd=subprocess.run([os.environ['LBSAFE'],'kline','QQQ.US','--period','day','--count','10','--format','json'],capture_output=True,text=True,timeout=15)
                DCL['m']={__import__('datetime').date.fromisoformat(x['time'][:10]):float(x['close']) for x in json.loads(rd.stdout)};DCL['t']=time.time()
        except Exception as e:print('daily kline failed:',e,flush=True)
        d['mtf_signals']=[]  # old 2/3/4/5m MTF rule retired 2026-10-28 per user; only the new rule is shown
        try:
            import importlib.util as U;sp=U.spec_from_file_location('v3live',os.path.join(D,'v3','live.py'));V=U.module_from_spec(sp);sp.loader.exec_module(V)
            d['mtf_signals']=V.compute(d['bars'])
        except Exception as e:print('v3 signals failed:',repr(e),flush=True)
        # chart shows 3-minute bars (signals above stay on 1m); EMAs/VWAP recomputed on 3m
        b2=[]
        for b in d['bars']:
            t=b['t']-b['t']%180
            if b2 and b2[-1]['t']==t:x=b2[-1];x['h']=max(x['h'],b['h']);x['l']=min(x['l'],b['l']);x['c']=b['c'];x['v']+=b['v']
            else:b2.append(dict(b,t=t))
        d['bars']=b2;d['period']='3m';c2=[b['c'] for b in b2]
        for n in(10,20,60,120):d['ema%d'%n]=ema(c2,n)
        pv=vv=0;vw=[]
        for b in b2:
            dt=datetime.fromtimestamp(b['t'],ET)
            if dt.hour==9 and dt.minute==30:pv=vv=0
            pv+=(b['h']+b['l']+b['c'])/3*b['v'];vv+=b['v'];vw.append(round(pv/vv,4) if vv else b['c'])
        d['vwap']=vw
        try:
            import trade_overlay as TO
            d['trade_overlay']=TO.build(d['bars'], d['mtf_signals'], d.get('ema20') or [], d.get('vwap') or [])
        except Exception as e:
            print('trade overlay failed:',repr(e),flush=True)
            d['trade_overlay']={'segments':[],'markers':[]}
        with lock:kc['d'],kc['t']=d,time.time()
        return d
    except Exception as e:
        print('kline error:',repr(e),flush=True)
        return kc['d'] or {'error':str(e),'bars':[]}
LWC=open(os.path.join(D,'static','lwc.js'),'rb').read()
PAGE=open(os.path.join(D,'index.html'),'rb').read()
CPAGE=open(os.path.join(D,'chart.html'),'rb').read()
EPAGE=open(os.path.join(D,'echo.html'),'rb').read()
MPAGE=open(os.path.join(D,'mbot.html'),'rb').read()
SPAGE=open(os.path.join(D,'strategy.html'),'rb').read()
SFPAGE=open(os.path.join(D,'strategy_fly.html'),'rb').read()
FPAGE=open(os.path.join(D,'funds.html'),'rb').read()
class Mixin:
    def send(self,code,body,ct):
        self.send_response(code);self.send_header('Content-Type',ct);self.send_header('Cache-Control','no-store, no-cache, must-revalidate, max-age=0');self.send_header('Pragma','no-cache');self.send_header('Expires','0');self.end_headers();self.wfile.write(body)
    def qqq_get(self):
        try:self._get()
        except (BrokenPipeError,ConnectionResetError):pass
        except Exception as e:
            try:self.send(500,json.dumps({'error':'server: %s'%e}).encode(),'application/json')
            except Exception:pass
    def qqq_post(self):
        try:self._post()
        except (BrokenPipeError,ConnectionResetError):pass
        except Exception as e:
            try:self.send(500,json.dumps({'ok':False,'error':'server: %s'%e}).encode(),'application/json')
            except Exception:pass
    def _post(self):
        p=self.path.split('?')[0].rstrip('/')
        if p=='/api/spx/levels_snapshot':
            try:
                n=int(self.headers.get('Content-Length') or 0)
            except (TypeError,ValueError):
                n=0
            if n<=0 or n>2000000:
                self.send(400,json.dumps({'ok':False,'error':'bad content-length'}).encode(),'application/json; charset=utf-8');return
            raw=self.rfile.read(n)
            try:
                doc=json.loads(raw)
            except Exception:
                self.send(400,json.dumps({'ok':False,'error':'invalid json'}).encode(),'application/json; charset=utf-8');return
            try:
                import spxlevels_snap
                r=spxlevels_snap.ingest(doc)
            except Exception as e:
                r={'ok':False,'error':str(e)}
            self.send(200 if r.get('ok') else 400,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p=='/api/spx/levels_board':
            try:
                n=int(self.headers.get('Content-Length') or 0)
            except (TypeError,ValueError):
                n=0
            if n<=0 or n>2000000:
                self.send(400,json.dumps({'ok':False,'error':'bad content-length'}).encode(),'application/json; charset=utf-8');return
            raw=self.rfile.read(n)
            try:
                doc=json.loads(raw)
            except Exception:
                self.send(400,json.dumps({'ok':False,'error':'invalid json'}).encode(),'application/json; charset=utf-8');return
            try:
                import spxlevels_board
                r=spxlevels_board.ingest(doc)
            except Exception as e:
                r={'ok':False,'error':str(e)}
            self.send(200 if r.get('ok') else 400,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p == '/api/quant/history':
            try:
                n=int(self.headers.get('Content-Length') or 0)
            except (TypeError,ValueError):
                n=0
            if n<=0 or n>5000000:
                self.send(400,json.dumps({'ok':False,'error':'bad content-length'}).encode(),'application/json; charset=utf-8');return
            raw=self.rfile.read(n)
            try:
                doc=json.loads(raw)
            except Exception:
                self.send(400,json.dumps({'ok':False,'error':'invalid json'}).encode(),'application/json; charset=utf-8');return
            try:
                import quant_history
                r=quant_history.ingest(doc)
            except Exception as e:
                r={'ok':False,'error':str(e)}
            self.send(200 if r.get('ok') else 400,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p in ('/api/strategy/spx_snapshot','/strategy/spx_snapshot'):
            try:
                n=int(self.headers.get('Content-Length') or 0)
            except (TypeError,ValueError):
                n=0
            if n<=0 or n>2000000:
                self.send(400,json.dumps({'ok':False,'error':'bad content-length'}).encode(),'application/json; charset=utf-8');return
            raw=self.rfile.read(n)
            try:
                doc=json.loads(raw)
            except Exception:
                self.send(400,json.dumps({'ok':False,'error':'invalid json'}).encode(),'application/json; charset=utf-8');return
            try:
                import spx_snapshot
                r=spx_snapshot.ingest(doc)
            except Exception as e:
                r={'ok':False,'error':str(e)}
            self.send(200 if r.get('ok') else 400,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        self.send(404,b'not found','text/plain')
    def _get(self):
        p=self.path.split('?')[0].rstrip('/')
        if p=='/spx/levels':self.send(200,open(os.path.join(D,'spxlevels.html'),'rb').read(),'text/html; charset=utf-8');return
        if p=='/spx/levels/data':
            # Serve the box-pushed snapshot only. Never compute on this request
            # path: a cold Longbridge run on Render often exceeds 60s and the
            # page just keeps spinning.
            try:
                import spxlevels_board
                r=spxlevels_board.get_snap()
                if not r:
                    r={'ok':False,'error':'看板数据还没送到云端。这台电脑会自动推送，请十几秒后刷新。'}
            except Exception as e:
                r={'ok':False,'error':'看板数据读取失败：%s'%e}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p=='/api/spx/levels_snapshot':
            try:
                import spxlevels_snap
                r=spxlevels_snap.status()
            except Exception as e:
                r={'present':False,'fresh':False,'error':str(e)}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p=='/api/spx/levels_board':
            try:
                import spxlevels_board
                r=spxlevels_board.status()
            except Exception as e:
                r={'present':False,'fresh':False,'error':str(e)}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p=='/funds':self.send(200,FPAGE,'text/html; charset=utf-8');return
        if p=='/funds/13f':
            try:
                with open(os.path.join(D,'funds13f_rank.json'),'rb') as fh: body=fh.read()
            except Exception as e:
                body=json.dumps({'error':'13F 排行数据读取失败：%s'%e},ensure_ascii=False).encode()
            self.send(200,body,'application/json; charset=utf-8');return
        if p=='/funds/data':
            try:
                import fundsapi
                r=fundsapi.payload()
            except Exception as e:
                r={'error':str(e)}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p=='/strategy':self.send(200,SPAGE,'text/html; charset=utf-8');return
        if p=='/strategy/data':
            qs=parse_qs(urlparse(self.path).query)
            sy=qs.get('symbol', qs.get('s',['QQQ']))[0]
            ex=(qs.get('expiry') or [None])[0]
            try:
                import strategyapi
                r=strategyapi.payload(sy, ex)
            except Exception as e:
                r={'error':str(e)}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p in ('/api/strategy/spx_snapshot','/strategy/spx_snapshot'):
            try:
                import spx_snapshot
                r=spx_snapshot.status()
            except Exception as e:
                r={'present':False,'fresh':False,'error':str(e)}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p in ('/api/strategy/close_estimate','/strategy/close_estimate'):
            qs=parse_qs(urlparse(self.path).query)
            sy=qs.get('symbol', qs.get('s',['SPX']))[0]
            ex=(qs.get('expiry') or [None])[0]
            try:
                import strategyapi
                r=strategyapi.close_estimate(sy, ex)
            except Exception as e:
                r={'error':str(e)}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p=='/strategy/fly':self.send(200,SFPAGE,'text/html; charset=utf-8');return
        if p=='/strategy/fly/data':
            qs=parse_qs(urlparse(self.path).query)
            sy=qs.get('symbol', qs.get('s',['SPX']))[0]
            ex=(qs.get('expiry') or [None])[0]
            ce=(qs.get('center') or [None])[0]
            wg=(qs.get('wing') or [None])[0]
            typ=(qs.get('typ') or ['auto'])[0]
            try:
                import flyapi
                r=flyapi.fly_payload(sy, ex, ce, wg, typ)
            except Exception as e:
                r={'error':str(e)}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p=='/qqq/m15':self.send(200,open(os.path.join(D,'m15.html'),'rb').read(),'text/html; charset=utf-8');return
        if p=='/qqq/m15data':
            try:
                import m15api
                r=m15api.payload()
            except Exception as e:
                r={'error':str(e)}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p=='/qqq/m5':self.send(200,open(os.path.join(D,'m5.html'),'rb').read(),'text/html; charset=utf-8');return
        if p=='/qqq/m5data':
            qs=parse_qs(urlparse(self.path).query)
            sy=qs.get('s',['QQQ'])[0]
            day=(qs.get('d') or [None])[0]
            try:
                import m5api
                r=m5api.payload(sy, day)
            except Exception as e:
                r={'ok':False,'error':str(e),'signals':[]}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p=='/qqq/ema':self.send(200,open(os.path.join(D,'ema.html'),'rb').read(),'text/html; charset=utf-8');return
        if p=='/qqq/emadata':
            qs=parse_qs(urlparse(self.path).query)
            try:
                import emaapi
                r=emaapi.payload(qs.get('s',['QQQ'])[0],qs.get('tf',['2'])[0])
            except Exception as e:
                r={'ok':False,'error':str(e)[:200]}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p=='/mbot':self.send(200,MPAGE,'text/html; charset=utf-8');return
        if p=='/mbot/data':
            sy=parse_qs(urlparse(self.path).query).get('s',['SPX'])[0]
            try:
                import mbotapi
                r=mbotapi.payload(sy)
            except Exception as e:
                r={'error':str(e)}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p=='/echo':self.send(200,EPAGE,'text/html; charset=utf-8');return
        if p=='/echo/data':
            sy=parse_qs(urlparse(self.path).query).get('s',['QQQ'])[0]
            try:
                import echoapi
                r=echoapi.payload(sy)
            except Exception as e:
                r={'error':str(e)}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8');return
        if p=='/qqq':self.send(200,PAGE,'text/html; charset=utf-8')
        elif p=='/qqq'+'/api':
            d,e=quote()
            self.send(200,json.dumps({'quote':d,'quote_error':e,'server_time_bj':datetime.now(BJ).strftime('%Y-%m-%d %H:%M:%S'),'alerts':alerts()},ensure_ascii=False).encode(),'application/json; charset=utf-8')
        elif p=='/qqq'+'/kline':self.send(200,json.dumps(kline()).encode(),'application/json')
        elif p=='/qqq'+'/chart':self.send(200,CPAGE,'text/html; charset=utf-8')
        elif p in('/qqq'+'/chartdata','/qqq'+'/last','/qqq'+'/candles','/qqq'+'/levels','/qqq'+'/signals','/qqq'+'/spreads'):
            qs=parse_qs(urlparse(self.path).query);sy=qs.get('s',['QQQ'])[0];pe=qs.get('p',['5m'])[0]
            try:r={'chartdata':lambda:chartapi.chart(sy,pe),'last':lambda:chartapi.last(sy),'candles':lambda:chartapi.candles(sy,pe),'levels':lambda:chartapi.levels_async(sy),'signals':lambda:spread_engine.signals_api(sy),'spreads':lambda:spread_engine.spreads_async(sy)}[p.rsplit('/',1)[1]]()
            except Exception as e:r={'error':str(e)}
            self.send(200,json.dumps(r,ensure_ascii=False).encode(),'application/json; charset=utf-8')
        elif p=='/qqq'+'/vol':
            sy=parse_qs(urlparse(self.path).query).get('s',['QQQ'])[0]
            try:r=vollive.api(sy)
            except Exception as e:r={'error':str(e)}
            self.send(200,json.dumps(r,ensure_ascii=False).encode(),'application/json; charset=utf-8')
        elif p.startswith('/qqq'+'/radar'):radar.handle(self,p,'')
        elif p=='/qqq'+'/static/lwc.js':self.send(200,LWC,'application/javascript')
        elif p in ('/strength','/qqq/strength'):self.send(200,open(os.path.join(D,'strength.html'),'rb').read(),'text/html; charset=utf-8')
        elif p=='/api/strength/live':
            try:
                import strengthlive
                qs=parse_qs(urlparse(self.path).query)
                r=strengthlive.payload(include_series=(qs.get('part') or [''])[0]!='quotes')
            except Exception:
                r={'ok':False,'error':'实时强弱图数据暂不可用'}
            self.send(200,json.dumps(r,ensure_ascii=False,allow_nan=False).encode(),'application/json; charset=utf-8')
        elif p=='/api/strength':
            try:
                import strengthapi
                r=strengthapi.payload()
            except Exception:
                r={'ok':False,'error':'强弱图数据暂不可用'}
            self.send(200,json.dumps(r,ensure_ascii=False,allow_nan=False).encode(),'application/json; charset=utf-8')
        elif p in ('/trend','/qqq/trend'):self.send(200,open(os.path.join(D,'trend.html'),'rb').read(),'text/html; charset=utf-8')
        elif p=='/api/trend':
            try:
                import trendapi
                r=trendapi.payload()
            except Exception as e:
                r={'ok':False,'error':str(e)[:200]}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8')
        elif p in ('/quant','/qqq/quant'):self.send(200,open(os.path.join(D,'quant.html'),'rb').read(),'text/html; charset=utf-8')
        elif p=='/api/quant/history/status':
            qs=parse_qs(urlparse(self.path).query)
            sy=(qs.get('symbol') or qs.get('s') or [None])[0]
            try:
                import quant_history
                r=quant_history.status(sy)
            except Exception as e:
                r={'ok':False,'error':str(e)[:200]}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8')
        elif p=='/api/quant/squeeze':
            qs=parse_qs(urlparse(self.path).query)
            try:
                import squeeze
                r=squeeze.table((qs.get('session') or ['rth'])[0])
            except Exception:
                r={'ok':False,'error':'挤压指标暂不可用','rows':{}}
            self.send(200,json.dumps(r,ensure_ascii=False).encode(),'application/json; charset=utf-8')
        elif p=='/api/quant':
            qs=parse_qs(urlparse(self.path).query)
            try:
                import quantapi
                r=quantapi.payload((qs.get('symbol') or qs.get('s') or ['QQQ'])[0], (qs.get('tf') or ['5m'])[0], (qs.get('expiry') or [None])[0])
            except Exception as e:
                r={'ok':False,'error':str(e)[:200]}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8')
        elif p in ('/cockpit','/qqq/cockpit'):self.send(200,open(os.path.join(D,'cockpit.html'),'rb').read(),'text/html; charset=utf-8')
        elif p=='/api/cockpit':
            qs=parse_qs(urlparse(self.path).query)
            try:
                import cockpitapi
                r=cockpitapi.payload((qs.get('symbol') or qs.get('s') or ['QQQ'])[0], (qs.get('tf') or ['5m'])[0])
            except Exception as e:
                r={'ok':False,'error':str(e)[:200]}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8')
        elif p in ('/live5','/spx/recap5'):self.send(200,open(os.path.join(D,'recap5.html'),'rb').read(),'text/html; charset=utf-8')
        elif p in ('/live5data','/spx/recap5data'):
            qs=parse_qs(urlparse(self.path).query)
            try:
                import recap5api
                r=recap5api.payload(qs.get('s',['QQQ'])[0], (qs.get('d') or [None])[0], (qs.get('cut') or [None])[0], (qs.get('view') or [None])[0], (qs.get('tf') or [None])[0])
            except Exception as e:
                r={'ok':False,'error':str(e)[:200]}
            self.send(200,json.dumps(r,ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8')
        else:self.send(404,b'not found','text/plain')
import radar,vol,vollive
def _volwarm():
    while True:
        for x in ('QQQ','MU','SNDK'):
            try:vol.api(x)
            except Exception:pass
        time.sleep(240)
def start():
    # Priority 1: /cockpit and /live5 warm up first on cold start so user requests never contend with 10+ prewarm threads.
    try:
        import cockpitapi  # starts the /cockpit snapshot warm-up thread
    except Exception as e:
        print('cockpit warm start failed:',repr(e),flush=True)
    try:
        import recap5api  # starts the /live5 background refresh thread
    except Exception as e:
        print('live5 refresh start failed:',repr(e),flush=True)
    # Priority 2: stagger secondary prewarms so Longbridge's 10-connection / 1s rate limits are never hit at boot.
    def _deferred_start():
        time.sleep(10)
        vollive.start()
        for modname in ('echoapi', 'm5api', 'mbotapi', 'strategyapi', 'fundsapi'):
            try:
                m = __import__(modname)
                m.prewarm()
            except Exception as e:
                print(modname, 'prewarm failed:', repr(e), flush=True)
            time.sleep(3)
        try:
            import strengthapi
            strengthapi.start()
        except Exception as e:
            print('strength start failed:', type(e).__name__, flush=True)
        threading.Thread(target=chartapi.prewarm, daemon=True).start()
        time.sleep(2)
        threading.Thread(target=spread_engine.prewarm, daemon=True).start()
        time.sleep(3)
        radar.start()  # radar scheduler thread (was radar_run.sh)
    threading.Thread(target=_deferred_start, daemon=True, name='qqqapp-deferred').start()
    def mon():  # QQQ 1/2/3m signal monitor (was qqq_rt/run.sh watchdog)
        time.sleep(12)
        while True:
            subprocess.run([sys.executable,'-u',os.path.join(D,'monitor.py')],cwd=D)
            time.sleep(10)
    threading.Thread(target=mon,daemon=True).start()
