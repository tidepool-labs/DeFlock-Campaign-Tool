import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {spawnSync} from 'node:child_process';

// AGE-3234: workers/scripts/dependency-audit.mjs on a throwaway git repo with a fake `npm` that prints the
// synthetic report stored in the lock file it is run beside. No network, no real npm.
const SCRIPT=path.resolve('workers/scripts/dependency-audit.mjs');
const WORKFLOW=fs.readFileSync('.github/workflows/workers.yml','utf8');
const FAKE_NPM=`#!/usr/bin/env node
const fs=require('fs');
fs.appendFileSync(process.env.FAKE_NPM_LOG,process.cwd()+' '+process.argv.slice(2).join(' ')+'\\n');
if(process.argv.slice(2).join(' ')!=='audit --package-lock-only --json')process.exit(99);
const lock=JSON.parse(fs.readFileSync('package-lock.json','utf8'));
process.stdout.write(lock.fakeRaw??JSON.stringify(lock.fakeAudit));
process.exit(lock.fakeExit??1);
`;

const adv=(name,id,severity)=>({source:Number(id),name,dependency:name,title:`${name} synthetic ${id}`,
  url:`https://github.com/advisories/GHSA-test-${id}`,severity,range:'<9.9.9'});
const report=(...advs)=>{
  const vulnerabilities={};
  for(const a of advs){
    const v=vulnerabilities[a.name]??={name:a.name,severity:a.severity,isDirect:false,via:[],effects:[],range:a.range,nodes:[],fixAvailable:true};
    v.via.push(a);
  }
  // Propagation entries name another package by string and are not advisories of their own.
  if(advs.length)vulnerabilities.wrapper={name:'wrapper',severity:'high',isDirect:true,via:[advs[0].name],effects:[],range:'*',nodes:[],fixAvailable:true};
  return {auditReportVersion:2,vulnerabilities,metadata:{}};
};
const lock=(audit,extra={})=>JSON.stringify({name:'deflock-workers',lockfileVersion:3,packages:{},fakeAudit:audit,...extra},null,2)+'\n';

function repo(baseLock,headLock,{headFiles={}}={}){
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'workers-audit-test-'));
  const bin=path.join(dir,'.bin');fs.mkdirSync(bin);
  fs.writeFileSync(path.join(bin,'npm'),FAKE_NPM,{mode:0o755});
  const work=path.join(dir,'repo');
  const git=(...args)=>{const r=spawnSync('git',['-c','user.name=Test','-c','user.email=test@example.invalid',...args],{cwd:work,encoding:'utf8'});
    assert.equal(r.status,0,r.stderr);return r.stdout;};
  fs.mkdirSync(path.join(work,'workers','scripts'),{recursive:true});
  fs.mkdirSync(path.join(work,'workers','wizard'));
  fs.copyFileSync(SCRIPT,path.join(work,'workers','scripts','dependency-audit.mjs'));
  const write=(rel,text)=>fs.writeFileSync(path.join(work,rel),text);
  write('workers/package.json','{"name":"deflock-workers","private":true}\n');
  write('workers/wizard/package.json','{"name":"wizard","private":true}\n');
  write('README.md','base\n');
  write('workers/package-lock.json',baseLock);
  git('init','-q');git('add','-A');git('commit','-q','-m','base');
  write('workers/package-lock.json',headLock);
  for(const [rel,text] of Object.entries(headFiles))write(rel,text);
  git('add','-A');git('commit','-q','--allow-empty','-m','head');
  return {dir,work,bin};
}

function audit(t){
  const log=path.join(t.dir,'npm.log');fs.writeFileSync(log,'');
  const r=spawnSync(process.execPath,['workers/scripts/dependency-audit.mjs'],{cwd:t.work,encoding:'utf8',
    env:{...process.env,PATH:`${t.bin}${path.delimiter}${process.env.PATH}`,FAKE_NPM_LOG:log}});
  return {status:r.status,out:r.stdout+r.stderr,calls:fs.readFileSync(log,'utf8').trim().split('\n').filter(Boolean)};
}

const BASE=report(adv('undici','101','high'),adv('hono','102','moderate'));

