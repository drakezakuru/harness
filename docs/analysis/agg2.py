import json, glob, collections, re
base='/srv/harness-autopilot/attempts'
by_pkg=collections.defaultdict(lambda: collections.Counter())
tot=collections.Counter()
for path in glob.glob(base+'/*/opencode.jsonl'):
    m=re.search(r'/attempts/([a-z0-9_.\-]+?)-2026', path)
    pkg=m.group(1) if m else 'unknown'
    tin=tout=treas=tcr=0.0; n=0; ok=False
    try:
        with open(path,'r',encoding='utf-8',errors='replace') as fh:
            for line in fh:
                if '"step_finish"' in line:
                    try: o=json.loads(line)
                    except ValueError: continue
                    t=(o.get('part') or {}).get('tokens') or {}
                    c=t.get('cache') or {}
                    tin+=float(t.get('input') or 0); tout+=float(t.get('output') or 0)
                    treas+=float(t.get('reasoning') or 0); tcr+=float(c.get('read') or 0)
                    n+=1
                elif '"reason": "success"' in line and n>0:
                    ok=True
    except OSError:
        continue
    b=by_pkg[pkg]
    b['att']+=1; b['steps']+=n; b['tin']+=tin; b['tout']+=tout; b['treas']+=treas; b['tcr']+=tcr
    b['ok' if ok else 'bad']+=1
    if n>0:
        b['work_att']+=1
        b['work_ok' if ok else 'work_bad']+=1
        tot['work_ok_tin' if ok else 'work_bad_tin']+=tin
        tot['work_ok_tout' if ok else 'work_bad_tout']+=tout+treas
        tot['work_ok_tcr' if ok else 'work_bad_tcr']+=tcr
print('== totals of attempts WITH model work (n>0):')
for k in ('work_ok_tin','work_bad_tin','work_ok_tout','work_bad_tout','work_ok_tcr','work_bad_tcr'):
    print(k, round(tot[k]))
print()
print('%-28s att  ok  bad work work_ok work_bad    tin      tout   cache' % 'package')
rows=[]
for pkg,b in by_pkg.items():
    usd=(b['tin']+b['tcr']*0.1)*0.1/1e6 + (b['tout']+b['treas'])*0.3/1e6
    rows.append((b['tin']+b['tcr']*0.1,pkg,b,usd))
rows.sort(reverse=True)
for _,pkg,b,usd in rows[:15]:
    print('%-28s %4d %3d %4d %4d %5d %6d %10.0f %9.0f %11.0f  $%.2f@ds' % (pkg[:28],b['att'],b['ok'],b['bad'],b['work_att'],b['work_ok'],b['work_bad'],b['tin'],b['tout']+b['treas'],b['tcr'],usd))
agg=collections.Counter()
for pkg,b in by_pkg.items():
    for k,v in b.items(): agg[k]+=v
print('ALL: att',agg['att'],'ok',agg['ok'],'bad',agg['bad'],'work_att',agg['work_att'],'work_ok',agg['work_ok'],'work_bad',agg['work_bad'])
usd=(agg['tin']+agg['tcr']*0.1)*0.1/1e6 + (agg['tout']+agg['treas'])*0.3/1e6
print('ALL ds-flash price $%.2f' % usd)
usd2=(agg['tin']+agg['tcr']*0.1)*2/1e6 + (agg['tout']+agg['treas'])*10/1e6
print('ALL gpt6.1sol price $%.2f' % usd2)
