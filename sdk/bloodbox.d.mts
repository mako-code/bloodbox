export type ImageOptions = {
  memory?: number
  cpus?: number
  snapshot?: string | true
  workspace?: string
  volume?: string
  diskMode?: "auto" | "memory" | "file"
  disk?: string
  docker?: boolean
  kernel?: string
  checkpoints?: boolean
  sparseRam?: boolean
  observe?: boolean
  clock?: "active" | "wall"
  pagePolicy?: "auto" | "small" | "huge"
  restore?: "auto" | "copy" | "shared"
  boot?: "auto" | "lean" | "cold"
  /** "off" speeds up guest system calls and removes the guest kernel's CPU attack mitigations. */
  mitigations?: "auto" | "off"
  /** Permit HTTP(S) to these hosts through a proxy: host, *.host, host:port. Linux only. */
  allowHosts?: readonly string[]
  /** Host limits for the VM process, in a systemd user scope: host CPUs and MiB. Linux only. */
  limits?: {cpus?: number, memory?: number}
  /** Keep the results of slow commands for later VMs, up to a limit in MiB (true: 8192). Linux only. */
  remember?: boolean | number
  /** Prepare new guest memory in bulk while a command fills it. On by default where possible. Linux only. */
  ramReadahead?: boolean
  seedable?: boolean
  pageReporting?: boolean
  prefetch?: boolean
  transport?: "pipe" | "shared"
  spinUs?: number
  burstUs?: number
}
export type CallOptions = {signal?: AbortSignal}
export type CommandOptions = CallOptions & {
  timeout_ms?: number
  limit?: number
  capture?: "head" | "tail" | "head_tail"
  cwd?: string
  env?: Record<string, string>
  stdin?: string | Uint8Array
  base64?: boolean
}
export type CellOptions = Pick<CommandOptions, "timeout_ms" | "limit" | "capture" | "signal" | "base64">
export type ScanOptions = CallOptions & {
  path?: string
  exclude?: string
  depth?: number
  offset?: number
  limit?: number
  max_results?: number
  timeout_ms?: number
  hidden?: boolean
}
export type Scan<Entry> = {
  entries: Entry[]
  inspected: number
  skipped: number
  bytes_scanned: number
  truncated: boolean
  stopped?: "entries" | "results" | "bytes" | "time"
  next_offset?: number
}
export type FileEntry = {
  path: string
  size: number
  kind: "file" | "directory" | "symlink" | "other"
}
export type ChangedEntry = FileEntry & {
  change: "added" | "modified" | "deleted" | "replaced"
  mode?: number
  original_mode?: number
  original_kind?: FileEntry["kind"]
}
export type Match = {
  path: string
  line: number
  column: number
  text: string
  text_offset?: number
  clipped?: boolean
}
export type Edit = {path: string; old: string; data: string}
export type Mutation =
  | {kind: "write"; path: string; data: string | Uint8Array; mode?: number}
  | {kind: "mkdir"; path: string; parents?: boolean}
  | {kind: "remove"; path: string}
  | {kind: "move"; path: string; to: string}
