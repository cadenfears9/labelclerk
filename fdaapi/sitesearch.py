"""Site search for web visitors: query interpretation, the homepage search box markup and script,
and the server-rendered /search/ results page (works without JavaScript).

The /search/ page reads the same SQLite database as the API. It is a website page, so it does not
count against the API's per-key or per-IP call limits."""
import html, json, re
from urllib.parse import urlencode, quote
from . import store, brand

E = lambda s: html.escape(str(s if s is not None else ""), quote=True)
CAS_RE = re.compile(r"^\d{2,7}-\d{2}-\d$")
GRN_RE = re.compile(r"^(?:grn|gras(?:\s+notice)?)\s*(?:no\.?|#)?\s*0*(\d{1,6})$", re.I)
PAGE = 25
MAX_Q = 200

# One-click examples shown under the box. Each was checked against data/fda.db.
EXAMPLES = [("stevia", "stevia"), ("GRN 252", "GRN 252 (stevia, rebaudioside A)"),
            ("57-50-1", "CAS 57-50-1 (sucrose)"), ("tartrazine", "tartrazine (FD&C Yellow No. 5)")]


def interpret(q):
    """Map a visitor's text to store.search arguments. Returns (kind, kwargs, normalized_label)."""
    q = " ".join((q or "").split())[:MAX_Q]
    if CAS_RE.match(q):
        return "cas", {"cas": q}, "CAS " + q
    m = GRN_RE.match(q)
    if m:
        return "grn", {"grn": m.group(1)}, "GRN %06d" % int(m.group(1))
    return "text", {"q": q}, q


def detail_url(r):
    """Label Clerk page for a record, when one exists: GRAS notice pages and CAS substance pages."""
    if r["dataset"] == "GRASNotices":
        return "/gras/%s/" % quote(str(r["record_id"]))
    cas = r.get("cas_number") or ""
    if CAS_RE.match(cas) and not cas.startswith("977"):
        return "/substance/cas/%s/" % cas
    return None


def _titles():
    return {d["dataset"]: d["title"] for d in store.datasets()}


def search_box(input_id="hs-q", value="", heading=True):
    chips = "".join('<li><a href="/search/?%s">%s</a></li>' % (urlencode({"q": q}), E(label)) for q, label in EXAMPLES)
    return (
        '<div class="hs" id="site-search">'
        '<form class="hs-form" role="search" method="get" action="/search/">'
        '<label for="%s">Search by ingredient name, CAS number, GRAS notice number or notifier</label>'
        '<div class="hs-row"><input id="%s" name="q" type="search" value="%s" maxlength="%d" autocomplete="off" spellcheck="false" '
        'placeholder="e.g. stevia, 57-50-1, GRN 252" enterkeyhint="search">'
        '<button class="btn" type="submit">Search</button></div></form>'
        '<p class="hs-ex"><span>Try:</span></p><ul class="hs-chips" aria-label="Example searches">%s</ul>'
        '<div class="hs-out" id="hs-out" hidden><p class="hs-status" id="hs-status" role="status" aria-live="polite"></p>'
        '<ol class="hs-results" id="hs-results"></ol><p class="hs-more" id="hs-more"></p></div>'
        '</div>' % (input_id, input_id, E(value), MAX_Q, chips))


def search_js():
    titles = json.dumps(_titles(), ensure_ascii=False).replace("</", "<\\/")
    return "<script>window.LC_DATASETS=%s;</script>" % titles + SEARCH_JS


def _result_html(r, titles):
    name = r["substance_name"] or r["record_id"]
    du = detail_url(r)
    title = ('<a href="%s">%s</a>' % (E(du), E(name))) if du else E(name)
    meta = [E(titles.get(r["dataset"], r["dataset"]))]
    if r["dataset"] == "GRASNotices":
        meta.append("GRN %06d" % int(r["record_id"]))
    elif r["dataset"] in ("FCN", "FCN-no-longer-effective", "ENV-FCN"):
        meta.append("FCN %s" % E(r["record_id"]))
    if r.get("cas_number"):
        meta.append("CAS " + E(r["cas_number"]))
    if r.get("notifier"):
        meta.append("Notifier: " + E(r["notifier"]))
    status = ('<p class="hs-st"><span>FDA status:</span> %s</p>' % E(r["status"])) if r.get("status") else ""
    links = []
    if du:
        links.append('<a href="%s">Label Clerk record%s</a>' % (E(du), '<span class="sr"> for %s</span>' % E(name)))
    if r.get("source_url"):
        links.append('<a href="%s">FDA source%s</a>' % (E(r["source_url"]), '<span class="sr"> for %s</span>' % E(name)))
    return ('<li class="hs-r"><p class="hs-name">%s</p><p class="hs-meta">%s</p>%s%s</li>' %
            (title, " &middot; ".join(meta), status, ('<p class="hs-links">%s</p>' % " &middot; ".join(links)) if links else ""))


