import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const source = fs.readFileSync(new URL('../../frontend-vben/apps/web-antd/src/platform/api.js', import.meta.url), 'utf8').replace(/^import .*$/gm, '').replaceAll('export ', '');
function setup() {
  const pending = [], sent = [];
  class XHR {
    upload = {}; status = 200; responseText = '{"state":"STORED"}';
    open(method,url) { this.url=url; } setRequestHeader() {} abort() { this.onabort?.(); }
    send(body) { sent.push({url:this.url,body}); this.onload(); }
  }
  const context = vm.createContext({ XMLHttpRequest: XHR, AbortController, AbortSignal, setTimeout, clearTimeout,
    reactive: v=>v, ref:v=>({value:v}), onScopeDispose(){}, session:{user:{id:'a'}}, epoch:1, restoreSession:async()=>{},
    fetch:(url,options)=>new Promise(resolve=>pending.push({url,options,resolve})),
  });
  vm.runInContext('const getSessionVersion=()=>epoch;\n'+source+'\nglobalThis.exports={api,uploadContent,downloadVersion};',context);
  return { ...context.exports, context, pending, sent };
}
async function reply(app,data) { app.pending.shift().resolve({ok:true,status:200,json:async()=>data}); await new Promise(r=>setImmediate(r)); }
test('idempotency key remains exactly the caller key',async()=>{
  const app=setup();const result=app.api('/spaces/s/uploads',{method:'POST',body:{name:'a'},idempotencyKey:'fixed-key'});
  await reply(app,{csrf_token:'csrf'}); assert.equal(app.pending[0].options.headers['Idempotency-Key'],'fixed-key');
  await reply(app,{id:'u'});await result;
});
test('raw upload cannot use new actor cookie while obtaining CSRF',async()=>{
  const app=setup();const result=app.uploadContent('u',new Uint8Array([1])).catch(e=>e);
  app.context.epoch++;await reply(app,{csrf_token:'new'});
  assert.equal(app.sent.length,0);assert.match((await result).message,/登录状态/);
});
test('raw upload transmits bytes directly after CSRF',async()=>{
  const app=setup(),bytes=new Uint8Array([1,2]);const result=app.uploadContent('u',bytes);
  await reply(app,{csrf_token:'csrf'});await result;assert.equal(app.sent[0].body,bytes);
});


test('download never launches bytes after identity changes during body read',async()=>{
  const app=setup();let finishBody,launched=false;
  app.context.URL={createObjectURL(){launched=true;return 'blob:test';}};
  app.context.document={createElement(){return {click(){launched=true;}};}};
  const result=app.downloadVersion('f','v','name.txt').catch(e=>e);
  app.pending.shift().resolve({ok:true,status:200,blob:()=>new Promise(resolve=>finishBody=resolve)});
  await new Promise(r=>setImmediate(r));app.context.epoch++;finishBody({});
  assert.match((await result).message,/登录状态/);assert.equal(launched,false);
});