test('a PR that does not change Workers package files skips without calling npm',()=>{
  const t=repo(lock(BASE),lock(BASE),{headFiles:{'README.md':'head\n'}});
  const r=audit(t);
  assert.equal(r.status,0,r.out);
  assert.match(r.out,/dependency audit skipped/);
  assert.deepEqual(r.calls,[]);
});

test('a new high advisory fails and is named; base advisories are not',()=>{
  const t=repo(lock(BASE),lock(report(adv('undici','101','high'),adv('ws','201','high'))));
  const r=audit(t);
  assert.equal(r.status,1,r.out);
  assert.match(r.out,/::error::New high ws https:\/\/github\.com\/advisories\/GHSA-test-201/);
  assert.doesNotMatch(r.out,/GHSA-test-101/);
  assert.equal(r.calls.length,2);
  assert.ok(r.calls.every(c=>c.endsWith(' audit --package-lock-only --json')));
  assert.ok(r.calls[1].startsWith(path.join(t.work,'workers')+' '),r.calls[1]);
});

test('only the new advisory is named when it comes first in the report',()=>{
  const t=repo(lock(BASE),lock(report(adv('ws','201','high'),adv('undici','101','high'))));
  const r=audit(t);
  assert.equal(r.status,1,r.out);
  assert.match(r.out,/::error::New high ws .*GHSA-test-201/);
  assert.doesNotMatch(r.out,/GHSA-test-101/);
  assert.match(r.out,/1 high\/critical advisory added by this change/);
});

test('a new critical advisory fails',()=>{
  const t=repo(lock(BASE),lock(report(adv('undici','101','high'),adv('zod','301','critical'))));
  assert.equal(audit(t).status,1);
});

test('a new advisory on a package that already had one fails',()=>{
  const t=repo(lock(BASE),lock(report(adv('undici','101','high'),adv('undici','102','high'))));
  const r=audit(t);
  assert.equal(r.status,1,r.out);
  assert.match(r.out,/::error::New high undici https:\/\/github\.com\/advisories\/GHSA-test-102/);
});

test('a partial fix that keeps existing advisories and adds no blocking one passes',()=>{
  const t=repo(lock(report(adv('undici','101','high'),adv('sharp','111','high'))),
    lock(report(adv('undici','101','high'),adv('vite','401','moderate'))));
  const r=audit(t);
  assert.equal(r.status,0,r.out);
  assert.match(r.out,/0 new high\/critical advisories \(1 already on HEAD\^1, 1 fixed\)/);
});

test('a workspace package.json change also triggers the audit',()=>{
  const t=repo(lock(BASE),lock(BASE),{headFiles:{'workers/wizard/package.json':'{"name":"wizard","private":true,"dependencies":{"x":"1"}}\n'}});
  const r=audit(t);
  assert.equal(r.status,0,r.out);
  assert.equal(r.calls.length,2);
});

test('an npm error report fails closed',()=>{
  const t=repo(lock(BASE),lock(null,{fakeRaw:JSON.stringify({error:{code:'ENOAUDIT',summary:'registry down'}})}));
  const r=audit(t);
  assert.equal(r.status,2,r.out);
  assert.match(r.out,/failing closed: head report has no vulnerabilities object \(ENOAUDIT\)/);
});

test('a base report without JSON fails closed',()=>{
  const t=repo(lock(null,{fakeRaw:'npm ERR! network'}),lock(BASE));
  const r=audit(t);
  assert.equal(r.status,2,r.out);
  assert.match(r.out,/failing closed: base: npm audit exit 1 without a JSON report/);
});

test('workers.yml runs the audit on pull requests between npm ci and npm run check',()=>{
  const steps=WORKFLOW.split(/\n(?=      - )/);
  const at=re=>steps.findIndex(s=>re.test(s));
  const ci=at(/^      - run: npm ci\n/),gate=at(/node workers\/scripts\/dependency-audit\.mjs/),check=at(/^      - run: npm run check\n/);
  assert.ok(ci>=0&&gate>ci&&check>gate,`order ${ci} ${gate} ${check}`);
  assert.match(steps[gate],/\n {8}if: steps\.scope\.outputs\.run == 'true' && github\.event_name == 'pull_request'\n/);
  assert.match(WORKFLOW,/fetch-depth: 2/);
});
