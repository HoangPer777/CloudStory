"""Browser test with intercepted API. Requires Node Playwright on NODE_PATH and Chrome."""
import json
import os
import subprocess
import unittest
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')
from fastapi.testclient import TestClient
import cloudstory.api as api


class BrowserTest(unittest.TestCase):
    def test_mock_console(self):
        eid = str(uuid4())
        auth = ('owner', 'browser-test-only-' * 3)
        config = replace(api.settings, review_token=auth[1], live_enabled=True)
        client = TestClient(api.app, base_url='http://localhost')
        with patch.object(api, 'settings', config), patch.object(api, 'repo') as repo:
            repo.auto_run.return_value = {'policy': {'stop_usd':'0.50', 'panels':5, 'version':'auto-episode/v1'}}
            create = client.get('/auto-run', auth=auth)
            monitor = client.get('/auto-run/'+eid, auth=auth)
        data = dict(create=create.text, monitor=monitor.text, eid=eid, csp=create.headers['content-security-policy'])
        subprocess.run(['node', '-e', BROWSER], input=json.dumps(data), text=True, check=True, timeout=50)


BROWSER = r'''
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
const {create,monitor,eid,csp}=JSON.parse(require('fs').readFileSync(0,'utf8'));
(async()=>{
  const zip=Buffer.from('504b0506'+'00'.repeat(18),'hex');
  const browser=await chromium.launch({channel:'chrome'});
  const server=require('node:http').createServer((req,res)=>{
    if(req.url!==`/episodes/${eid}/artifacts/bundle`){res.writeHead(404);res.end();return;}
    res.writeHead(200,{'Content-Type':'application/zip','Content-Disposition':'attachment; filename="episode.zip"'});
    res.end(zip);
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const origin=`http://127.0.0.1:${server.address().port}`;
  try {
    const page=await browser.newPage(); page.setDefaultTimeout(5000);
    const errors=[], posts=[]; let cancel;
    page.on('pageerror',e=>errors.push(e.message));
    const state={theme:'Mây',revision:1,provider:'pipeline_mock',auto_run:{cancel_requested:false},
      status:'QUEUED',current_stage:'GENERATE:story',artifacts:[],approvals:[],known_cost_usd:0,panels_qc_complete:0};
    await page.route('**/*',route=>{
      const req=route.request(),path=new URL(req.url()).pathname;
      if(path.startsWith('/auto-run')) return route.fulfill({body:path==='/auto-run'?create:monitor,
        contentType:'text/html; charset=utf-8',headers:{'Content-Security-Policy':csp}});
      if(path==='/api/v1/episodes/run'){
        posts.push([req.headers()['idempotency-key'],req.postDataJSON()]);
        if(posts.length===1) return route.abort();
        return route.fulfill({status:202,json:{episode_id:eid}});
      }
      if(path===`/episodes/${eid}`) return route.fulfill({json:state});
      if(path===`/api/v1/episodes/${eid}/run/cancel`){cancel=req.postDataJSON();state.status='CANCELLED';return route.fulfill({status:202,json:{}});}
      if(req.url()===`${origin}/episodes/${eid}/artifacts/bundle`) return route.continue();
      return route.abort();
    });
    await page.goto(origin+'/auto-run');
    assert(await page.isDisabled('#start'));
    await page.fill('#theme','Mây');
    for(const n of ['0','0.51']){await page.fill('#stop_usd',n);assert(await page.isDisabled('#start'));}
    await page.fill('#stop_usd','0.50'); await page.check('[value=live]');assert(await page.isDisabled('#start'));
    for(const name of ['confirm_paid','data_consent','accept_soft_overrun']) await page.check(`[name=${name}]`);
    assert(await page.isEnabled('#start'));
    page.once('dialog',dialog=>dialog.dismiss()); await page.click('#start');
    assert.equal(posts.length,0); await page.check('[value=mock]');
    await page.evaluate(()=>{const b=document.querySelector('#start'); b.click();b.click()});
    await page.waitForSelector('#error:not(:empty)');assert.equal(posts.length,1);
    await page.click('#start'); await page.waitForSelector('#steps .active');
    assert.deepEqual(posts[0],posts[1]); assert(posts[0][0]);
    assert.deepEqual(posts[0][1],{theme:'Mây',mode:'mock',approval_mode:'auto',stop_usd:'0.50',budget_mode:'stop-between-calls',confirm_paid:false,data_consent:false,accept_soft_overrun:false});
    const count=await page.locator('#logs li').count(); await page.click('#refresh');await page.waitForSelector('#refresh:enabled');
    assert.equal(await page.locator('#logs li').count(),count);
    state.artifacts=[{kind:'story',revision:1,sha256:'abc'},{kind:'story_qc',revision:1,content:{passed:true}}];
    state.approvals=[{kind:'story',revision:1,sha256:'abc'}];
    state.current_stage='GENERATE:panel_03'; await page.waitForSelector('#stage:has-text("03")');
    assert.equal(await page.locator('#steps .done').count(),3);
    await page.setViewportSize({width:390,height:844});await page.reload();await page.waitForSelector('#steps .active');
    assert.equal(posts.length,2);assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    await page.click('#cancel');await page.click('#cancelForm button:last-child');await page.waitForSelector('#status:has-text("CANCELLED")');
    assert(cancel.confirm_cancel && cancel.reason);
    for(const status of ['UNKNOWN','BLOCKED_CONFIG','BLOCKED_CONTENT','BLOCKED_COST','COMPLETE']){
      state.status=status;state.download_url=`/episodes/${eid}/artifacts/bundle`;
      state.auto_run.stopped_reason=status==='BLOCKED_CONFIG'?'AUTO_KEY_FINGERPRINT_MISSING':null;
      await page.click('#refresh');await page.waitForSelector(`#status:has-text("${status}")`);
      assert.equal(await page.isVisible('#zip'),status==='COMPLETE');assert(await page.isDisabled('#cancel'));
      if(status==='BLOCKED_CONFIG') assert.match(await page.textContent('#reason'),/SHA256/);
    }
    const [download]=await Promise.all([page.waitForEvent('download'),page.click('#zip')]);
    assert.equal(await download.failure(),null);assert.deepEqual(errors,[]);
    assert.deepEqual(require('fs').readFileSync(await download.path()),zip);
  } finally {server.close();await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1});
'''