export type BinaryReply = Omit<Reply,"stdout"|"stderr"> & {stdout:Uint8Array; stderr:Uint8Array}
export type TransferOptions = CallOptions & {max_bytes?:number}
export class Artifact implements AsyncIterable<Uint8Array> {
  private constructor()
  readonly size: number
  readonly closed: boolean
  read(options?: CallOptions & {offset?:number; length?:number}): Promise<Uint8Array>
  chunks(options?: CallOptions & {chunkSize?:number}): AsyncGenerator<Uint8Array>
  [Symbol.asyncIterator](): AsyncGenerator<Uint8Array>
  close(): void
  [Symbol.dispose](): void
  [Symbol.asyncDispose](): Promise<void>
}
export type Reply = {
  ok: boolean
  code: number
  stdout: string
  stderr: string
  error?: string
  stdout_truncated?: boolean
  stderr_truncated?: boolean
  stdout_total_bytes?: number
  stderr_total_bytes?: number
  stdout_bytes?: number
  stderr_bytes?: number
  stdout_split?: number
  stderr_split?: number
  running?: boolean
  paused?: boolean
  jobs?: JobStatus[]
  connections?: ConnectionInfo[]
  processes?: ProcessInfo[]
  slot?: number
  stdin_closed?: boolean
  stdout_eof?: boolean
  stderr_eof?: boolean
  output_pending?: boolean
  read_eof?: boolean
  write_closed?: boolean
  input_bytes?: number
  connected?: boolean
  console_full?: boolean
  timed_out?: boolean
  /** Whether exec with remember:true returned a saved result. */
  remembered?: boolean
  reflink?: boolean
  snapshot_method?: "backing" | "previous" | "full" | "tracked" | "kernel" | "boot"
  tracking?: boolean
  balloon?: BalloonInfo
  ram_written_bytes?: number
  durable?: boolean
  shared_kernel_kib?: number
  discarded_zero_kib?: number
  prefetched_kib?: number
  populated_kib?: number
  private_kib?: number
  skipped_kib?: number
  mark_us?: number
  rewind_us?: number
  ticket?: number
  savepoint_depth?: number
  patch?: {completed: number; committed: boolean; checked: boolean; failed_index?: number; partial?: boolean}
  scan?: Scan<FileEntry | Match | ChangedEntry>
  files?: Array<{path: string; stdout?: string; error?: string; truncated: boolean}>
  results?: CommandResult[]
  stream_limit?: number
  rolled_back?: boolean
  elapsed_us?: number
}
export type CommandResult = Required<Pick<Reply,
  "ok"|"code"|"stdout"|"stderr"|"stdout_bytes"|"stderr_bytes"|"timed_out"|"elapsed_us"|
  "stdout_truncated"|"stderr_truncated">> &
  Pick<Reply,"stdout_total_bytes"|"stderr_total_bytes"|"stdout_split"|"stderr_split"|"running">
export type ToolStep =
  | ({op:"exec"} & Exclude<JobCommand, string | string[]>)
  | {op:"read"; path:string; offset?:number}
  | {op:"write"; path:string; data:string | Uint8Array}
  | {op:"python" | "shell"; source:string; forked?:boolean}
  | {op:"javascript"; source:string}
  | {op:"cell_close"}
export type ExecManyOptions = CellOptions & {atomic?: boolean; dry_run?: boolean; stop_on_error?: boolean}
export type BalloonInfo = {
  available: boolean
  reporting: boolean
  target_pages: number
  actual_pages: number
  reported_pages: number
  advised_pages: number
}
export type VMInfo = {
  background_jobs?: boolean
  savepoint_depth?: number
  savepoint_memory_bytes?: number
  savepoint_disk_bytes?: number
  savepoint_disk_shared_bytes?: number
  savepoint_shared_bytes?: number
  exec_capture?: ("head" | "tail" | "head_tail")[]
  balloon?: BalloonInfo
  network: boolean
  workspace: string
  project?: string
  volume?: string
  image?: string
  vcpus?: number
  memory_mib?: number
  seedable?: boolean
  ram_readahead?: boolean
  readahead_us?: number
  readahead_kib?: number
  readahead_scans?: number
  state?: "ready" | "paused" | "stopped" | "terminal"
  backend?: string
  cpus?: number
  mem_mib?: number
  docker?: boolean
  kernel?: string
  prefetch?: boolean
  tuned?: boolean
  shared_kernel_kib?: number
  hint_pages?: number
  observed_pages?: number
  clock?: "active" | "wall"
  suspended_us?: number
  setup_us?: number
  hint_us?: number
  launch_hint_us?: number
  launch_hint_kib?: number
  private_disk?: boolean
  link_side?: number
  rx_packets?: number
  tx_packets?: number
  dropped_packets?: number
  sparse_mib?: number
  /** Whether a fork can start from the saved boot state and add only the changes. */
  layers?: boolean
  page_policy?: "none" | "small" | "huge" | "cow"
}
export type PatchOptions = Pick<CommandOptions, "timeout_ms" | "limit" | "capture" | "signal"> & {
  check?: string; dry_run?: boolean
}
export type ReadOptions = CallOptions & {limit?: number; offset?: number; binary?: boolean}
export type RequestFields = Record<string, unknown> & CallOptions
export class ToolError extends Error {
  readonly op: string
  readonly result: Reply
  constructor(op: string, result: Reply)
}
export type LogOptions = Pick<CommandOptions, "limit" | "base64" | "signal">
export type JobStatus = {
  slot: number
  running: boolean
  paused: boolean
  pid?: number
  code?: number
  stdout_bytes: number
  stderr_bytes: number
}
export type StartOptions = Pick<CommandOptions, "cwd" | "env" | "stdin" | "signal"> & {slot?: number}
export type JobCommand = string | string[] | (Pick<CommandOptions,"cwd"|"env"|"stdin"> &
  ({cmd:string; argv?:never} | {argv:string[]; cmd?:never}))
