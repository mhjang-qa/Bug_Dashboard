"""Mocked browser checks: never sends a live credential or dispatch."""
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import re
import sys
from playwright.sync_api import sync_playwright
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
import generate_defect_dashboard as g
raw=(ROOT/'defect_dashboard_embed.html').read_text();data=json.loads(re.search(r'<script id="dashboard-data" type="application/json">(.*?)</script>',raw,re.S)[1])
html=g.build_html(data);data['generatedAt']=(datetime.fromisoformat(data['generatedAt'])+timedelta(minutes=5)).isoformat();data['sources']['defects']['syncedAt']=data['generatedAt'];fresh=g.build_html(data)
TOKEN='browser-test-token-do-not-store';URL='https://qa-sync.test/dashboard.html'
with sync_playwright() as p:
 b=p.chromium.launch()
 for scenario in ('failure','success','unauthorized','automatic'):
  context=b.new_context(viewport={'width':1390,'height':860});page=context.new_page();errors=[];requests=[];calls={'dispatch':0,'list':0}
  page.on('pageerror',lambda e:errors.append(str(e)));page.on('request',lambda r:requests.append(r.url))
  page.add_init_script('window.__intervals=[];window.setInterval=(cb,ms)=>{window.__intervals.push({cb,ms});return window.__intervals.length;};window.clearInterval=(id)=>{};')
  page.route('https://qa-sync.test/**',lambda route:route.fulfill(status=200,content_type='text/html',body=fresh if 'check=' in route.request.url else html))
  def github(route):
   req=route.request;h={'Access-Control-Allow-Origin':'*','Access-Control-Allow-Methods':'GET,POST,OPTIONS','Access-Control-Allow-Headers':'authorization,content-type,accept,x-github-api-version'}
   if req.method=='OPTIONS':route.fulfill(status=204,headers=h);return
   if scenario=='unauthorized':route.fulfill(status=401,headers=h,json={'message':'Bad credentials'});return
   if req.method=='POST':calls['dispatch']+=1;route.fulfill(status=204,headers=h);return
   if '/runs?' in req.url:
    calls['list']+=1;runs=[] if calls['list']==1 else [{'id':123,'event':'workflow_dispatch','head_branch':'main','created_at':datetime.now(timezone.utc).isoformat()}]
    route.fulfill(status=200,headers=h,json={'workflow_runs':runs});return
   if req.url.endswith('/jobs'):route.fulfill(status=200,headers=h,json={'jobs':[{'steps':[{'name':'Run unified sync','conclusion':'failure'}]}]});return
   route.fulfill(status=200,headers=h,json={'status':'completed','conclusion':scenario})
  page.route('https://api.github.com/**',github);page.goto(URL);page.wait_for_selector('#summary .card')
  assert page.locator('link[rel="icon"]').get_attribute('href').startswith('data:image/svg+xml,')
  assert not any('/favicon.ico' in r for r in requests)
  if scenario=='automatic':
   page.evaluate('window.__intervals.find(i=>i.ms===300000).cb()');page.wait_for_url('**/*check=*');assert page.evaluate('DATA.generatedAt')==data['generatedAt']
  else:
   page.locator('#syncButton').click();page.locator('#syncTokenInput').fill(TOKEN);page.locator('#syncSubmitButton').click()
   if scenario=='failure':
    page.wait_for_function('document.getElementById("syncStatus").textContent.includes("동기화 실행 실패")')
    assert 'Run unified sync' in page.locator('#syncStatus').inner_text();assert page.locator('#syncStatus a').get_attribute('href').endswith('/123')
    assert page.locator('#syncSubmitButton').is_enabled();assert page.evaluate('window.__intervals.filter(i=>i.ms===20000).length')==0
   elif scenario=='unauthorized':
    page.wait_for_function('document.getElementById("syncStatus").textContent.includes("토큰이 만료")');assert page.locator('#syncSubmitButton').is_enabled();assert calls['dispatch']==0
   else:
    page.wait_for_function('window.__intervals.some(i=>i.ms===20000)');page.evaluate('window.__intervals.find(i=>i.ms===20000).cb()');page.wait_for_url('**/*check=*');assert page.evaluate('DATA.generatedAt')==data['generatedAt']
   assert calls['dispatch']==(0 if scenario=='unauthorized' else 1)
   assert page.locator('#syncTokenInput').input_value()=='';assert TOKEN not in page.evaluate('JSON.stringify(sessionStorage)+JSON.stringify(localStorage)');assert TOKEN not in page.content()
  assert not errors,errors
  print('PASS',scenario,flush=True);context.close()
 b.close()
