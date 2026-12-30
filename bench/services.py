#!/usr/bin/env python3
"""Check live application state, TCP, transaction outcomes, and independent disks."""
import argparse
from contextlib import contextmanager, ExitStack
import hashlib
from pathlib import Path
import re
import struct
import uuid

from measure import Box, ROOT, Run, guest, pss, require, timed
from bloodbox import Volume
from stress import memory_check


def name():
    return "svc-"+uuid.uuid4().hex


def expect(value, expected):
    require(value == expected, f"received {str(value)[:160]}, expected {str(expected)[:160]}")


@contextmanager
def drives():
    base, saved = Volume.create(name(), 512), Volume(name())
    try:
        yield base,saved
    finally:
        if saved in Volume.list():
            saved.delete()
        base.delete()


def profile(suite, workload, seed, exercise, count):
    """Use one sealed source, then time through the first checked response."""
    labels = ["plain","coarse","precise"]
    samples = {key:[] for key in labels}
    costs = {"plain":0}
    with ExitStack() as stack:
        variants = {"plain":seed}
        for key in labels[1:]:
            costs[key], template = timed(seed.trained,exercise,precise=(key=="precise"))
            variants[key] = stack.enter_context(template)
        for i in range(count):
            order = labels[i%3:]+labels[:i%3]
            if i%2: order.reverse()
            for key in order:
                elapsed,child=timed(variants[key].branch)
                with child:
                    checked,_ = timed(exercise,child)
                    info = child.info()
                    if key!="plain" and info["prefetch"]:
                        expect(info["hint_pages"],variants[key].trained_pages)
                    samples[key].append(dict(branch_us=elapsed,first_us=checked,ready_us=elapsed+checked,
                            pss_kib=pss(child),hint_us=info["hint_us"],pages=info["hint_pages"]))
        for key in labels:
            suite.record(workload+"-first-response",samples[key], strategy=key,
                         profile_us=costs[key],pages=variants[key].trained_pages)


def transactions(vm, suite, stream, commit, rollback, rounds, workload, training):
    """Start with an open transaction. Read its reply in independent timelines."""
    snapshot = name()
    save, _ = timed(vm.snapshot, snapshot)
    try:
        make, seed = timed(vm.template)
        with seed:
            if training:
                profile(suite, workload, seed, lambda child:rollback(child.connection(stream.id)), training)
            mark, _ = timed(vm.mark)
            samples = []
            for i in range(rounds):
                before = vm.connections()
                elapsed, fork = timed(seed.branch)
                with fork:
                    expect(fork.connections(),before)
                    channel = fork.connection(stream.id)
                    first, _ = timed(rollback, channel)
                    channel.close()
                    expect(fork.connections(),[])
                    again, _ = timed(fork.rewind)
                    expect(fork.connections(),before)
                    replay, _ = timed(commit, fork.connection(stream.id))
                    mem = memory_check(fork)
                    size = pss(fork)
                parent, _ = timed(commit,stream)
                reset, _ = timed(vm.rewind)
                expect(vm.connections(),before)
                samples.append(dict(branch_us=elapsed, rollback_us=first, branch_rewind_us=again,
                                    replay_commit_us=replay, parent_commit_us=parent,
                                    parent_rewind_us=reset, branch_kib=size, **mem))
            vm.unmark()
        # Commit before restoring to show that the named file owns its
        # own CPU, sockets and disk contents even after a later write.
        commit(stream)
        restore, _ = timed(vm.restore, snapshot)
        expect(vm.connections(),before)
        rollback(stream)
        suite.record(workload+"-transactions",samples, snapshot_us=save,template_us=make,
                     mark_us=mark, restore_us=restore, open_connections=len(before))
    finally:
        vm.delete(snapshot)