export type ParallelOptions = LogOptions & {concurrency?:number; firstSlot?:number; timeout_ms?:number}
export type HTTPOptions = CallOptions & {
  method?: string
  headers?: Record<string,string>
  body?: string | Uint8Array
  max_bytes?: number
  timeout_ms?: number
}
export type TerminalOptions = CallOptions & {
  wait_ms?: number; limit?: number; base64?: boolean; rows?: number; cols?: number
}
export type SaveOptions = CallOptions & {
  warmup?: string; warmup_op?: "exec" | "python" | "javascript" | "shell"
  precise?: boolean; timeout_ms?: number; durable?: boolean; incremental?: boolean; track_changes?: boolean
}
export class Job {
  constructor(vm: Box, slot: number)
  readonly slot: number
  poll(options?: LogOptions & {wait_ms?: number}): Promise<Reply>
  wait(options?: LogOptions & {timeout_ms?: number}): Promise<Reply>
  pause(options?: CallOptions & {timeout_ms?: number}): Promise<Reply>
  resume(options?: CallOptions): Promise<Reply>
  stop(options?: LogOptions): Promise<Reply | undefined>
  [Symbol.asyncDispose](): Promise<void>
}
export type Transfer = {data:Uint8Array; accepted:number; readEOF:boolean; writeClosed:boolean}
export type StreamOptions = CallOptions & {
  wait_ms?: number; limit?: number; receive?: boolean; shutdown?: boolean
}
export type ConnectionInfo = {
  connection:number; port:number; sent:number; received:number; read_eof:boolean; write_closed:boolean
}
export type TimeoutOptions = CallOptions & {timeout_ms?:number}
export class StreamTimeout extends Error {
  readonly sent:number
  readonly partial:Uint8Array
}
export class Connection {
  constructor(vm:Box, id:number)
  readonly id:number
  io(data?: string | Uint8Array, options?:StreamOptions): Promise<Transfer>
  sendAll(data: string | Uint8Array, options?:TimeoutOptions): Promise<number>
  recv(size?:number, options?:TimeoutOptions): Promise<Uint8Array>
  readExactly(size:number, options?:TimeoutOptions): Promise<Uint8Array>
  shutdownWrite(options?:CallOptions): Promise<Transfer>
  close():Promise<void>
  [Symbol.asyncDispose](): Promise<void>
}
export type ProcessInfo = {
  process: number; slot: number; running: boolean; paused: boolean; pid?: number; code?: number
  stdin_bytes: number; stdout_bytes: number; stderr_bytes: number
  stdin_closed: boolean; stdout_eof: boolean; stderr_eof: boolean
}
export type ProcessChunk = {
  stdout: Uint8Array; stderr: Uint8Array; accepted: number; code: number | null
  running: boolean; paused: boolean; done: boolean; stdinClosed: boolean
  stdoutEOF: boolean; stderrEOF: boolean; outputPending: boolean
}
export type ProcessAction = "pause" | "resume" | "kill" | "terminate" | "interrupt"
declare class ProcessError extends Error {
  constructor(message: string, partial: ProcessChunk)
  readonly partial: ProcessChunk
  readonly accepted: number
}
export class ProcessTimeout extends ProcessError {}
export class ProcessLimit extends ProcessError {}
export class ProcessPaused extends ProcessError {}
export class Process {
  constructor(vm: Box, id: number, slot?: number)
  readonly id: number
  readonly slot?: number
  io(data?: string | Uint8Array, options?: CallOptions & {
    wait_ms?: number; shutdown?: boolean; limit?: number; max_bytes?: number; readline?: boolean
  }): Promise<ProcessChunk>
  communicate(data?: string | Uint8Array, options?: TimeoutOptions & {max_bytes?: number}): Promise<ProcessChunk>
  signal(action: ProcessAction, options?: TimeoutOptions): Promise<ProcessChunk>
  pause(options?: TimeoutOptions): Promise<ProcessChunk>
  resume(options?: TimeoutOptions): Promise<ProcessChunk>
  kill(options?: TimeoutOptions): Promise<ProcessChunk>
  interrupt(options?: TimeoutOptions): Promise<ProcessChunk>
  terminate(options?: TimeoutOptions): Promise<ProcessChunk>
  close(): Promise<void>
  [Symbol.asyncDispose](): Promise<void>
}
/** Times span the controller. KVM counters are per instance and optional on older hosts. */
export type Metrics = {
  instance: number
  elapsed_us: number
  cpu_us: number
  vcpu?: {
    exits: number; io_exits: number; mmio_exits: number; halt_exits: number
    irq_exits: number; irq_injections: number; pf_fixed: number; tlb_flush: number
    hypercalls: number; insn_emulation: number
  }
  mmu?: {pages_4k: number; pages_2m: number; pages_1g: number; remote_tlb_flush: number}
}
export type TemplateOptions = Pick<SaveOptions, "warmup" | "warmup_op" | "precise" | "timeout_ms">
  & {storage?: "memory" | "file"}