def results_page(shell, qs):
    """shell(title, desc, body, path) -> full HTML page using the site's header, footer and styles."""
    q = " ".join((qs.get("q") or "").split())[:MAX_Q]
    try:
        offset = max(0, int(qs.get("offset") or 0))
    except ValueError:
        offset = 0
    offset = min(offset, 100000)
    titles = _titles()
    out = []
    if not q:
        out.append('<p>Enter an ingredient name, CAS number, GRAS notice number or notifier above.</p>')
        title = "Search | " + brand.NAME
    else:
        kind, kw, label = interpret(q)
        data = store.search(limit=PAGE, offset=offset, **kw)
        total, rows = data["total"], data["results"]
        if total == 0 and kind == "text":
            out.append('<p class="hs-status" role="status">No records matched <strong>%s</strong>. Try a shorter or different name, a CAS number such as 57-50-1, or a GRAS notice number such as GRN 252.</p>' % E(q))
        elif total == 0:
            out.append('<p class="hs-status" role="status">No records matched <strong>%s</strong>.</p>' % E(label))
        else:
            first, last = offset + 1, offset + len(rows)
            what = " for <strong>%s</strong>" % E(label)
            if kind == "text" and label != q:
                what = " for <strong>%s</strong>" % E(q)
            if rows:
                out.append('<p class="hs-status" role="status">%s record%s for <strong>%s</strong>. Showing %s&ndash;%s.</p>' %
                           (f"{total:,}", "" if total == 1 else "s", E(q), f"{first:,}", f"{last:,}"))
            else:
                out.append('<p class="hs-status" role="status">No more results for <strong>%s</strong>.</p>' % E(label))
            out.append('<ol class="hs-results" start="%d">%s</ol>' % (offset + 1, "".join(_result_html(r, titles) for r in rows)))
            nav = []
            if offset > 0:
                nav.append('<a href="/search/?%s" rel="prev">Previous results</a>' % urlencode({"q": q, "offset": max(0, offset - PAGE)}))
            if offset + len(rows) < total:
                nav.append('<a href="/search/?%s" rel="next">Next results</a>' % urlencode({"q": q, "offset": offset + PAGE}))
            if nav:
                out.append('<p class="hs-more">%s</p>' % " &middot; ".join(nav))
        title = "%s: search results | %s" % (q, brand.NAME)
    body = ('<div class="wrap page hs-page"><h1>Search</h1>%s<section class="hs-server" aria-label="Search results">%s</section>'
            '<p class="note">Results come from Label Clerk\'s unofficial copy of FDA\'s public inventories. Confirm anything important against the linked FDA source. '
            'For programmatic access, use the <a href="/docs/">REST API</a> or the MCP server; a <a href="/#free-key">free key</a> gives 1,000 calls a month.</p></div>'
            % (search_box("sp-q", q), "".join(out)))
    body += search_js()
    return shell(title, "Search Label Clerk's unofficial copy of 18 FDA food ingredient and packaging inventories by name, CAS number, GRAS notice number or notifier.", body, "/search/")


