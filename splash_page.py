"""Splash survivor helper -- served at /survivor/splash.

Chris and Mark's two entries in a 2-picks-a-week Splash survivor contest: what
each entry has used, what it has left, its most likely path through week 18,
and this week's board. Numbers come from /data/splash (splash.py).
"""

from survivor_core import shell

EXTRA_CSS = """<style>
.sstat{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));
  gap:.6rem;margin:.8rem 0 1rem}
.sstat .c{background:var(--panel);border:1px solid var(--line);border-radius:10px;
  padding:.7rem .85rem;box-shadow:var(--shadow)}
.sstat .lab{color:var(--dim);font-size:.6rem;font-weight:900;letter-spacing:.06em;
  text-transform:uppercase}
.sstat .val{font-size:1.4rem;font-weight:900;line-height:1.15;margin-top:.1rem}
.sgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.8rem;margin:.6rem 0 1.2rem}
@media (max-width:640px){.sgrid{grid-template-columns:1fr}}
.sbox{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:.8rem .9rem}
.sbox h3{font-size:.74rem;letter-spacing:.06em;text-transform:uppercase;margin:0 0 .5rem}
.now{display:flex;gap:.5rem;margin-bottom:.5rem}
.now .pk{flex:1;border:2px solid var(--up);border-radius:8px;padding:.5rem .6rem}
.now .pk b{font-size:1.3rem;display:block}
.now .pk span{font-size:.7rem;color:var(--dim)}
.wk{font-size:.7rem;color:var(--dim);margin-bottom:.4rem}
table.sp{width:100%;border-collapse:collapse}
table.sp th{text-align:left;font-size:.6rem;letter-spacing:.06em;text-transform:uppercase;
  color:var(--dim);padding:.3rem .35rem;border-bottom:1px solid var(--line)}
table.sp td{padding:.3rem .35rem;border-bottom:1px solid var(--line);font-size:.76rem;font-weight:700}
table.sp td.n{text-align:right;font-variant-numeric:tabular-nums}
tr.inplan td{background:rgba(46,204,113,.09)}
.won{color:var(--up);font-weight:900}.lost{color:var(--down);font-weight:900}
.plan{color:var(--dim);font-style:italic}
.chips span{display:inline-block;font-size:.66rem;font-weight:800;padding:.12rem .38rem;
  margin:.1rem .12rem .1rem 0;border:1px solid var(--line);border-radius:4px}
.chips span.x{text-decoration:line-through;color:var(--dim)}
.sscroll{overflow-x:auto;-webkit-overflow-scrolling:touch;max-width:100%}
.sscroll table.sp{min-width:520px}
.snote{color:var(--dim);font-size:.7rem;line-height:1.6;max-width:72ch}
</style>
"""

CONTENT = """
<div class="hero">
  <h1>Splash <em>Survivor</em></h1>
  <p id="sname">Loading&hellip;</p>
  <div class="countdown" id="sdead"></div>
</div>

<section>
  <div class="sstat" id="sstat"></div>
  <h2>This <em>week</em></h2>
  <p class="snote">The two picks each entry should make this week (shaded), and every other
  team it still has, with its chance to win. The picks come from the plan below: the
  most likely way for that entry to win all 10 remaining games, so a strong team is
  sometimes saved for a later week where it is needed more.</p>
  <div class="sgrid" id="snow"></div>
  <h2>The plan to <em>week 18</em></h2>
  <div id="splan"></div>
  <h2>Teams <em>left</em></h2>
  <div class="sgrid" id="sleft"></div>
  <p class="snote" id="snotes"></p>
</section>

<p class="footnote">
<b>How the numbers are made:</b> each team's chance to win is the sportsbooks' moneyline with
the bookmaker's margin taken out (look-ahead lines for later weeks), refreshed as the
lines move. The plan is worked out exactly, not guessed: of every way to use the teams an
entry has left, it is the one most likely to win all of them.
<div class="rg"><span>21+.</span> Informational only, not financial or betting advice.
If gambling is a problem, call <span>1-800-GAMBLER</span>.</div>
</p>
"""