export type SessionVM<T extends Box | System> = Omit<T,
  "mark" | "rewind" | "unmark" | "stop" | "boot" | "park" | "pause" | "resume" |
  "restore" | "powerCycle" | "sealTemplate">
export type SessionOptions<T extends Box | System> = {
  size?: number
  probe?: string | null | ((vm: SessionVM<T>) => unknown)
}
export class Session<T extends Box | System = Box> {
  private constructor()
  readonly vm: SessionVM<T>
  readonly closed: boolean
  close(): Promise<void>
  discard(): Promise<void>
  [Symbol.asyncDispose](): Promise<void>
}
export class Sessions<T extends Box | System = Box> {
  private constructor()
  readonly size: number
  readonly available: number
  readonly waiting: number
  readonly closed: boolean
  acquire(options?: TimeoutOptions): Promise<Session<T>>
  run<R>(fn: (vm: SessionVM<T>) => R | PromiseLike<R>, options?: TimeoutOptions): Promise<R>
  close(): Promise<void>
  [Symbol.asyncDispose](): Promise<void>
}
export class Template<T extends Box | System = Box> {
  private constructor()
  readonly storage: "memory" | "file"
  readonly trainedPages: number
  readonly closed: boolean
  branch(): Promise<T>
  trained(exercise: (vm: T) => unknown | PromiseLike<unknown>, options?: {precise?: boolean}): Promise<Template<T>>
  sessions(options?: SessionOptions<T>): Promise<Sessions<T>>
  close(): void
  [Symbol.dispose](): void
  [Symbol.asyncDispose](): Promise<void>
}
export class Box {
  readonly transport: "pipe" | "shared"
  constructor(image?: string, options?: ImageOptions)
  static open(image?: string, options?: ImageOptions): Promise<Box>
  readonly image: string
  readonly closed:boolean
  readonly pid: number | undefined
  info(): Promise<VMInfo>
  metrics(): Promise<Metrics>
  balloon(targetMiB: number, options?: CallOptions & {wait_ms?:number}): Promise<BalloonInfo>
  call(op: string, fields?: RequestFields): Promise<Reply>
  checked(op: string, fields?: RequestFields): Promise<Reply>
  batch(requests: Array<RequestFields & {op: string}>, options?: {atomic?: boolean}): Promise<Reply[]>
  job(slot?: number): Job
  jobs(options?: CallOptions): Promise<JobStatus[]>
  popen(command: string | string[], options?: Omit<StartOptions,"stdin">): Promise<Process>
  attachProcess(id: number): Process
  processes(options?: CallOptions): Promise<ProcessInfo[]>
  startJob(command: string | string[], options?: StartOptions): Promise<Job>
  parallel(commands: JobCommand[], options?: ParallelOptions): Promise<Reply[]>
  execMany(commands: JobCommand[], options?: ExecManyOptions): Promise<Reply>
  runSteps(steps: ToolStep[], options?: ExecManyOptions): Promise<Reply>
  advance(milliseconds: number, options?: CallOptions): Promise<Reply>
  http(port: number, path?: string, options?: HTTPOptions): Promise<Response>
  termOpen(command?: string | string[], options?: TerminalOptions & Pick<CommandOptions,"cwd"|"env"|"stdin">): Promise<Reply>
  termIO(stdin?: string | Uint8Array, options?: TerminalOptions): Promise<Reply>
  termClose(): Promise<Reply>
  connect(port:number, options?:TimeoutOptions):Promise<Connection>
  connection(id:number):Connection
  connections(options?:CallOptions):Promise<ConnectionInfo[]>
  waitPort(port: number, options?: CallOptions & {timeout_ms?: number}): Promise<Reply>
  tcp(port: number, stdin?: string | Uint8Array, options?: LogOptions & {timeout_ms?: number}): Promise<Reply>
  python(source: string, options?: CellOptions & {forked?: boolean}): Promise<Reply>
  javascript(source: string, options?: CellOptions): Promise<Reply>
  shell(source: string, options?: CellOptions & {forked?: boolean}): Promise<Reply>
  trial(command: string | string[], options?: CommandOptions & {language?: "exec"}): Promise<Reply>
  trial(source: string, options: CellOptions & {language: "shell" | "python" | "javascript"}): Promise<Reply>
  trial(steps: ToolStep[], options: CellOptions & {language: "steps"; stop_on_error?: boolean}): Promise<Reply>
  cellClose(): Promise<Reply>
  /** remember: load the saved result of a slow command that ran after the same history. */
  exec(command: string | string[], options?: CommandOptions & {remember?: boolean}): Promise<Reply>
  execBytes(command: string | string[], options?: Omit<CommandOptions,"base64">): Promise<BinaryReply>
  read(path: string, options?: ReadOptions & {binary?: false}): Promise<string>
  read(path: string, options: ReadOptions & {binary: true}): Promise<Uint8Array>
  read(path: string, options: ReadOptions): Promise<string | Uint8Array>
  original(path: string, options?: ReadOptions & {binary?: false}): Promise<string>
  original(path: string, options: ReadOptions & {binary: true}): Promise<Uint8Array>
  original(path: string, options: ReadOptions): Promise<string | Uint8Array>
  readlink(path: string, options?: CallOptions & {original?: boolean; binary?: false}): Promise<string>
  readlink(path: string, options: CallOptions & {original?: boolean; binary: true}): Promise<Uint8Array>
  changes(glob?: string, options?: Omit<ScanOptions,"hidden"|"path">): Promise<Scan<ChangedEntry>>
  readMany(paths: string[], options?: Omit<ReadOptions,"offset"> & {binary?: false}): Promise<Record<string, string>>
  readMany(paths: string[], options: Omit<ReadOptions,"offset"> & {binary: true}): Promise<Record<string, Uint8Array>>
  readMany(paths: string[], options: Omit<ReadOptions,"offset">): Promise<Record<string, string | Uint8Array>>
  write(path: string, data: string | Uint8Array): Promise<Reply>
  put(path: string, data: string | Uint8Array | Artifact, options?: TransferOptions): Promise<Reply & {size_bytes:number}>
  get(path: string, options?: TransferOptions): Promise<Uint8Array>
  openArtifact(path: string, options?: TransferOptions): Promise<Artifact>
  apply(actions: Mutation[], options?: PatchOptions & {atomic?: boolean}): Promise<Reply>
  writeMany(files: Record<string, string | Uint8Array>, options?: CallOptions & {atomic?: boolean}): Promise<Reply>
  edit(path: string, old: string, data: string): Promise<Reply>
  patch(edits: Edit[], options?: PatchOptions): Promise<Reply>
  find(glob?: string, options?: ScanOptions): Promise<Scan<FileEntry>>
  search(query: string, options?: ScanOptions & {glob?: string; ignore_case?: boolean}): Promise<Scan<Match>>
  snapshot(name: string, options?: SaveOptions): Promise<Reply>
  park(name: string, options?: SaveOptions): Promise<Reply>
  saveVolume(name: string): Promise<Reply>
  pause(): Promise<Reply>
  resume(): Promise<Reply>
  stop(): Promise<Reply>
  boot(): Promise<Reply>
  restore(name: string): Promise<Reply>
  delete(name: string): Promise<Reply>
  mark(): Promise<Reply>
  rewind(): Promise<Reply>
  unmark(): Promise<Reply>
  createSavepoint(): Promise<number>
  rollback(ticket: number): Promise<Reply>
  release(ticket: number): Promise<Reply>
  trim(options?: CallOptions & {share_kernel?: boolean}): Promise<Reply>
  populateMemory(mib: number, options?: CallOptions & {workers?: number; offset_mib?: number}): Promise<Reply>
  prefetchMemory(maxMiB?: number, options?: CallOptions & {workers?: number; resident_only?: boolean}): Promise<Reply>
  prepareWrites(maxMiB: number, options?: CallOptions & {workers?: number; resident_only?: boolean}): Promise<Reply>
  template(options?: TemplateOptions): Promise<Template>
  sealTemplate(): Promise<Template>
  fork(options?: TemplateOptions): Promise<Box>
  close(): Promise<void>
  abort(reason?: Error): Promise<void>
  [Symbol.asyncDispose](): Promise<void>
}