SEARCH_JS = r"""<script>
(function(){
var box=document.getElementById('site-search');if(!box||!window.fetch)return;
var f=box.querySelector('form'),inp=f.querySelector('input[name=q]'),out=document.getElementById('hs-out'),st=document.getElementById('hs-status'),list=document.getElementById('hs-results'),more=document.getElementById('hs-more');
var T=window.LC_DATASETS||{},PAGE=25,seq=0,CAS=/^\d{2,7}-\d{2}-\d$/,GRN=/^(?:grn|gras(?:\s+notice)?)\s*(?:no\.?|#)?\s*0*(\d{1,6})$/i;
function el(tag,cls,txt){var e=document.createElement(tag);if(cls)e.className=cls;if(txt!=null)e.textContent=txt;return e;}
function link(href,txt,sr){var a=el('a',null,txt);a.href=href;if(sr){var s=el('span','sr',' for '+sr);a.appendChild(s);}return a;}
function pad(n){n=String(n);while(n.length<6)n='0'+n;return n;}
function interp(q){q=q.replace(/\s+/g,' ').trim().slice(0,200);var m;if(CAS.test(q))return{kind:'cas',p:'cas='+encodeURIComponent(q),label:'CAS '+q};m=GRN.exec(q);if(m)return{kind:'grn',p:'grn='+encodeURIComponent(m[1]),label:'GRN '+pad(parseInt(m[1],10))};return{kind:'text',p:'q='+encodeURIComponent(q),label:q};}
function detail(r){if(r.dataset==='GRASNotices')return '/gras/'+encodeURIComponent(r.record_id)+'/';var c=r.cas_number||'';if(CAS.test(c)&&c.indexOf('977')!==0)return '/substance/cas/'+c+'/';return null;}
function fmt(n){return Number(n).toLocaleString('en-US');}
function clear(){list.textContent='';more.textContent='';}
function show(){out.hidden=false;}
function render(r){var li=el('li','hs-r'),name=r.substance_name||r.record_id,du=detail(r),p=el('p','hs-name');
if(du)p.appendChild(link(du,name));else p.textContent=name;li.appendChild(p);
var meta=[T[r.dataset]||r.dataset];if(r.dataset==='GRASNotices')meta.push('GRN '+pad(parseInt(r.record_id,10)));else if(r.dataset==='FCN'||r.dataset==='FCN-no-longer-effective'||r.dataset==='ENV-FCN')meta.push('FCN '+r.record_id);
if(r.cas_number)meta.push('CAS '+r.cas_number);if(r.notifier)meta.push('Notifier: '+r.notifier);li.appendChild(el('p','hs-meta',meta.join(' \u00b7 ')));
if(r.status){var s=el('p','hs-st');s.appendChild(el('span',null,'FDA status: '));s.appendChild(document.createTextNode(' '+r.status));li.appendChild(s);}
var ls=el('p','hs-links');if(du)ls.appendChild(link(du,'Label Clerk record',name));if(r.source_url){if(du)ls.appendChild(document.createTextNode(' \u00b7 '));ls.appendChild(link(r.source_url,'FDA source',name));}
if(ls.childNodes.length)li.appendChild(ls);return li;}
function limited(j){clear();st.textContent='';var p=el('span',null,'The free search limit for visitors without a key has been reached for now (30 searches a day per network). ');st.appendChild(p);
st.appendChild(link('/#free-key','Get a free key'));st.appendChild(document.createTextNode(' for 1,000 API calls a month, or see '));st.appendChild(link('/billing/plans/','Pro and Team plans'));st.appendChild(document.createTextNode('.'));show();}
function run(q,offset,push){var my=++seq,it=interp(q);show();clear();
if(!it.label){st.textContent='Enter an ingredient name, CAS number, GRAS notice number or notifier.';return;}
st.textContent='Searching\u2026';
fetch('/v1/substances?'+it.p+'&limit='+PAGE+'&offset='+offset,{headers:{'Accept':'application/json'}}).then(function(r){return r.json().then(function(j){return{code:r.status,j:j};},function(){return{code:r.status,j:{}};});}).then(function(res){
if(my!==seq)return;
if(res.code===429){limited(res.j);return;}
if(res.code!==200){st.textContent=(res.j&&res.j.error)||'The search could not be completed. Try again in a minute.';return;}
var j=res.j,total=j.total||0,rows=j.results||[];
if(!total){st.textContent='';st.appendChild(document.createTextNode('No records matched '));st.appendChild(el('strong',null,it.label));st.appendChild(document.createTextNode(it.kind==='text'?'. Try a shorter or different name, a CAS number such as 57-50-1, or a GRAS notice number such as GRN 252.':'.'));}
else if(!rows.length){st.textContent='No more results for '+it.label+'.';}
else{st.textContent=fmt(total)+' record'+(total===1?'':'s')+' for '+it.label+'. Showing '+fmt(offset+1)+'\u2013'+fmt(offset+rows.length)+'.';list.start=offset+1;rows.forEach(function(r){list.appendChild(render(r));});
if(offset>0){var pv=el('button','btn ghost','Previous results');pv.type='button';pv.addEventListener('click',function(){run(q,Math.max(0,offset-PAGE),false);});more.appendChild(pv);}
if(offset+rows.length<total){var nx=el('button','btn ghost','Next results');nx.type='button';nx.addEventListener('click',function(){run(q,offset+PAGE,false);});more.appendChild(nx);}}
if(push&&window.history&&history.replaceState){try{history.replaceState(null,'','/search/?'+(offset?'offset='+offset+'&':'')+'q='+encodeURIComponent(q));}catch(e){}}
}).catch(function(){if(my===seq)st.textContent='The search could not be completed. Check your connection and try again.';});}
f.addEventListener('submit',function(ev){ev.preventDefault();run(inp.value,0,true);});
var chips=box.querySelectorAll('.hs-chips a');for(var i=0;i<chips.length;i++){(function(a){a.addEventListener('click',function(ev){if(ev.metaKey||ev.ctrlKey||ev.shiftKey||ev.button)return;ev.preventDefault();var q=new URL(a.href,location.href).searchParams.get('q')||'';inp.value=q;run(q,0,true);});})(chips[i]);}
function hideServer(){var sv=document.querySelector('.hs-server');if(sv)sv.hidden=true;}
f.addEventListener('submit',hideServer);
for(var k=0;k<chips.length;k++)chips[k].addEventListener('click',function(ev){if(!(ev.metaKey||ev.ctrlKey||ev.shiftKey||ev.button))hideServer();});
})();
</script>"""