# Minimal PostgreSQL 3.0 test client. Consume exactly through ReadyForQuery,
# never cache a suffix in the controller across a mark or branch. Only the
# fixture guest uses trust authentication, on its isolated loopback.
def pg_read(c):
    rows = []
    for _ in range(256):
        kind,size = struct.unpack("!cI",c.readexactly(5))
        require(4 <= size <= 65536,"unexpected PostgreSQL message length")
        data = c.readexactly(size-4)
        if kind == b"E":
            raise RuntimeError(data[:512])
        if kind == b"R":
            expect(data,b"\0"*4)
        if kind == b"D":
            require(len(data)>=6 and struct.unpack("!HI",data[:6]) == (1,len(data)-6),
                    "expected one non-null field")
            rows.append(data[6:].decode("ascii"))
        if kind == b"Z":
            return rows,data
    raise RuntimeError("no ReadyForQuery")


def pg_start(c):
    payload = b"user\0agent\0database\0postgres\0\0"
    c.sendall(struct.pack("!II",len(payload)+8,196608)+payload)
    expect(pg_read(c),([],b"I"))


def query(c,sql,expected=None,state=b"I"):
    payload = sql.encode("ascii")+b"\0"
    c.sendall(b"Q"+struct.pack("!I",len(payload)+4)+payload)
    expect(pg_read(c),([] if expected is None else [str(expected)],state))


def pg_check(c,count):
    query(c,"""select concat(count(*),':',
        coalesce(sum(delta),0)=(select sum(abalance) from pgbench_accounts),':',
        coalesce(sum(delta),0)=(select sum(tbalance) from pgbench_tellers),':',
        coalesce(sum(delta),0)=(select sum(bbalance) from pgbench_branches))
        from pgbench_history""", f"{count}:t:t:t")


@contextmanager
def postgres(vm):
    with vm.start_job(["postgres","-D","/data/db","-k","/tmp","-h","127.0.0.1"]) as job:
        try:
            guest(vm,"until pg_isready -q -h /tmp -d postgres; do sleep 0.02; done",timeout_ms=15000)
            with vm.connect(5432) as c:
                pg_start(c)
                yield c
            guest(vm,"pg_ctl stop -D /data/db -m fast -t 25",timeout_ms=30000)
            require(job.wait(10000)["ok"], "postgres did not exit cleanly")
        except Exception as e:
            if not vm.closed:
                e.add_note("guest postgres log: "+job.poll(limit=1024)["stderr"])
            raise


def pg_work(suite,args,opts):
    total = args.clients*args.transactions
    with drives() as (base,saved):
        with Box("postgres",volume=base,**opts) as vm:
            version=guest(vm,"postgres --version").strip()
            setup, _ = timed(guest,vm,"initdb -A trust --no-locale -E UTF8 -D /data/db "
                             "-c shared_buffers=32MB -c max_connections=48",timeout_ms=60000)
            with postgres(vm) as c:
                for opt in ("fsync","full_page_writes","synchronous_commit","data_checksums"):
                    query(c,"show "+opt,"on")
                query(c,"create table trial (n integer); insert into trial values(5)")
                init, _ = timed(guest,vm,"pgbench -h /tmp -i -s 1 postgres",timeout_ms=60000)
                command = f"pgbench -h /tmp -c {args.clients} -j {min(args.clients,opts['cpus'])} -t {args.transactions} postgres"
                elapsed,text = timed(guest,vm,command,timeout_ms=120000)
                require(f"number of transactions actually processed: {total}/{total}\n" in text
                        and "number of failed transactions: 0 " in text, text)
                pg_check(c,total)
                suite.record("pgbench",[dict(initdb_us=setup,init_us=init,run_us=elapsed,
                    transactions_per_s=total*1e6/elapsed, pss_kib=pss(vm), **memory_check(vm))],
                    clients=args.clients,transactions=total,protocol="simple",version=version,output=text)
                query(c,"begin; update trial set n=15; select n from trial",15,b"T")
                transactions(vm,suite,c,
                    lambda channel:query(channel,"commit; select n from trial",15),
                    lambda channel:query(channel,"rollback; select n from trial",5),args.branches,"postgres",args.training)
                pg_check(c,total)
                query(c,"update trial set n=7")
            saved_us,_ = timed(vm.save_volume,saved.name)
        with Box("postgres",volume=saved,**opts) as vm:
            verify_us,text = timed(guest,vm,"pg_checksums --check -D /data/db",timeout_ms=60000)
            require(re.search(r"Bad checksums:\s+0\b",text) and re.search(r"Files scanned:\s+[1-9]",text), text)
            with postgres(vm) as c:
                query(c,"select n from trial",7)
                pg_check(c,total)
            suite.record("postgres-reboot",[dict(export_us=saved_us, checksums_us=verify_us,
                         **memory_check(vm))], history_rows=total, output=text)