export type SystemOptions = Pick<ImageOptions,"memory"|"cpus"|"sparseRam"|"prefetch"|"pagePolicy"|"pageReporting"|"diskMode"|"clock"|"transport"|"spinUs"> & {
  kernel?: string | null
  snapshot?: string
  drives?: string[]
  bootArgs?: string
  console?: "ttyS0" | "hvc0"
  port?: "raw" | "agent" | null
}
export type SystemInfo = {
  savepoint_depth: number
  savepoint_memory_bytes: number
  savepoint_disk_bytes: number
  savepoint_disk_shared_bytes: number
  savepoint_shared_bytes: number
  balloon?: BalloonInfo
  image: "system"
  system: true
  volume: string
  drives: string[]
  drive_sizes_mib: number[]
  generation_id?: string
  console: "ttyS0" | "hvc0"
  serial_port: "" | "raw" | "agent"
  port_connected: boolean
  console_dropped_bytes: number
  state: "ready" | "paused" | "stopped" | "halted"
  halt_reason?: HaltReason
  memory_mib: number
  vcpus: number
  kernel: string
  clock: "active" | "wall"
  suspended_us: number
  setup_us: number
  sparse_mib: number
  private_disk: boolean
  prefetch: boolean
  network: boolean
  link_side: number
  rx_packets: number
  tx_packets: number
  dropped_packets: number
}
export type Console = {data: Uint8Array; accepted: number; running: boolean}
export type PortIO = Console & {connected: boolean; console_full: boolean}
export type HaltReason = "reset" | "poweroff" | "crash" | "unknown"
export type Halt = {reason: HaltReason; data: Uint8Array; accepted: number}
export type SerialOptions = CallOptions & {timeout_ms?: number; max_bytes?: number}
export type SystemSave = CallOptions & {durable?: boolean; incremental?: boolean; track_changes?: boolean}
export interface System extends Pick<Box,
  "batch" | "advance" | "http" | "termOpen" | "termIO" | "termClose" | "job" | "jobs" | "execMany" | "runSteps" |
  "parallel" | "startJob" | "popen" | "attachProcess" | "processes" | "connect" | "connection" |
  "connections" | "waitPort" | "tcp" | "python" | "javascript" | "trial" | "cellClose" | "exec" | "execBytes" |
  "write" | "writeMany" | "apply" | "read" | "readlink" | "readMany" | "edit" | "patch" | "find" | "search" |
  "put" | "get" | "openArtifact"
