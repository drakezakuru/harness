import glob,re,json,collections
c=collections.defaultdict(lambda: collections.Counter())
for path in glob.glob('/srv/harness-autopilot/attempts/*/opencode.jsonl'):
    m=re.search(r'-(\d{8})T',path); d=m.group(1) if m else '?'
    n=0; tcr=0; tin=0
    try:
        for line in open(path,encoding='utf-8',errors='replace'):
            if '"step_finish"' not in line: continue
            try: o=json.loads(line)
            except ValueError: continue
            t=(o.get('part') or {}).get('tokens') or {}
            n+=1; tin+=int(t.get('input') or 0); tcr+=int((t.get('cache') or {}).get('read') or 0)
    except OSError: pass
    if n:
        c[d]['work']+=1; c[d]['tin']+=tin; c[d]['cache']+=tcr
for d in sorted(c): print(d,'work=%3d tin=%11d cache=%12d cache_share=%.1f%%'%(c[d]['work'],c[d]['tin'],c[d]['cache'],100*c[d]['cache']/max(1,c[d]['tin']+c[d]['cache'])))
