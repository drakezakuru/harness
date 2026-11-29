import glob,re,json,collections
c=collections.defaultdict(lambda: collections.Counter())
for path in glob.glob('/srv/harness-autopilot/attempts/*/opencode.jsonl'):
    m=re.search(r'-(\d{8})T',path); d=m.group(1) if m else '?'
    n=0; tcr=0; tin=0; tout=0
    try:
        for line in open(path,encoding='utf-8',errors='replace'):
            if '"step_finish"' not in line: continue
            try: o=json.loads(line)
            except ValueError: continue
            t=(o.get('part') or {}).get('tokens') or {}
            n+=1; tin+=int(t.get('input') or 0); tcr+=int((t.get('cache') or {}).get('read') or 0)
            tout+=int(t.get('output') or 0)+int(t.get('reasoning') or 0)
    except OSError: pass
    b=c[d]; b['work']+= (1 if n else 0); b['tin']+=tin; b['cache']+=tcr; b['tout']+=tout; b['steps']+=n
print('%-8s %5s %6s %12s %12s %10s %9s %9s' % ('day','work','steps','fresh_in','cache','out','ds41$','gpt61$'))
T=collections.Counter()
for d in sorted(c):
    b=c[d]
    ds=(b['tin']+b['cache']*0.1)*0.1/1e6+b['tout']*0.3/1e6
    gp=(b['tin']+b['cache']*0.1)*2/1e6+b['tout']*10/1e6
    for k,v in b.items(): T[k]+=v
    print('%-8s %5d %6d %12d %12d %10d %9.2f %9.2f' % (d,b['work'],b['steps'],b['tin'],b['cache'],b['tout'],ds,gp))
ds=(T['tin']+T['cache']*0.1)*0.1/1e6+T['tout']*0.3/1e6
gp=(T['tin']+T['cache']*0.1)*2/1e6+T['tout']*10/1e6
as_=(T['tin']+T['cache']*0.1)*10/1e6+T['tout']*50/1e6
km=(T['tin']+T['cache']*0.1)*0.6/1e6+T['tout']*2.5/1e6
print('TOTAL work=%d steps=%d fresh=%d cache=%d out=%d' % (T['work'],T['steps'],T['tin'],T['cache'],T['tout']))
print('ds41 $%.2f  kimi $%.2f  gpt6.1 $%.2f  astra $%.2f' % (ds,km,gp,as_))
print('nov24 share of fresh input: %.1f%%' % (100*c['20261124']['tin']/T['tin']))