PAGE_JS = """
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,function(m){
  return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[m];});}
function pct(p,d){return p==null?'&ndash;':(p*100).toFixed(d==null?0:d)+'%';}

function renderSplash(d){
  document.getElementById('sname').textContent=d.contest+' \\u2014 '+d.rules;
  document.getElementById('sdead').textContent=(d.deadline||'')+
    (d.first_week?' \\u00b7 now picking week '+d.first_week:'');
  var alive=d.entries.filter(function(e){return e.alive;}).length;
  var f=d.field||{};
  var stat=[['Our entries alive',alive+' / '+d.entries.length],
    ['Field alive',(f.alive||'?')+' / '+(f.entered||'?')+' <span style="font-size:.7rem;color:var(--dim)">(wk '+esc(f.as_of_week)+')</span>'],
    ['Prize','$'+Number(d.prize).toLocaleString()],
    ['At least one of ours to the end',pct(d.at_least_one,1)]];
  document.getElementById('sstat').innerHTML=stat.map(function(s){
    return '<div class="c"><div class="lab">'+s[0]+'</div><div class="val">'+s[1]+'</div></div>';}).join('');

  var wk=d.first_week;
  document.getElementById('snow').innerHTML=d.entries.map(function(e){
    if(!e.alive)return '<div class="sbox"><h3>'+esc(e.name)+'</h3><b class="lost">Out</b></div>';
    var h='<div class="sbox"><h3>'+esc(e.name)+' &middot; week '+esc(wk)+'</h3>';
    var made=e.history.filter(function(x){return x.week===wk;})[0];
    if(made)return h+'<div class="now">'+made.teams.map(function(tm,j){
        var r=made.won[j];
        return '<div class="pk"><b>'+esc(tm)+'</b><span>'+(r===true?'won &#10003;':r===false?'lost &#10007;':'picked')+'</span></div>';
      }).join('')+'</div><div class="wk">Picked. Next up: week '+(wk+1)+' in the plan below.</div></div>';
    var now=e.best&&e.best.weeks.length&&e.best.weeks[0].week===wk?e.best.weeks[0]:null;
    var both=now?now.picks[0].p*now.picks[1].p:null;
    if(now){
      h+='<div class="now">'+now.picks.map(function(p){
        return '<div class="pk"><b>'+esc(p.team)+'</b><span>vs '+esc(p.opp)+' &middot; '+pct(p.p)+' to win</span></div>';
      }).join('')+'</div><div class="wk">Both win: '+pct(both)+'</div>';
    }
    h+='<table class="sp"><tr><th>Team</th><th>Opponent</th><th class="n">Win</th></tr>'+
      e.board.map(function(b){
        return '<tr'+(b.in_plan?' class="inplan"':'')+'><td>'+esc(b.team)+'</td><td>'+esc(b.opp)+
          '</td><td class="n">'+pct(b.p)+'</td></tr>';}).join('')+'</table></div>';
    return h;
  }).join('');

  var weeks={};
  d.entries.forEach(function(e,i){
    e.history.forEach(function(h){(weeks[h.week]=weeks[h.week]||{})[i]={hist:h};});
    if(e.best)e.best.weeks.forEach(function(w){(weeks[w.week]=weeks[w.week]||{})[i]={plan:w};});
  });
  var t='<div class="sscroll"><table class="sp"><tr><th>Week</th>'+d.entries.map(function(e){
    return '<th>'+esc(e.name)+'</th>';}).join('')+'</tr>';
  Object.keys(weeks).map(Number).sort(function(a,b){return a-b;}).forEach(function(w){
    t+='<tr><td>'+w+'</td>'+d.entries.map(function(e,i){
      var c=weeks[w][i];
      if(!c)return '<td></td>';
      if(c.hist)return '<td>'+c.hist.teams.map(function(tm,j){
        var r=c.hist.won[j];
        return '<span class="'+(r===true?'won':r===false?'lost':'')+'">'+esc(tm)+
          (r===true?' &#10003;':r===false?' &#10007;':'')+'</span>';}).join(', ')+'</td>';
      return '<td class="plan">'+c.plan.picks.map(function(p){
        return esc(p.team)+' <span style="font-size:.66rem">'+pct(p.p)+' v '+esc(p.opp)+'</span>';}).join(', ')+'</td>';
    }).join('')+'</tr>';
  });
  t+='<tr><td>To the end</td>'+d.entries.map(function(e){
    return '<td><b>'+(e.best?pct(e.best.p,1):'&ndash;')+'</b></td>';}).join('')+'</tr></table></div>';
  document.getElementById('splan').innerHTML=t;

  document.getElementById('sleft').innerHTML=d.entries.map(function(e){
    return '<div class="sbox"><h3>'+esc(e.name)+' &middot; '+e.available.length+' left</h3><div class="chips">'+
      e.available.map(function(x){return '<span>'+esc(x)+'</span>';}).join('')+
      e.used.map(function(x){return '<span class="x">'+esc(x)+'</span>';}).join('')+'</div></div>';
  }).join('');

  var notes=[];
  if((d.never_against||[]).length)notes.push('No picks against '+d.never_against.join(', ')+
    ' (Mark\u2019s team) in any week. That costs a little; the boards leave those games out.');
  notes=notes.concat(['Grey italic = planned, not picked yet. The plan updates itself as the lines move and as results come in.',
    'Week 18 is the shakiest: teams that have clinched rest their starters, so those numbers can swing a lot late in the week.',
    'Only Sunday and Monday games are counted, since picks lock Sunday 1:00 PM ET. Left out: '+
      (d.off_slate||[]).map(function(o){return 'wk '+o.week+' '+o.game;}).join(', ')+'.']);
  if(d.both!=null)notes.push('Both entries get through: '+pct(d.both,1)+'. They share several picks, so a single upset can '+
    'knock out both. Splitting them up (best combination found) moves the chance that at least one gets through from '+
    pct(d.at_least_one,1)+' to '+pct(d.alt_at_least_one,1)+', at the cost of a lower chance for each one.');
  document.getElementById('snotes').innerHTML=notes.map(esc).join('<br>');
}

function loadSplash(){
  fetch('/data/splash').then(function(r){return r.json();}).then(renderSplash)
    .catch(function(){document.getElementById('sname').textContent='Could not load the entries.';});
}
function renderAll(){loadSplash();}
loadSplash();
"""

SPLASH_HTML = shell(
    title="ClosingLine — Splash survivor",
    description="Two-picks-a-week survivor: used teams, teams left, and the most likely path to week 18.",
    nav_active="/survivor/splash",
    head_extra=EXTRA_CSS,
    body_html=CONTENT,
    page_js=PAGE_JS,
)
