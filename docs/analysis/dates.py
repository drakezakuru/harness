import glob,re,os,collections,json
c=collections.defaultdict(lambda: collections.Counter())
for path in glob.glob('/srv/harness-autopilot/attempts/*/opencode.jsonl'):
    m=re.search(r'-(\d{8})T',path)
    d=m.group(1) if m else '?'
    n=0
    try:
        for line in open(path,encoding='utf-8',errors='replace'):
            if '"step_finish"' in line: n+=1
    except OSError: pass
    c[d]['work' if n else 'dead']+=1
for d in sorted(c):
    print(d,'dead=%4d work=%3d total=%4d' % (c[d]['dead'],c[d]['work'],c[d]['dead']+c[d]['work']))
