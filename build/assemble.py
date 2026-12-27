import re,os,json,shutil
SRC=os.environ.get('SRC','src')          # current deployed tree (media, css source)
OUT=os.environ.get('OUT','dist')
CH=os.environ.get('CH','chunks/chunks')
man=json.load(open(os.path.join(CH,'..','manifest.json')))

os.makedirs(OUT+'/c',exist_ok=True)
for f in os.listdir(OUT+'/c'): os.remove(os.path.join(OUT+'/c',f))

# 1. chunks: strip delivery ticks
n=0
for i in range(1,len(man)+1):
    h=open('%s/%04d.html'%(CH,i),encoding='utf-8').read()
    h=re.sub(r'<span class="tk">.*?</span>','',h,flags=re.S)
    def _ar(m):
        w,hh=m.group(1),m.group(2)
        g=m.group(0)
        if 'style=' in g: return g
        W=int(w); H=int(hh)
        is_sticker=('.webp' in g)
        disp=min(W,132) if is_sticker else min(W,300)
        dispH=max(1,int(round(disp*H/W)))
        return g[:-1]+' style="width:%dpx;height:%dpx;aspect-ratio:%d/%d;max-width:100%%">'%(disp,dispH,W,H)
    h=re.sub(r'<img[^>]*?width="(\d+)"[^>]*?height="(\d+)"[^>]*?>',_ar,h)
    h=h.replace('<button class="play"','<button class="play" aria-label="تشغيل الرسالة الصوتية"')
    # voice-note mic icon -> letter avatar (H for her / A for him)
    segs=re.split(r'(?=<div class="row )',h)
    for k,seg in enumerate(segs):
        if 'class="mic"' in seg:
            m=re.match(r'<div class="row (in|out)',seg)
            who='H' if (m and m.group(1)=='in') else 'A'
            seg=re.sub(r'<div class="mic">.*?</div>','<div class="mic av">%s</div>'%who,seg,count=1,flags=re.S)
            segs[k]=seg
    h=''.join(segs)
    open('%s/c/%04d.html'%(OUT,i),'w',encoding='utf-8').write(h)
    n+=1
print('chunks',n)

# 2. media + wallpaper + robots
for i in range(1,12):
    p='p%02d'%i
    os.makedirs('%s/%s/media'%(OUT,p),exist_ok=True)
    for f in os.listdir('%s/%s/media'%(SRC,p)):
        dst='%s/%s/media/%s'%(OUT,p,f)
        if not os.path.exists(dst): shutil.copy('%s/%s/media/%s'%(SRC,p,f),dst)
os.makedirs(OUT+'/media',exist_ok=True)
shutil.copy(SRC+'/media/wallpaper.jpg',OUT+'/media/wallpaper.jpg')
shutil.copy(SRC+'/robots.txt',OUT+'/robots.txt')
open(OUT+'/.nojekyll','w').write('')

# 3. shell
shell=open(SRC+'/index.html',encoding='utf-8').read()
# empty the chat
i=shell.index('<div id="chat">')+len('<div id="chat">'); j=shell.index('<div id="jumpbar">')
shell=shell[:i]+'\n  </div>\n  '+shell[j:]
# drop every script (old build's players/loaders)
shell=re.sub(r'<script>.*?</script>','',shell,flags=re.S)
# loading pill inside the jump bar
shell=shell.replace('<div id="jumpbar">','<div id="jumpbar">\n    <span id="loadpill" aria-hidden="true">···</span>')
# css additions
extra="""<style>
.wave{touch-action:pan-y}
.bubble.tail:has(.media)::after{display:none}
#loadpill{position:absolute;left:50%;transform:translateX(-50%);bottom:6px;font-size:11px;color:var(--muted);
  background:var(--chip);border-radius:9px;padding:1px 8px;opacity:0;transition:opacity .2s;pointer-events:none}
#loadpill.on{opacity:1}
#chat{overflow-anchor:none}
.sticker img{filter:none!important}
.vn .mic.av{width:19px;height:19px;flex:0 0 19px;border-radius:50%;background:#6b7c85;color:#fff;
  font-size:11px;font-weight:700;display:flex;align-items:center;justify-content:center;line-height:1}
</style>"""
shell=shell.replace('</head>',extra+'\n</head>')
shell=shell.replace('id="daylabel">27/05/2026 – 07/11/2026<','id="daylabel">27/05/2026 – 26/12/2026<')
shell=shell.replace('id="daypick" aria-label="انتقل إلى يوم" min="2026-05-27" max="2026-11-07"','id="daypick" aria-label="انتقل إلى يوم" min="2026-05-27" max="2026-12-26"')
# app js
app=open(os.path.join(os.path.dirname(os.path.abspath(__file__)),'page.js'),encoding='utf-8').read()
boot='<script>window.__MAN=%s;</script>\n<script>%s</script>\n'%(json.dumps([{'f':m['f'].replace('c/','c/').replace('.enc','.html'),'from':m['from'],'to':m['to']} for m in man],ensure_ascii=False),app)
shell=shell.replace('</body>',boot+'</body>')
open(OUT+'/index.html','w',encoding='utf-8').write(shell)
print('shell bytes',len(shell))
print('manifest entries',len(man),man[0],man[-1])
