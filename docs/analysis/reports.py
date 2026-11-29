import glob,re,os,hashlib
base='/srv/harness-autopilot/reports'
done=partial=missing=0; total_items=done_items=0; rows=[]
for p in sorted(glob.glob(base+'/*.md')):
    txt=open(p,encoding='utf-8',errors='replace').read()
    m=re.search(r'^COMPLETION:\s*(DONE|PARTIAL)\s+(\d+)\s*/\s*(\d+)',txt,re.M)
    if not m:
        missing+=1; rows.append((os.path.basename(p),'NO-COMPLETION',0,0)); continue
    kind,a,b=m.group(1),int(m.group(2)),int(m.group(3))
    total_items+=b; done_items+=a
    if kind=='DONE': done+=1
    else: partial+=1
    rows.append((os.path.basename(p),kind,a,b))
print('reports',len(rows),'DONE',done,'PARTIAL',partial,'NO-COMPLETION',missing)
print('acceptance items total',total_items,'done',done_items,'open',total_items-done_items)
for r in rows:
    if r[1]!='DONE': print('%-30s %-14s %d/%d' % r)
print('bytes of all reports', sum(os.path.getsize(p) for p in glob.glob(base+'/*.md')))
