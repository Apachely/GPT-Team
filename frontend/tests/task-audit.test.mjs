import test from 'node:test'
import assert from 'node:assert/strict'
import { accountAuditItems, configurationAuditItems, secretDeadline, remainingSeconds } from '../src/core/taskAudit.mjs'

test('verification countdown uses bounded server TTL rather than local wall-clock parsing',()=>{
  assert.equal(secretDeadline(30,1000),31000)
  assert.equal(secretDeadline(900,1000),301000)
  assert.equal(secretDeadline(100,1000,60),61000)
  for(const input of [-1,0,NaN,Infinity,'invalid']) assert.equal(secretDeadline(input,1000),0)
  assert.equal(remainingSeconds(31000,30999),1)
  assert.equal(remainingSeconds(31000,31000),0)
  assert.equal(remainingSeconds(0,1000),0)
})

test('passwordless accounts never advertise an internally generated password as set',()=>{
  const values=accountAuditItems({id:5,password_set:'0',password_recorded:true,oauth_status:'pending',credentials:{access_token:true,session_token:true}})
  assert.equal(values.find(r=>r.label==='登录密码').value,'未设置（免密）')
  assert.match(values.find(r=>r.label==='OAuth 凭据').value,/RT 未取得/)
  assert.equal(values.find(r=>r.label==='授权状态').value,'待补授权')
})

test('a completed flag without the matching bundle is displayed as inconsistent',()=>{
  const values=accountAuditItems({id:5,oauth_status:'completed',credentials:{access_token:true}})
  assert.equal(values.find(r=>r.label==='授权状态').value,'记录与凭据不一致')
})

test('configuration does not claim an observed proxy exit or persisted profile',()=>{
  const values=configurationAuditItems({snapshot:{state:'recorded',proxy_mode:'dynamic',proxy_source_host:'proxy.example.test'},batch:{id:2,goal:'authorize',mode:'serial',concurrency:1,start_interval:0},attempt_count:1,max_attempts:2})
  assert.equal(values.find(r=>r.label==='实际出口 IP').value,'未记录')
  assert.equal(values.find(r=>r.label==='姓名 / 年龄').value,'未留存')
  assert.equal(values.find(r=>r.label==='配置来源主机').value,'proxy.example.test')
  assert.equal(values.find(r=>r.label==='启动间隔').value,'0 秒')
})

test('legacy and unpersisted tasks are explicitly labelled',()=>{
  assert.equal(accountAuditItems(null)[0].value,'本任务尚未关联账号记录')
  const values=configurationAuditItems({snapshot:{state:'unreadable'}})
  assert.equal(values.find(r=>r.label==='配置来源').value,'快照无法读取')
  assert.equal(values.find(r=>r.label==='任务目标').value,'未记录')
})
