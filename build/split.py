import re, os, json
import sys
SITE=sys.argv[1] if len(sys.argv)>1 else 'site'
OUT=sys.argv[2] if len(sys.argv)>2 else 'chunks'
PARTS=sorted([d for d in os.listdir(SITE) if re.fullmatch(r'p\d{2}',d)])
def chat_inner(html):
    i=html.index('<div id="chat">')+len('<div id="chat">'); j=html.index('<div id="jumpbar">')
    return re.sub(r'</div>\s*$','',html[i:j])
def rewrite(seg, part):
    seg=re.sub(r'<div class="partbanner"[^>]*>.*?</div>\s*','',seg,flags=re.S)
    def rep(m):
        a,v=m.group(1),m.group(2)
        if v.startswith('media/'): v=part+'/'+v
        elif re.match(r'^(PTT|AUD|VID|IMG|STK)-',v): v=part+'/media/'+v
        return '%s="%s"'%(a,v)
    return re.sub(r'(src|data-src|data-lz|data-full|poster)="([^"]*)"',rep,seg)
def enc_refs(h):
    h=re.sub(r'data-lz="([^"]+)"', lambda m:'data-enc="%s.enc"'%m.group(1), h)
    h=re.sub(r'data-full="([^"]+)"', lambda m:'data-full-enc="%s.enc"'%m.group(1), h)
    h=re.sub(r'data-src="([^"]+)"', lambda m:'data-enc="%s.enc"'%m.group(1), h)
    h=re.sub(r'poster="([^"]+)"', lambda m:'data-poster-enc="%s.enc"'%m.group(1), h)
    h=re.sub(r'(<video[^>]*?) src="([^"]+)"', lambda m:'%s data-vid-enc="%s.enc"'%(m.group(1),m.group(2)), h)
    h=re.sub(r'(<source[^>]*?) src="([^"]+)"', lambda m:'%s data-vid-enc="%s.enc"'%(m.group(1),m.group(2)), h)
    return h

# collect items in order: ('day', date, chip_html) or ('row', date, html)
items=[]
for p in PARTS:
    h=open(os.path.join(SITE,p,'index.html'),encoding='utf-8').read()
    seg=rewrite(chat_inner(h),p)
    for m in re.finditer(r'<section class="daysec" data-day="([\d-]+)">(.*?)</section>',seg,re.S):
        d,inner=m.group(1),m.group(2)
        chip=re.search(r'<div class="chip"[^>]*>.*?</div>',inner,re.S)
        if chip and not (items and items[-1][1]==d): items.append(('day',d,chip.group(0)))
        rest=inner[chip.end():] if chip else inner
        parts=re.split(r'(?=<div class="row)',rest)
        for r in parts:
            if r.strip(): items.append(('row',d,r))
rows=sum(1 for t in items if t[0]=='row')
print('items',len(items),'rows',rows)

TARGET=90
chunks=[]; cur=[]; n=0
for it in items:
    if it[0]=='row' and n>=TARGET:
        chunks.append(cur); cur=[]; n=0
    cur.append(it)
    if it[0]=='row': n+=1
if cur: chunks.append(cur)

os.makedirs(OUT+'/chunks',exist_ok=True)
for f in os.listdir(OUT+'/chunks'): os.remove(os.path.join(OUT+'/chunks',f))
manifest=[]
for i,ch in enumerate(chunks,1):
    out=[]; open_sec=None
    for t in ch:
        if t[0]=='day':
            if open_sec: out.append('</section>')
            out.append('<section class="daysec" data-day="%s">'%t[1]); open_sec=t[1]; out.append(t[2])
        else:
            if open_sec!=t[1]:
                if open_sec: out.append('</section>')
                out.append('<section class="daysec" data-day="%s">'%t[1]); open_sec=t[1]
            out.append(t[2])
    if open_sec: out.append('</section>')
    body=''.join(out)
    open('%s/chunks/%04d.html'%(OUT,i),'w',encoding='utf-8').write(body)
    dr=[t[1] for t in ch]
    manifest.append({'f':'c/%04d.enc'%i,'from':min(dr),'to':max(dr),'n':sum(1 for t in ch if t[0]=='row'),'bytes':len(body)})
json.dump(manifest,open(OUT+'/manifest.json','w'),ensure_ascii=False)
sz=[m['bytes'] for m in manifest]
print('chunks',len(manifest),'msgs',sum(m['n'] for m in manifest),'bytes first',sz[0],'avg',int(sum(sz)/len(sz)),'max',max(sz))
print('range',manifest[0]['from'],manifest[-1]['to'])
