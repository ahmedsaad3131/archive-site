(function(){
  var chat=document.getElementById('chat');
  var MAN=window.__MAN||[];
  var TOTAL=MAN.length;
  var lo=-1,hi=-1,busy=false,queueP=[];
  var DBG={scrolls:0,inserts:0,skips:0};
  var pill=document.getElementById('loadpill');

  function setBusy(v){ busy=v; if(pill) pill.classList.toggle('on',v); }

  function fetchChunk(i){
    return fetch(MAN[i].f,{cache:'force-cache'}).then(function(r){ if(!r.ok) throw new Error('chunk '+i); return r.text(); });
  }

  function insert(i,atTop){
    DBG.inserts++;
    setBusy(true);
    return fetchChunk(i).then(function(t){
      var tmp=document.createElement('div'); tmp.innerHTML=t;
      var frag=document.createDocumentFragment();
      while(tmp.firstChild) frag.appendChild(tmp.firstChild);
      return new Promise(function(resolve){
        var done=false;
        function commit(){
          if(done) return; done=true;
          try{
            var beforeH=chat.scrollHeight, prevTop=chat.scrollTop;
            if(atTop){
              chat.insertBefore(frag,chat.firstChild);
              var added=chat.scrollHeight-beforeH;
              chat.scrollTop=prevTop+added;
              DBG.last={prevTop:prevTop,added:added,now:chat.scrollTop};
            } else {
              chat.appendChild(frag);
            }
            if(lo<0||i<lo) lo=i;
            if(hi<0||i>hi) hi=i;
            scan(chat);
          } catch(err){ DBG.errs=(DBG.errs||0)+1; }
          finally { setBusy(false); resolve(); }
        }
        requestAnimationFrame(commit);
        setTimeout(commit,60);
      });
    }).catch(function(){ setBusy(false); });
  }

  /* ---- lazy media ---- */
  var io=('IntersectionObserver' in window)?new IntersectionObserver(function(es){
    es.forEach(function(e){
      if(!e.isIntersecting) return;
      var im=e.target;
      io.unobserve(im);
      imgQ.push(im); pump();
    });
  },{root:null,rootMargin:'350px 0px',threshold:0.01}):null;
  var imgQ=[],qRunning=false;
  function pump(){
    if(qRunning||!imgQ.length) return;
    qRunning=true;
    var batch=imgQ.splice(0,2);
    batch.forEach(function(im){
      var u=im.getAttribute('data-lz');
      if(u){ im.decoding='async'; im.src=u; im.removeAttribute('data-lz'); }
    });
    setTimeout(function(){ qRunning=false; pump(); }, 32);
  }
  function scan(root){
    var imgs=root.querySelectorAll('img[data-lz]');
    for(var i=0;i<imgs.length;i++){
      if(io) io.observe(imgs[i]);
      else { imgs[i].src=imgs[i].getAttribute('data-lz'); imgs[i].removeAttribute('data-lz'); }
    }
  }

  /* ---- scroll: load older above, newer below ---- */
  var pinned=true, selfScroll=false, lastAct=0, jumping=false;
  function pin(){ if(!pinned) return; selfScroll=true; chat.scrollTop=chat.scrollHeight; selfScroll=false; }
  function unpin(){ pinned=false; }
  document.addEventListener('pointerdown',unpin,{passive:true});
  document.addEventListener('wheel',unpin,{passive:true});
  document.addEventListener('touchstart',unpin,{passive:true});
  document.addEventListener('keydown',function(e){ if(e.key==='ArrowUp'||e.key==='PageUp'||e.key==='ArrowDown'||e.key==='PageDown'||e.key===' ') unpin(); });
  chat.addEventListener('load',function(e){ if(e.target&&e.target.tagName==='IMG') pin(); },true);
  if(document.fonts&&document.fonts.ready) document.fonts.ready.then(function(){ pin(); });
  function checkEdges(){
    if(pinned||busy||selfScroll||jumping) return;
    var now=Date.now(); if(now-lastAct<100) return; lastAct=now;
    if(chat.scrollTop<900 && lo>0){ insert(lo-1,true); return; }
    if(chat.scrollHeight-chat.scrollTop-chat.clientHeight<500 && hi>=0 && hi<TOTAL-1){ insert(hi+1,false); }
  }
  function onScroll(){ DBG.scrolls++; if(selfScroll) return; if(pinned){ pin(); return; } checkEdges(); }
  chat.addEventListener('scroll',onScroll,{passive:true});
  setInterval(checkEdges,350);

  /* ---- arrows ---- */
  function loadAllPrev(){
    if(busy) return new Promise(function(r){ setTimeout(r,80); }).then(loadAllPrev);
    if(lo<=0) return Promise.resolve();
    var from=Math.max(0,lo-16);
    return insertMany(from,lo-1,true).then(loadAllPrev);
  }
  function loadAllNext(){
    if(busy) return new Promise(function(r){ setTimeout(r,80); }).then(loadAllNext);
    if(hi<0||hi>=TOTAL-1) return Promise.resolve();
    return insert(hi+1,false).then(loadAllNext);
  }
  function resetTo(i){
    chat.innerHTML='';
    lo=i; hi=i;
    return insert(i,false);
  }
  var tf=document.getElementById('tofirst'), tb=document.getElementById('tobot');
  if(tf) tf.addEventListener('click',function(){ pinned=false; resetTo(0).then(function(){ chat.scrollTop=0; }); });
  if(tb) tb.addEventListener('click',function(){ pinned=false; resetTo(TOTAL-1).then(function(){ chat.scrollTop=chat.scrollHeight; }); });

  /* ---- date jump ---- */
  function idxForDate(d){
    for(var i=0;i<TOTAL;i++){ if(d>=MAN[i].from && d<=MAN[i].to) return i; }
    return (d<MAN[0].from)?0:TOTAL-1;
  }
  function insertMany(from,to,atTop){
    var list=[]; for(var k=from;k<=to;k++) list.push(k);
    setBusy(true);
    return Promise.all(list.map(fetchChunk)).then(function(parts){
      var tmp=document.createElement('div'); tmp.innerHTML=parts.join('');
      var frag=document.createDocumentFragment();
      while(tmp.firstChild) frag.appendChild(tmp.firstChild);
      var beforeH=chat.scrollHeight, prevTop=chat.scrollTop;
      return new Promise(function(resolve){
        var done=false;
        function commit(){
          if(done) return; done=true;
          try{
            if(atTop){ chat.insertBefore(frag,chat.firstChild); chat.scrollTop=prevTop+(chat.scrollHeight-beforeH); }
            else chat.appendChild(frag);
            if(lo<0||from<lo) lo=from;
            if(hi<0||to>hi) hi=to;
            scan(chat);
          } catch(e){}
          finally{ setBusy(false); resolve(); }
        }
        requestAnimationFrame(commit); setTimeout(commit,60);
      });
    }).catch(function(){ setBusy(false); });
  }
  function loadUntil(i){
    if(busy) return new Promise(function(r){ setTimeout(r,60); }).then(function(){ return loadUntil(i); });
    if(lo<=i && i<=hi) return Promise.resolve();
    if(i<lo){ var from=Math.max(0,lo-16); return insertMany(from,lo-1,true).then(function(){ return loadUntil(i); }); }
    return insertMany(hi+1,Math.min(TOTAL-1,hi+8),false).then(function(){ return loadUntil(i); });
  }
  var dp=document.getElementById('daypick');
  function jumpToDate(want){
    var idx=idxForDate(want);
    jumping=true; pinned=false;
    var p=(idx>=lo && idx<=hi)?Promise.resolve():resetTo(idx);
    return p.then(function(){
      var tries=0;
      function ensure(){
        var chip=chat.querySelector('.chip[data-date="'+want+'"]');
        if(chip||lo<=0||tries>=10) return Promise.resolve(chip);
        tries++;
        return insertMany(Math.max(0,lo-2),lo-1,true).then(ensure);
      }
      return ensure();
    }).then(function(chip){
      if(!chip){
        var chips=[].slice.call(chat.querySelectorAll('.chip[data-date]'));
        chip=chips.filter(function(c){return c.getAttribute('data-date')>=want;})[0]||chips[chips.length-1];
      }
      DBG.jump=[];
      function place(){
        if(!chip) return;
        var cy=chip.getBoundingClientRect().top-chat.getBoundingClientRect().top;
        var top=cy+chat.scrollTop-90;
        chat.scrollTop=Math.max(0,top);
        DBG.jump.push({cy:Math.round(cy),top:Math.round(top),max:chat.scrollHeight-chat.clientHeight,st:Math.round(chat.scrollTop),detached:!chip.isConnected});
      }
      place();
      return new Promise(function(res){
        requestAnimationFrame(function(){ requestAnimationFrame(function(){
          place();
          [150,400,900,1600,2600].forEach(function(ms){ setTimeout(place,ms); });
          setTimeout(function(){ jumping=false; place(); res(chip); }, 2800);
        });});
      });
    });
  }
  if(dp) dp.addEventListener('change',function(){
    if(!dp.value) return;
    var dl=document.getElementById('daylabel');
    var p=dp.value.split('-'); if(dl) dl.textContent=p[2]+'/'+p[1]+'/'+p[0];
    jumpToDate(dp.value).then(function(chip){
      if(chip) window.__lastJump={date:dp.value, chipY:Math.round(chip.getBoundingClientRect().top)};
    });
  });

  /* ---- search ---- */
  var sb=document.getElementById('searchbar'), q=document.getElementById('q'),
      cnt=document.getElementById('qcount'), sbtn=document.getElementById('searchbtn');
  if(sbtn) sbtn.onclick=function(){ sb.classList.toggle('on'); if(sb.classList.contains('on')) setTimeout(function(){q.focus();},30); };
  var xb=document.getElementById('qx');
  if(xb) xb.onclick=function(){ sb.classList.remove('on'); clearHits(); };
  var hits=[],hiIdx=-1;
  function clearHits(){ [].forEach.call(document.querySelectorAll('.row.hit'),function(e){e.classList.remove('hit');}); }
  function jumpRow(el){ var top=el.getBoundingClientRect().top-chat.getBoundingClientRect().top+chat.scrollTop-120; chat.scrollTo({top:Math.max(0,top)}); el.classList.add('hl'); setTimeout(function(){el.classList.remove('hl');},1700); }
  function runSearch(){
    var v=q.value.trim(); if(!v){cnt.textContent='';return;}
    var m=v.match(/^(\d{1,2})[\/\-.](\d{1,2})(?:[\/\-.](\d{2,4}))?$/);
    if(m){
      var d=(+m[1]),mo=(+m[2]),y=m[3]?(+m[3]<100?+m[3]+2000:+m[3]):null;
      var ds=(y||2026)+'-'+('0'+mo).slice(-2)+'-'+('0'+d).slice(-2);
      loadUntil(idxForDate(ds)).then(function(){
        var chip=chat.querySelector('.chip[data-date="'+ds+'"]');
        if(chip){ jumpRow(chip); cnt.textContent='تاريخ'; } else cnt.textContent='مفيش';
      });
      return;
    }
    function find(){
      var needle=v.toLowerCase();
      hits=[].slice.call(chat.querySelectorAll('.row')).filter(function(r){ var t=r.textContent; return t&&t.toLowerCase().indexOf(needle)>=0; });
      hiIdx=-1; clearHits();
      if(!hits.length){ cnt.textContent='0/0'; return; }
      step(1);
    }
    if(hi<TOTAL-1){ loadAllNext().then(find); } else find();
  }
  function step(dir){ if(!hits.length) return; hiIdx=(hiIdx+dir+hits.length)%hits.length; clearHits(); hits[hiIdx].classList.add('hit'); jumpRow(hits[hiIdx]); cnt.textContent=(hiIdx+1)+'/'+hits.length; }
  if(q) q.addEventListener('keydown',function(e){ if(e.key==='Enter'){ e.preventDefault(); if(e.shiftKey) step(-1); else runSearch(); } if(e.key==='Escape'){ sb.classList.remove('on'); } });

  /* ---- lightbox ---- */
  var lb=document.getElementById('lb'), lbc=document.getElementById('lbcontent');
  function closeLb(){ lb.classList.remove('on'); lbc.innerHTML=''; }
  if(lb){ lb.addEventListener('click',function(e){ if(e.target===lb||e.target.className==='close') closeLb(); });
    document.addEventListener('keydown',function(e){ if(e.key==='Escape') closeLb(); });
    document.addEventListener('click',function(e){
      if(!e.target||!e.target.closest) return;
      var img=e.target.closest('.media img'); if(!img) return;
      var kind=img.dataset.kind, src=img.dataset.full;
      if(kind==='video'&&img.dataset.play==='1'){ lbc.innerHTML='<video src="'+src+'" controls autoplay playsinline></video>'; }
      else { lbc.innerHTML='<img src="'+src+'" alt="">'; }
      lb.classList.add('on');
    });
  }

  /* ---- voice notes ---- */
  var cur=null;
  function icon(btn,playing){ btn.innerHTML=playing?'<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 2.5h3v11H4zM9 2.5h3v11H9z"/></svg>':'<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 2.4l9 5.6-9 5.6z"/></svg>'; }
  function fill(wave,p){ var bars=wave.children,n=bars.length,k=Math.round(Math.max(0,Math.min(1,p))*n); for(var i=0;i<n;i++) bars[i].classList.toggle('on',i<k); }
  function fmt(t){ t=Math.max(0,Math.round(t||0)); var m=Math.floor(t/60),s=t%60; return m+':'+(s<10?'0':'')+s; }
  function stopCur(){
    if(!cur) return;
    try{ cur.audio.pause(); }catch(e){}
    icon(cur.btn,false);
    /* leave the elapsed time and waveform frozen where it stopped */
    cur=null;
  }
  function startNote(btn,vn){
    var src=btn.getAttribute('data-src');
    var a=new Audio(); a.preload='auto'; a.src=src;
    a.playbackRate=parseFloat(vn.getAttribute('data-rate')||'1');
    var durEl=vn.querySelector('.dur'), wave=vn.querySelector('.wave');
    var total=durEl?durEl.textContent:'0:00';
    cur={audio:a,btn:btn,vn:vn,wave:wave,durEl:durEl,total:total};
    a.addEventListener('play',function(){ icon(btn,true); vn.classList.remove('err'); });
    a.addEventListener('pause',function(){ icon(btn,false); });
    a.addEventListener('timeupdate',function(){
      if(!(a.currentTime>0)) return;
      var p=a.duration?a.currentTime/a.duration:0;
      if(wave) fill(wave,p);
      if(durEl) durEl.textContent=fmt(a.currentTime);
    });
    a.addEventListener('ended',function(){ icon(btn,false); if(wave) fill(wave,0); if(durEl) durEl.textContent=total; cur=null; });
    a.addEventListener('error',function(){ vn.classList.add('err'); var e=vn.querySelector('.verr'); if(e) e.textContent='مش قادر يشغّل الرسالة الصوتية'; stopCur(); });
    var pr=a.play(); if(pr&&pr.catch) pr.catch(function(){ vn.classList.add('err'); });
  }
  document.addEventListener('click',function(e){
    if(!e.target||!e.target.closest) return;
    var spd=e.target.closest('.vn .spd');
    if(spd){
      var vn0=spd.closest('.vn');
      var r=parseFloat(vn0.getAttribute('data-rate')||'1');
      var nr=r===1?1.5:(r===1.5?2:1);
      vn0.setAttribute('data-rate',nr);
      spd.textContent=nr+'×';
      if(cur&&cur.vn===vn0){ cur.audio.playbackRate=nr; }
      return;
    }
    var btn=e.target.closest('.vn .play'); if(!btn) return;
    var vn=btn.closest('.vn');
    if(cur&&cur.btn===btn){
      if(cur.audio.paused){ cur.audio.play().catch(function(){}); icon(btn,true); }
      else { cur.audio.pause(); icon(btn,false); }
      return;
    }
    stopCur();
    startNote(btn,vn);
  });

  /* ---- seek: horizontal drag only, never blocks vertical scroll ---- */
  (function(){
    var drag=null;
    document.addEventListener('pointerdown',function(e){
      if(!e.target||!e.target.closest) return;
      var wave=e.target.closest('.vn .wave'); if(!wave) return;
      drag={wave:wave,x:e.clientX,y:e.clientY,seeking:false,id:e.pointerId};
    },{passive:true});
    document.addEventListener('pointermove',function(e){
      if(!drag||e.pointerId!==drag.id) return;
      var dx=e.clientX-drag.x, dy=e.clientY-drag.y;
      if(!drag.seeking){
        if(Math.abs(dx)>12 && Math.abs(dx)>Math.abs(dy)*1.5) drag.seeking=true;
        else return;
      }
      e.preventDefault();
      var r=drag.wave.getBoundingClientRect();
      var p=1-((e.clientX-r.left)/r.width);
      p=Math.max(0,Math.min(1,p));
      fill(drag.wave,p);
      if(cur&&cur.wave===drag.wave&&cur.audio.duration){ try{ cur.audio.currentTime=p*cur.audio.duration; }catch(err){} }
    },{passive:false});
    function end(e){ if(drag&&(!e||e.pointerId===drag.id)) drag=null; }
    document.addEventListener('pointerup',end,{passive:true});
    document.addEventListener('pointercancel',end,{passive:true});
    window.addEventListener('blur',function(){ drag=null; });
  })();

  /* ---- boot: open at the newest message ---- */
  function boot(){
    insert(TOTAL-1,false).then(function(){
      pinned=true; pin();
      [50,200,600,1200,2500].forEach(function(t){ setTimeout(function(){ pin(); },t); });
      if(chat.scrollHeight-chat.scrollTop-chat.clientHeight<600 && lo>0) insert(lo-1,true).then(pin);
    });
  }
  window.__dbg={get jump(){return DBG.jump;},get scrolls(){return DBG.scrolls;},get inserts(){return DBG.inserts;},get pinned(){return pinned;},get lo(){return lo;},get hi(){return hi;},get busy(){return busy;},get total(){return TOTAL;},
    loadPrev:function(){return insert(lo-1,true);}};
  boot();
})();
