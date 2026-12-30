import { Box, System, ToolError } from "../sdk/bloodbox.mjs"

async function options() {
  await using vm = await Box.open("alpine", {allowHosts:["example.com"], limits:{cpus:0.5, memory:256},
                                             boot:"cold", restore:"copy", mitigations:"off", remember:2048})
  const remembered: boolean | undefined = (await vm.exec("make", {remember:true})).remembered
  // @ts-expect-error Only named policies are accepted.
  await using other = await Box.open("alpine", {mitigations:"on"})
  return [vm, other, remembered]
}

async function borrow(vm: Box, system: System) {
  await using seed = await vm.template()
  await using pool = await seed.sessions({size:2, probe:async vm => (await vm.read("x")) === "seed"})
  const value: string = await pool.run(child => child.read("x"), {timeout_ms:2000})
  const capacity: number = pool.available + pool.waiting
  await using file = await vm.openArtifact("file")
  const first: Uint8Array = await file.read({offset:0,length:1})
  const size: number = (await system.put("data",file)).size_bytes
  await vm.put("first",first,{max_bytes:size})
  for await (const chunk of file.chunks({chunkSize:1024})) await vm.put("piece",chunk)
  await using lease = await pool.acquire()
  await lease.vm.exec(["echo", value])
  // @ts-expect-error The pool owns the public rollback point.
  await lease.vm.rewind()
  await using root = await system.template()
  await using trained = await root.trained(vm => vm.agentShell("echo ready"), {precise:true})
  await using restored = await trained.branch()
  const pages: number = trained.trainedPages
  await restored.agentShell(String(pages))
  await using systems = await root.sessions({probe:null})
  await systems.run(guest => guest.agentShell("echo ready"))
  return capacity
}

await using quick = await Box.open("alpine", {transport:"shared",spinUs:64,burstUs:64})
const transport: "pipe" | "shared" = quick.transport
const bytesOut: Uint8Array = (await quick.execBytes(["cat"], {stdin: new Uint8Array(4)})).stdout

await using vm = await Box.open("python", {memory: 128, cpus: 2, clock:"active"})
const exitCount: number | undefined = (await vm.metrics()).vcpu?.exits
const populated: number | undefined = (await vm.populateMemory(16, {workers:2, offset_mib:8})).populated_kib
await using seed = await vm.template({warmup:"true", storage:"memory"})
await using branch: Box = await seed.branch()
const closed: boolean = seed.closed
const outer: number = await vm.createSavepoint()
await vm.release(await vm.createSavepoint())
const remaining: number | undefined = (await vm.rollback(outer)).savepoint_depth
await vm.python("print(1)", {forked:true})
await vm.cellClose()
await vm.shell("exit 0", {forked:true})
await vm.cellClose()
await vm.write("run.py", "def main(): pass\n")
const code: string = await vm.read("run.py")
const blob: Uint8Array = await vm.read("run.py", {binary:true})
await vm.write("backup", blob)
await vm.writeMany({text:"a",bin:blob})
await vm.apply([{kind:"move",path:"bin",to:"renamed"},{kind:"remove",path:"text"}])
const scan = await vm.search("main", {glob:"*.py"})
const line: number = scan.entries[0].line
const edit = await vm.patch([{path:"run.py", old:code, data:"print(42)"}],
                           {check:"python run.py", capture:"tail"})
if (!edit.ok) throw new ToolError("patch", edit)
await vm.exec(["sh", "-c", "echo $N"], {env:{N:String(line)}, signal:AbortSignal.timeout(1000)})
await vm.batch([{op:"read", path:"backup"}], {atomic:true})
await vm.parallel(["echo a", {argv:["cat"], stdin:"from stdin"}], {concurrency:2})
const plan = await vm.execMany([{argv:["cat"], stdin:blob}, "exit 2"], {stop_on_error:false})
const reverted: boolean | undefined =
  (await vm.trial([{op:"read", path:"run.py"}], {language:"steps", stop_on_error:true})).rolled_back
const task = await vm.runSteps([{op:"write", path:"x", data:blob}, {op:"read", path:"x", offset:1},
                                {op:"exec", argv:["cat"], stdin:blob}, {op:"shell",source:"printf done"},
                                {op:"cell_close"}], {dry_run:true, capture:"head_tail"})
task.results?.[3]?.running
const commandTime: number | undefined = plan.results?.[0].elapsed_us
const undone: boolean | undefined = plan.rolled_back
async function checkPipes() {
  await using p = await vm.popen(["cat"], {slot:4})
  const {accepted} = await p.io(blob, {wait_ms:0, limit:16})
  const line = await p.io("", {readline:true})
  const entry = (await vm.processes())[0]
  const tail = await vm.attachProcess(entry.process).communicate(blob.subarray(accepted))
  const code: number | null = tail.code
  return [code, tail.stdout, tail.done]
}
async function checkAgentPort(name: string) {
  await using os = await System.open(name, {kernel:null, port:"agent"})
  const boot: Uint8Array = await os.waitAgent({poll_ms:20})
  const state: boolean = (await os.info()).port_connected
  await os.write("message",boot)
  const files = await os.readMany(["message"],{binary:true})
  const cell = await os.agentShell("printf hello")
  const answer = await os.exec(["id", "-u"])
  await using raw = await System.open(name, {kernel:null, port:"raw"})
  const io = await raw.portIO(boot, {until:"done"})
  return [state, files, answer.code, cell.stdout, io.accepted, io.connected, io.console_full]
}
async function checkSerial(name: string) {
  await using os = await System.open(name, {kernel:null, drives:[name], console:"hvc0", clock:"wall", pageReporting:false})
  const prompt: Uint8Array = await os.expect("bb# ", {poll_ms:25})
  const sizes: number[] = (await os.info()).drive_sizes_mib
  const actual: number = (await os.balloon(4)).actual_pages
  if (actual) await os.trim()
  const result = await os.shell("printf ready")
  await using fork: System = await os.fork()
  await using systemSeed = await os.template({storage:"file"})
  await using branchOs: System = await systemSeed.branch()
  const cpuUs: number = (await fork.metrics()).cpu_us
  const reason: string = (await fork.waitHalt({data:"reboot\n"})).reason
  await fork.powerCycle()
  await os.populateMemory(16, {workers:2, offset_mib:8})
  await fork.prefetchMemory(32, {workers:2})
  const copied: number | undefined = (await fork.prepareWrites(32, {workers:4})).private_kib
  const skipped: number | undefined = (await fork.prefetchMemory(32, {resident_only:true})).skipped_kib
  await fork.console(prompt, {until:new Uint8Array([0,255])})
  return [sizes, result.code]
}
