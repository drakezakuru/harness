import json, os, glob, collections, sys
base='/srv/harness-autopilot/attempts'
tot=collections.Counter()
by_model=collections.defaultdict(lambda: collections.Counter())
models=collections.Counter()
att=0; steps=0; err=0
cache_write=0
sizes=[]
for path in glob.glob(base+'/*/opencode.jsonl'):
    att+=1
    tin=tout=treas=tcr=tcw=tcost=0.0
    n=0
    last_model=None
    try:
        with open(path,'r',encoding='utf-8',errors='replace') as fh:
            for line in fh:
                if '"step_finish"' not in line:
                    # model id may appear in other events
                    continue
                try:
                    o=json.loads(line)
                except ValueError:
                    continue
                p=o.get('part') or {}
                t=p.get('tokens') or {}
                c=t.get('cache') or {}
                tin+=float(t.get('input') or 0); tout+=float(t.get('output') or 0)
                treas+=float(t.get('reasoning') or 0)
                tcr+=float(c.get('read') or 0); tcw+=float(c.get('write') or 0)
                tcost+=float(o.get('cost') or p.get('cost') or 0)
                n+=1
                m=p.get('model') or p.get('modelID') or o.get('model')
                if m: last_model=str(m)
    except OSError:
        continue
    steps+=n
    tot['tin']+=tin; tot['tout']+=tout; tot['treas']+=treas; tot['tcr']+=tcr; tot['tcw']+=tcw; tot['cost']+=tcost
    if n==0: tot['zero_step_attempts']+=1
    key=last_model or 'unknown'
    models[key]+=1
    bm=by_model[key]
    bm['att']+=1; bm['tin']+=tin; bm['tout']+=tout; bm['treas']+=treas; bm['tcr']+=tcr; bm['steps']+=n; bm['cost']+=tcost
print('attempts',att,'step_finish_total',steps)
print('content_tokens_in %.0f' % tot['tin'])
print('content_tokens_out %.0f' % tot['tout'])
print('reasoning_tokens %.0f' % tot['treas'])
print('cache_read %.0f' % tot['tcr'])
print('cache_write %.0f' % tot['tcw'])
print('provider_cost_usd %.4f' % tot['cost'])
print('attempts_with_zero_step', tot['zero_step_attempts'])
print('billable_input_equiv(0.1 cache) %.0f' % (tot['tin']+tot['tcr']*0.1))
print('--- by model')
for m,c in models.most_common(12):
    b=by_model[m]
    print('%-34s att=%5d steps=%6d tin=%11.0f tout=%9.0f reason=%8.0f cache_r=%11.0f cost=%.3f' % (m[:34], b['att'], b['steps'], b['tin'], b['tout'], b['treas'], b['tcr'], b['cost']))
