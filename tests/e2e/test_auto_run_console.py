"""Browser test with intercepted API. Requires Node Playwright on NODE_PATH and Chrome."""
import json
import os
import subprocess
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault('CLOUDSTORY_DATABASE_URL', 'postgresql://test:test@127.0.0.1/cloudstory_test')
os.environ.setdefault('CLOUDSTORY_REVIEW_TOKEN', 'test-only-review-token-at-least-32')
from fastapi.testclient import TestClient

from cloudstory import api


class BrowserTest(unittest.TestCase):
    def test_v22_one_click_reader_and_approval(self):
        from cloudstory.story.story_writer import mock_package
        eid = str(uuid4())
        auth = ('owner', 'browser-test-only-' * 3)
        config = replace(api.settings, review_token=auth[1], live_enabled=True)
        sample = mock_package('Mây', 'AUTO')
        contents = {'story': sample['story'], 'direction': sample['direction'], 'final': {'publication': 'NOT_PUBLISHED'},
                    **{f'render_{n:02d}': {} for n in range(1, 6)}}
        row = {'id': eid, 'provider': 'pipeline_mock', 'revision': 1, 'theme': 'Mây',
               'auto_run': {'stopped_reason': None}, 'current_stage': 'OWNER_REVIEW', 'panels_qc_complete': 5,
               'known_cost_usd': 0, 'cost_unknown': False, 'status': 'AWAITING_FINAL_APPROVAL',
               'artifacts': [{'revision': 1, 'kind': key, 'sha256': 'a'*64, 'content': value}
                             for key, value in contents.items()],
               'reader_url': f'/api/v2/episodes/{eid}/reader.pdf', 'reader_ready': True, 'download_url': None,
               'operations': [], 'approvals': [], 'policy_version': 'auto-episode/v2', 'pipeline': '2.2'}
        with TestClient(api.app, base_url='http://localhost') as client, patch.object(api, 'settings', config), \
                patch.object(api, 'repo') as repo:
            repo.list.return_value = [row]
            repo.live_activity.return_value = None
            home = client.get('/review', auth=auth)
            create = client.get('/auto-run-v2', auth=auth)
            repo.live_activity.return_value = dict(running=1, reviewing=1)
            busy = client.get('/auto-run-v2', auth=auth)
            repo.auto_run.return_value = {'policy_version': 'auto-episode/v2', 'expires_at': datetime.now(timezone.utc),
                                          'policy': {'pipeline': '2.2', 'stop_usd': '0.50', 'creative_mode': 'AUTO'}}
            repo.get.return_value = row
            monitor = client.get('/auto-run-v2/'+eid, auth=auth)
            row.update(status='COMPLETE', current_stage='COMPLETE', download_url=f'/episodes/{eid}/artifacts/bundle',
                       approvals=[{'kind': 'final', 'revision': 1, 'sha256': 'a'*64, 'source': 'manual', 'actor': 'owner'}])
            done = client.get('/auto-run-v2/'+eid, auth=auth)
        for response in (home, create, monitor, done):
            self.assertEqual(response.status_code, 200)
        data = {'home': home.text, 'create': create.text, 'busy': busy.text, 'monitor': monitor.text, 'done': done.text,
                'eid': eid, 'csp': create.headers['content-security-policy']}
        subprocess.run(['node', '-e', DIRECTED_BROWSER], input=json.dumps(data), text=True, check=True, timeout=50)

    def test_mock_console(self):
        eid = str(uuid4())
        auth = ('owner', 'browser-test-only-' * 3)
        config = replace(api.settings, review_token=auth[1], live_enabled=True)
        client = TestClient(api.app, base_url='http://localhost')
        with patch.object(api, 'settings', config), patch.object(api, 'repo') as repo:
            repo.auto_run.return_value = {'policy': {'stop_usd':'0.50', 'panels':5, 'version':'auto-episode/v1'}}
            create = client.get('/auto-run', auth=auth)
            monitor = client.get('/auto-run/'+eid, auth=auth)
        data = {'create': create.text, 'monitor': monitor.text, 'eid': eid, 'csp': create.headers['content-security-policy']}
        subprocess.run(['node', '-e', BROWSER], input=json.dumps(data), text=True, check=True, timeout=50)