def resp(*args):
    return b"*%d\r\n"%len(args)+b"".join(b"$%d\r\n"%len(x)+x+b"\r\n" for x in args)


def exchange(c,request,expected):
    c.sendall(request)
    expect(c.readexactly(len(expected)),expected)


def redis_batch(c,first,count,write):
    req,expected = bytearray(),bytearray()
    for i in range(first,first+count):
        key = b"key:%d"%i
        value = hashlib.sha512(key).digest()
        if write:
            req.extend(resp(b"SET",key,value))
            expected.extend(b"+OK\r\n")
        req.extend(resp(b"GET",key))
        expected.extend(b"$64\r\n"+value+b"\r\n")
    exchange(c,bytes(req),bytes(expected))
    return len(req)+len(expected)


@contextmanager
def redis(vm,write):
    argv = ["redis-server","--bind","127.0.0.1","--dir","/data","--save","","--daemonize","no"]
    with vm.start_job(argv) as job:
        guest(vm,"until [ \"$(redis-cli ping)\" = PONG ]; do sleep 0.02; done",timeout_ms=15000)
        with vm.connect(6379) as c:
            exchange(c,resp(b"PING"),b"+PONG\r\n")
            yield c
        guest(vm,"redis-cli shutdown "+("save" if write else "nosave"))
        require(job.wait(10000)["ok"],"redis did not exit cleanly")


def redis_work(suite,args,opts):
    with drives() as (base,saved):
        with Box("redis",volume=base,**opts) as vm, ExitStack() as stack:
            version = guest(vm,"redis-server --version").strip()
            c = stack.enter_context(redis(vm,True))
            samples = []
            for i in range(0,args.keys,128):
                count = min(128,args.keys-i)
                elapsed,size = timed(redis_batch,c,i,count,True)
                samples.append(dict(batch_us=elapsed,keys=count,wire_bytes=size,commands_per_s=2*count*1e6/elapsed))
            exchange(c,resp(b"DBSIZE"),b":%d\r\n"%args.keys)
            suite.record("redis-sets-and-gets",samples,keys=args.keys,version=version)
            exchange(c,resp(b"MULTI")+resp(b"SET",b"trial",b"new"),b"+OK\r\n+QUEUED\r\n")
            get = resp(b"GET",b"trial")
            transactions(vm,suite,c,
                lambda chan:exchange(chan,resp(b"EXEC")+get,b"*1\r\n+OK\r\n$3\r\nnew\r\n"),
                lambda chan:exchange(chan,resp(b"DISCARD")+get,b"+OK\r\n$-1\r\n"),args.branches,"redis",args.training)
            stack.close()
            save,_ = timed(vm.save_volume,saved.name)
        with Box("redis",volume=saved,**opts) as vm, redis(vm,False) as c:
            exchange(c,resp(b"DBSIZE"),b":%d\r\n"%args.keys)
            samples = []
            for i in range(0,args.keys,128):
                count = min(128,args.keys-i)
                elapsed,size = timed(redis_batch,c,i,count,False)
                samples.append(dict(batch_us=elapsed,keys=count,wire_bytes=size))
            suite.record("redis-reboot",samples, verified=args.keys, export_us=save, **memory_check(vm))


