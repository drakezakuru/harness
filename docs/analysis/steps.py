import json,glob,os
rows=[]
for path in glob.glob('/srv/harness-autopilot/attempts/*/opencode.jsonl'):
    n=0; tin=tout=tcr=0
    try:
        for line in open(path,encoding='utf-8',errors='replace'):
            if '"step_finish"' in line:
                n+=1
                try: o=json.loads(line)
                except ValueError: continue
                t=(o.get('part') or {}).get('tokens') or {}
                c=t.get('cache') or {}
                tin+=int(t.get('input') or 0); tout+=int(t.get('output') or 0)+int(t.get('reasoning') or 0); tcr+=int(c.get('read') or 0)
    except OSError: continue
    if n: rows.append((n,path.split('/')[-2],tin,tout,tcr))
rows.sort(reverse=True)
print('productive attempts',len(rows))
print('steps sum',sum(r[0] for r in rows),'max',rows[0][0],'median',sorted(r[0] for r in rows)[len(rows)//2])
for n,f,tin,tout,tcr in rows[:8]:
    cost=(tin+tcr*0.1)*0.1/1e6+tout*0.3/1e6
    print('steps=%3d tin=%9d tout=%7d cache=%10d $%.2f@ds  %s' % (n,tin,tout,tcr,cost,f[:60]))