DIRECTED_BROWSER = r'''
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const {home,create,busy,monitor,done,eid,csp}=JSON.parse(require('fs').readFileSync(0,'utf8'));
(async()=>{
  const browser=await chromium.launch({channel:'chrome'});
  try {
    const page=await browser.newPage({viewport:{width:375,height:810}});
    page.setDefaultTimeout(6000);
    const origin='http://127.0.0.1:8881', review='/auto-run-v2/'+eid, errors=[], posts=[], approvals=[];
    let approved=false, occupied=false;
    page.on('pageerror',e=>errors.push(e.message));
    page.on('console',m=>{if(m.text().includes('Content Security Policy')) errors.push(m.text())});
    await page.route('**/*',r=>{
      const req=r.request(),path=new URL(req.url()).pathname;
      if(['/review','/auto-run-v2',review].includes(path)){
        const body=path==='/review'?home:path==='/auto-run-v2'?(occupied?busy:create):approved?done:monitor;
        return r.fulfill({body,contentType:'text/html; charset=utf-8',headers:{'Content-Security-Policy':csp}});
      }
      if(path==='/api/v2/episodes/run'){
        posts.push([req.headers()['idempotency-key'],req.postDataJSON()]);
        if(posts.length===1) return r.abort();
        return r.fulfill({status:202,json:{episode_id:eid,review_url:review}});
      }
      if(path===`/api/v2/episodes/${eid}/approve-final`){
        approvals.push(req.postDataJSON());approved=true;
        return r.fulfill({status:202,json:{approval:'recorded'}});
      }
      if(path.startsWith(`/episodes/${eid}/artifacts/render_`)){
        return r.fulfill({contentType:'image/png',body:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=','base64')});
      }
      errors.push(path);return r.abort();
    });
    const fits=async()=>assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    await page.goto(origin+'/review');await fits();
    assert.equal(await page.getAttribute('.episode-row','href'),review);
    await page.evaluate(()=>{const b=document.querySelector('#create-button');b.click();b.click()});
    await page.waitForSelector('#error:has-text("Chưa rõ")');assert.equal(posts.length,1);
    assert(posts[0][0]);assert.deepEqual(posts[0][1],{theme:'',mode:'mock',approval_mode:'auto_until_final',
      pipeline:'2.2',creative_mode:'AUTO',writer_vision:true,panel_references:true,auto_repair:true,stop_usd:'0.50',
      budget_mode:'stop-between-calls',confirm_paid:false,data_consent:false,accept_soft_overrun:false});
    await page.goto(origin+'/auto-run-v2');await fits();
    assert.equal(await page.inputValue('#version'),'2.2');assert(await page.isHidden('#legacy'));
    await page.selectOption('#version','2.1');await page.selectOption('#mode','live');
    assert(await page.isVisible('#consent'));await page.check('#paid');
    await page.selectOption('#version','2.2');assert(!(await page.isChecked('#paid')));
    await page.fill('#theme','Đổi chủ đề');await page.click('#start');
    await page.waitForSelector('#result:has-text("Không tạo thêm")');assert.equal(posts.length,1);
    await page.fill('#theme','');await page.click('#start');await page.waitForURL(origin+review);
    assert.deepEqual(posts[0],posts[1]);await fits();
    assert.equal(await page.locator('#reader img').count(),5);
    assert.equal(await page.getAttribute('#reader-pdf','href'),`/api/v2/episodes/${eid}/reader.pdf`);
    assert.equal(await page.locator('a[href$="/bundle"]').count(),0);
    assert.equal(await page.locator('#reader img').first().evaluate(e=>getComputedStyle(e).borderRadius),'14px');
    await page.setViewportSize({width:1240,height:910});await fits();
    page.once('dialog',d=>d.accept());await page.click('#approve');
    await page.waitForSelector('a[href$="/bundle"]');
    assert.deepEqual(approvals,[{revision:1,sha256:'a'.repeat(64)}]);
    const pending='cloudstory.auto.v2.pending';
    const seed=body=>page.evaluate(([k,v])=>sessionStorage.setItem(k,JSON.stringify(v)),[pending,body]);
    await seed({body:posts[0][1]});
    await page.goto(origin+'/review');
    assert(await page.isDisabled('#create-button'));
    assert.match(await page.textContent('#error'),/Không đọc được mã/);
    await seed({key:posts[0][0],body:{...posts[0][1],creative_mode:'ADULTHOOD',theme:'Nắng\ntrên sân'}});
    await page.goto(origin+'/review');
    assert(await page.isDisabled('#create-button'));
    await page.getByRole('link',{name:'Chọn mốc tuổi'}).click();
    assert.equal(await page.inputValue('#theme'),'Nắng\ntrên sân');
    assert.equal(await page.inputValue('#timeline'),'ADULTHOOD');
    const live={...posts[0][1],mode:'live',confirm_paid:true,accept_soft_overrun:true,data_consent:true};
    delete live.pipeline;
    await seed({key:posts[0][0],body:live});
    await page.reload();
    assert.equal(await page.inputValue('#version'),'2.1');
    assert.equal(await page.inputValue('#mode'),'mock');
    for(const id of ['paid','data','overrun']) assert(!(await page.isChecked('#'+id)));
    await page.click('#start');
    await page.waitForSelector('#result:has-text("Không tạo thêm")');
    assert.equal(posts.length,2);assert.deepEqual(errors,[]);
    await page.evaluate(k=>sessionStorage.removeItem(k),pending);
    await page.goto(origin+'/auto-run-v2');
    assert.equal(await page.inputValue('#mode'),'mock');
    await page.selectOption('#mode','live');await fits();
    assert(await page.isVisible('#live-profile'));
    await page.click('#start');assert.equal(posts.length,2);
    for(const choice of ['AUTO','CHILDHOOD','ADULTHOOD','DUAL_TIMELINE']){
      await page.selectOption('#timeline',choice);
    }
    for(const id of ['paid','data','overrun']) await page.check('#'+id);
    await page.evaluate(()=>{const b=document.querySelector('#start');b.click();b.click()});
    await page.waitForURL(origin+review);assert.equal(posts.length,3);
    assert.match(posts[2][0],/^[a-f0-9-]{36}$/);
    assert.deepEqual(posts[2][1],{...posts[0][1],mode:'live',creative_mode:'DUAL_TIMELINE',
      live_profile:'owner-v2.2',confirm_paid:true,data_consent:true,accept_soft_overrun:true});
    occupied=true;await page.goto(origin+'/auto-run-v2');await page.selectOption('#mode','live');
    assert(await page.isEnabled('#start'));assert(await page.isVisible('#consent'));
    assert.equal(await page.getAttribute('#live-activity a','href'),'/review');
    await page.selectOption('#mode','mock');assert(await page.isEnabled('#start'));
    assert.equal(posts.length,3);assert.deepEqual(errors,[]);
  } finally {await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
'''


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