> {}
export class System {
  readonly transport: "pipe" | "shared"
  constructor(disk: string, options?: SystemOptions)
  static open(disk: string, options?: SystemOptions): Promise<System>
  readonly closed:boolean
  readonly pid: number | undefined
  readonly image: "system"
  info(): Promise<SystemInfo>
  metrics(): Promise<Metrics>
  trim(options?: CallOptions): Promise<Reply>
  populateMemory(mib: number, options?: CallOptions & {workers?: number; offset_mib?: number}): Promise<Reply>
  prefetchMemory(maxMiB?: number, options?: CallOptions & {workers?: number; resident_only?: boolean}): Promise<Reply>
  prepareWrites(maxMiB: number, options?: CallOptions & {workers?: number; resident_only?: boolean}): Promise<Reply>
  balloon(targetMiB: number, options?: CallOptions): Promise<BalloonInfo>
  call(op: string, fields?: RequestFields): Promise<Reply>
  checked(op: string, fields?: RequestFields): Promise<Reply>
  console(data?: string | Uint8Array, options?: CallOptions & {wait_ms?:number; limit?:number; until?:string | Uint8Array; more_input?:boolean}): Promise<Console>
  portIO(data?: string | Uint8Array, options?: CallOptions & {wait_ms?:number; limit?:number; until?:string | Uint8Array; more_input?:boolean}): Promise<PortIO>
  waitAgent(options?: SerialOptions & {poll_ms?: number}): Promise<Uint8Array>
  portExpect(marker: string | Uint8Array,
             options?: SerialOptions & {data?:string | Uint8Array; poll_ms?:number}): Promise<Uint8Array>
  agentShell(source: string, options?: CellOptions & {forked?: boolean}): Promise<Reply>
  waitHalt(options?: SerialOptions & {data?: string | Uint8Array; poll_ms?: number}): Promise<Halt>
  powerCycle(options?: {force?: boolean}): Promise<Reply>
  expect(marker: string | Uint8Array,
         options?: SerialOptions & {data?:string | Uint8Array; poll_ms?:number}): Promise<Uint8Array>
  shell(command: string, options?: SerialOptions): Promise<Pick<Reply,"ok"|"code"|"stdout"|"stderr">>
  saveDisk(name: string, options?: {index?:number}): Promise<Reply>
  snapshot(name: string, options?: SystemSave): Promise<Reply>
  park(name: string, options?: SystemSave): Promise<Reply>
  restore(name: string): Promise<Reply>
  delete(name: string): Promise<Reply>
  pause(): Promise<Reply>
  resume(): Promise<Reply>
  stop(): Promise<Reply>
  boot(): Promise<Reply>
  mark(): Promise<Reply>
  rewind(): Promise<Reply>
  unmark(): Promise<Reply>
  createSavepoint(): Promise<number>
  rollback(ticket: number): Promise<Reply>
  release(ticket: number): Promise<Reply>
  template(options?: Pick<TemplateOptions,"storage">): Promise<Template<System>>
  fork(options?: Pick<TemplateOptions,"storage">): Promise<System>
  close(): Promise<void>
  abort(reason?: Error): Promise<void>
  [Symbol.asyncDispose](): Promise<void>
}