NGINX = """worker_processes 2;
pid /workspace/ng.pid;
error_log stderr warn;
events { worker_connections 128; }
http {
    access_log off;
    client_body_temp_path body;
    proxy_temp_path proxy;
    fastcgi_temp_path fcgi;
    scgi_temp_path scgi;
    uwsgi_temp_path uwsgi;
    server { listen 127.0.0.1:8080; root /workspace/www; }
}
"""


def web_work(suite,args,opts):
    def get(vm,body):
        response = vm.http(8080,"/content")
        expect((response.status,response.body),(200,body))
    data = bytes(range(256))*4
    with Box("nginx", **opts) as vm:
        version = guest(vm, "nginx -v 2>&1").strip()
        require(vm.apply([dict(kind="mkdir",path="www"),dict(kind="write",path="www/content",data=data),
                          dict(kind="write",path="nginx.conf",data=NGINX)])["ok"],"nginx setup failed")
        command = ["nginx","-p","/workspace/","-c","nginx.conf","-g","daemon off;","-e","stderr"]
        with vm.start_job(command) as job:
            try:
                vm.wait_port(8080)
                get(vm,data)
                samples = []
                for i in range(args.requests):
                    elapsed,_ = timed(get,vm,data)
                    samples.append(dict(request_us=elapsed))
                suite.record("nginx",samples, version=version, body_bytes=len(data), **memory_check(vm))
                forks = []
                with vm.template() as seed:
                    if args.training:
                        profile(suite,"nginx",seed,lambda child:get(child,data),args.training)
                    for i in range(args.branches):
                        took,child = timed(seed.branch)
                        with child:
                            first,_ = timed(get,child,data)
                            other = b"fork"+str(i).encode()
                            child.write("www/content",other)
                            get(child,other)
                            reset,_ = timed(child.rewind)
                            get(child,data)
                            forks.append(dict(branch_us=took,first_us=first,rewind_us=reset, **memory_check(child)))
                            get(vm,data)
                suite.record("nginx-live-forks",forks)
            except Exception as e:
                e.add_note(job.poll(limit=1024)["stderr"])
                raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--services",choices=["postgres","redis","nginx"],nargs="+",default=["postgres","redis","nginx"])
    parser.add_argument("--clients",type=int,default=8)
    parser.add_argument("--transactions",type=int,default=2000,help="pgbench transactions per client")
    parser.add_argument("--keys",type=int,default=32768,help="redis binary values")
    parser.add_argument("--requests",type=int,default=2000,help="nginx requests")
    parser.add_argument("--branches",type=int,default=8)
    parser.add_argument("--training",type=int,default=0,help="matched trials of request-specific training")
    parser.add_argument("--cpus",type=int,default=4,choices=[1,2,4,8])
    parser.add_argument("--kernel",choices=["ubuntu"])
    parser.add_argument("--output",type=Path)
    args = parser.parse_args()
    require(1<=args.clients<=32 and args.training>=0 and min(args.transactions,args.keys,args.requests,args.branches)>0,
            "use 1-32 clients and positive counts")
    opts = dict(cpus=args.cpus,memory=768,kernel=args.kernel)
    extra = ["kernels/ubuntu/vmlinuz","kernels/ubuntu/initrd"] if args.kernel else ["vmlinux-storage","vmlinux-smp"]
    tag = "-ubuntu" if args.kernel else ""
    suite = Run(args.output or ROOT/"bench/results"/f"services{tag}.json",
                [f"{s}.sqfs" for s in args.services]+extra,"Application consistency across live TCP branches, disk exports and reboots")
    suite.data.update(settings=opts)
    for service in args.services:
        {"postgres":pg_work,"redis":redis_work,"nginx":web_work}[service](suite,args,opts)
    suite.finish()


if __name__=="__main__":
    main()
