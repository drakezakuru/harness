import json,glob,re,os,collections
base='/srv/harness-autopilot/attempts'
pkg=collections.defaultdict(lambda: collections.Counter())
for path in glob.glob(base+'/*/opencode.jsonl'):
    m=re.search(r'/attempts/([a-z0-9_.\-]+?)-2026', path)
    p=m.group(1) if m else 'unknown'
    n=0; tin=tout=tcr=0
    try:
        for line in open(path,encoding='utf-8',errors='replace'):
            if '"step_finish"' not in line: continue
            try: o=json.loads(line)
            except ValueError: continue
            t=(o.get('part') or {}).get('tokens') or {}
            c=t.get('cache') or {}
            tin+=int(t.get('input') or 0); tout+=int(t.get('output') or 0)+int(t.get('reasoning') or 0); tcr+=int(c.get('read') or 0); n+=1
    except OSError: continue
    b=pkg[p]; b['att']+=1; b['steps']+=n; b['tin']+=tin; b['tout']+=tout; b['tcr']+=tcr
status={}
for path in glob.glob('/srv/harness-autopilot/reports/*.md'):
    txt=open(path,encoding='utf-8',errors='replace').read()
    m=re.search(r'^COMPLETION:\s*(DONE|PARTIAL)',txt,re.M)
    status[os.path.basename(path)[:-3].lower()]=m.group(1) if m else 'NO-COMPLETION'
groups=collections.defaultdict(lambda: collections.Counter())
for p,b in pkg.items():
    g=status.get(p,'MISSING')
    for k,v in b.items(): groups[g][k]+=v
    groups[g]['pkgs']+=1
for g,c in groups.items():
    cost=(c['tin']+c['tcr']*0.1)*0.1/1e6+c['tout']*0.3/1e6
    print('%-14s pkgs=%2d attempts=%5d steps=%6d tin=%11d tout=%8d cache=%12d ds_usd=%.2f' % (g,c['pkgs'],c['att'],c['steps'],c['tin'],c['tout'],c['tcr'],cost))
print('--- PARTIAL packages:')
ps=set(k for k,v in status.items() if v!='DONE')
for p in sorted(ps):
    b=pkg.get(p)
    if b: print('%-26s att=%4d steps=%5d tin=%10d cache=%11d' % (p,b['att'],b['steps'],b['tin'],b['tcr']))
