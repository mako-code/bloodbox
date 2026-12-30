import {strict as assert} from "node:assert"
import {test} from "node:test"
import {Box,ToolError} from "../sdk/bloodbox.mjs"

test("grouped changes handle binary data, a failed check and partial progress", {skip:process.platform !== "linux"}, async () => {
  const vm = await Box.open("alpine",{checkpoints:true})
  try {
    const data = new Uint8Array([0,255,1])
    await vm.writeMany({"text":"old","blob":data})
    const actions = [{kind:"mkdir",path:"a/b",parents:true},
                     {kind:"move",path:"blob",to:"a/b/bin"},
                     {kind:"write",path:"text",data:"#!/bin/sh\nprintf ok",mode:0o755}]
    const result = await vm.apply(actions, {check:"./text; exit 7"})
    assert.equal(result.stdout,"ok")
    assert.equal(result.ok,false)
    assert.equal(result.patch.committed,false)
    assert.equal(await vm.read("text"),"old")
    assert.equal((await vm.apply(actions)).patch.completed,3)
    assert.deepEqual([...await vm.read("a/b/bin",{binary:true})],[...data])
    const partial = await vm.apply([{kind:"remove",path:"text"},{kind:"remove",path:"a"}],{atomic:false})
    assert.equal(partial.patch.partial,true)
    assert.equal(partial.patch.failed_index,1)
    await assert.rejects(vm.read("text"),ToolError)
    await assert.rejects(vm.writeMany({"missing/path":"x"}),ToolError)
    await assert.rejects(vm.apply([{kind:"write",path:"x",to:"bad",data:""}]),TypeError)
    await assert.rejects(vm.apply(actions,{atomic:false,dry_run:true}),TypeError)
  } finally { await vm.close() }
})

test("nested patch checks restore jobs and parent state", {skip:process.platform !== "linux"}, async () => {
  const vm = await Box.open("alpine",{checkpoints:true})
  try {
    await vm.writeMany({a:"old a",b:"old b"})
    const edits = ["a","b"].map(path => ({path,old:"old",data:"new"}))
    const ticket = await vm.createSavepoint()
    const job = await vm.startJob("exec sleep 300")
    try {
      const {pid} = (await vm.jobs())[0]
      const failed = await vm.patch(edits,{check:`kill ${pid}; rm b; printf evidence; exit 23`,
                                         capture:"tail",limit:4})
      assert.deepEqual([failed.ok,failed.code,failed.stdout],[false,23,"ence"])
      assert.deepEqual(failed.patch,{completed:2,committed:false,checked:true})
      assert.equal((await job.poll()).running,true)
      assert.equal(await vm.read("b"),"old b")
      const rejected = await vm.patch([edits[0],edits[0]])
      assert.equal(rejected.patch.failed_index,1)
      assert.equal(await vm.read("a"),"old a")
      const dry = await vm.patch(edits,{check:"cat a b",dry_run:true})
      assert.deepEqual([dry.ok,dry.stdout,dry.patch.committed],[true,"new anew b",false])
      assert.equal(await vm.read("a"),"old a")
      const done = await vm.patch(edits)
      assert.equal(done.patch.committed,true)
      assert.equal(await vm.read("a"),"new a")
    } finally { await job.stop() }
    await vm.rollback(ticket)
    assert.equal(await vm.read("a"),"old a")
    assert.deepEqual(await vm.jobs(),[])
  } finally { await vm.close() }
})
