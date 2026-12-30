"""One ordered guest call for strongly bounded workspace updates."""
import json
import subprocess
import unittest

from bloodbox import Box, AsyncBox, ROOT, ToolError


def write(path, data, **kw):
    return dict(kind="write", path=path, data=data, **kw)


def move(path, to):
    return dict(kind="move", path=path, to=to)


def remove(path):
    return dict(kind="remove", path=path)


class Workspace(unittest.TestCase):
    def exercise(self, vm):
        directory = dict(kind="mkdir", path="src/sub", parents=True)
        script = "#!/bin/sh\nprintf '%s' '☃'\n"
        data = bytes(range(256)) * 100
        actions = [directory, directory, write("src/a",script,mode=0o755),
                   move("src/a", "src/sub/hello"), write("src/b",data), write("z","")]
        result = vm.apply(actions, check="test ! -s z && ./src/sub/hello")
        self.assertEqual(result["stdout"], "☃", result)
        self.assertEqual(result["patch"], {"completed":6,"committed":True,"checked":True})
        self.assertEqual(vm.read("src/b", binary=True), data)
        self.assertFalse(vm.apply([dict(directory,parents=False)])["ok"])
        self.assertTrue(vm.apply([write("src/sub/hello", script)], check="test -x src/sub/hello")["ok"])
        # A failed rename never overwrites the destination.
        steps = [write("saved","keep"), move("src/b","z"), remove("src/b")]
        failure = vm.apply(steps)
        self.assertEqual(failure["patch"], dict(completed=1,failed_index=1,checked=False,committed=False))
        self.assertFalse(vm.call("read",path="saved")["ok"])
        partial = vm.apply(steps, atomic=False)
        self.assertTrue(partial["patch"]["partial"])
        self.assertEqual(vm.read("saved"),"keep")
        self.assertEqual(vm.read("z"),"")
        self.assertFalse(vm.apply([remove("src")])["ok"])
        self.assertEqual(vm.read("src/b", binary=True),data)
        done = vm.apply([remove("src/sub/hello"),remove("src/sub"),remove("src/b"),remove("src")])
        self.assertTrue(done["ok"], done)
        self.assertEqual(vm.exec("test ! -d src")["code"], 0)

    def test_fast(self):
        with Box() as vm:
            self.exercise(vm)

    @unittest.skipUnless((ROOT/"build/kernels/ubuntu/initrd").is_file(), "make compat")
    def test_stock(self):
        with Box("ubuntu",kernel="ubuntu",cpus=2) as vm:
            self.exercise(vm)

    def test_binary_and_bounds(self):
        with Box() as vm:
            data = {str(i):bytes([i,0,255])*10 for i in range(128)}
            self.assertEqual(vm.write_many(data)["patch"]["completed"],128)
            self.assertEqual(vm.read_many(data,binary=True),data)
            maximum = b"x" * (262144 - 14)
            vm.write_many({"x":maximum},atomic=False)
            with self.assertRaises(ToolError):
                vm.write_many({"x":maximum+b"!"})
            self.assertEqual(vm.read("x",binary=True),maximum)
            with self.assertRaises(ValueError):
                vm.write_many({**data,"more":"!"})
            with self.assertRaises(ValueError):
                vm.apply([write("x",""), dict(move("x","y"),data="lost")])
            with self.assertRaises(ValueError):
                vm.apply([write("z","")],atomic=False,dry_run=True)
            with self.assertRaises(ValueError):
                vm.apply([write("z","")],atomic=False,check="true")
            with self.assertRaises(ValueError):
                vm.apply([write("z","",mode=0o1000)])
            vm.write_many({"x":"☃\0ok","y":b""})
            self.assertEqual(vm.read_many(["x","y"]),{"x":"☃\0ok","y":""})

    def test_transaction(self):
        with Box() as vm:
            vm.write("initial","one")
            vm.mark()
            vm.write("initial","two")
            self.assertTrue(vm.shell("export MY_STATE=alive")["ok"])
            with vm.start_job("exec sleep 240") as job:
                pid = vm.jobs()[0]["pid"]
                action = [write("initial","three")]
                bad = vm.apply(action, check=f"kill {pid}; touch side; printf evidence; exit 5",
                               limit=4, capture="tail")
                self.assertEqual(bad["stdout"],"ence",bad)
                self.assertEqual(bad["code"],5)
                self.assertTrue(job.poll()["running"])
                self.assertEqual(vm.shell("printf %s \"$MY_STATE\"")["stdout"],"alive")
                self.assertEqual(vm.read("initial"),"two")
                self.assertFalse(vm.call("read",path="side")["ok"])
                timeout = vm.apply(action, check="sleep 10",timeout_ms=100)
                self.assertTrue(timeout["timed_out"])
                dry = vm.apply(action, check="cat initial",dry_run=True)
                self.assertEqual(dry["stdout"],"three")
                self.assertFalse(dry["patch"]["committed"])
                self.assertEqual(vm.read("initial"),"two")
                self.assertTrue(vm.apply(action, check="test -s initial")["patch"]["committed"])
                self.assertEqual(vm.read("initial"),"three")
            vm.rewind()
            vm.unmark()
            self.assertEqual(vm.read("initial"),"one")

    def test_validate_first_and_no_follow(self):
        with Box() as vm:
            vm.checked("exec",cmd="mkdir real; echo yes >real/good; ln -s real alias; ln -s real/good f")
            bad = [write("a"*256,""), write("/".join("a"*65),""), write(".bloodbox-write",""),
                   write("a\0b",""), move("real",".."), write("a","",mode=512),
                   dict(kind="write",path="a"), dict(kind="erase",path="a"),
                   write("a","!",base64=True),dict(kind="mkdir",path="a",mode=0),
                   dict(kind="remove",path="f",data=""),move("real","/")]
            for a in bad:
                with self.subTest(a=a):
                    result = vm.call("apply",actions=[write("first",""),a],atomic=False)
                    self.assertFalse(result["ok"], result)
                    self.assertNotIn("patch", result)
            self.assertFalse(vm.call("read",path="first")["ok"])
            for action in (write("alias/good",""),write("f",""),move("real/good","alias/bad"),
                           remove("alias/good"),dict(kind="mkdir",path="alias/sub",parents=True)):
                self.assertFalse(vm.apply([action],atomic=False)["ok"])
            self.assertTrue(vm.apply([move("alias","renamed"),remove("renamed"),remove("f")])["ok"])
            self.assertEqual(vm.read("real/good"),"yes\n")
            vm.pause()
            self.assertFalse(vm.apply([remove("real/good")])["ok"])
            vm.resume()
            self.assertEqual(vm.read("real/good"),"yes\n")

    def test_mcp(self):
        def call(name, **args):
            return {"method":"tools/call","params":{"name":name,"arguments":args}}
        actions = [write("x","new")]
        reqs = [{"method":"initialize","params":{}}, {"method":"tools/list"},
                call("apply",actions=[dict(actions[0],op="stop")]),
                call("apply",actions=actions,atomic=False),
                call("apply",actions=actions,check="cat x; exit 2"),
                call("read",path="x"), call("apply",actions=actions), call("read",path="x")]
        rows = subprocess.run([ROOT/"bloodbox","mcp","alpine"], cwd=ROOT, timeout=30, check=True,
            input="".join(json.dumps(dict(jsonrpc="2.0",id=i,**q))+"\n" for i,q in enumerate(reqs)),
            capture_output=True,text=True)
        replies = [json.loads(r) for r in rows.stdout.splitlines()]
        self.assertIn("apply",{t["name"] for t in replies[1]["result"]["tools"]})
        for i in (2,3):
            self.assertEqual(replies[i]["error"]["code"],-32602)
        def output(i):
            return json.loads(replies[i]["result"]["content"][0]["text"])
        self.assertFalse(output(4)["patch"]["committed"])
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertTrue(output(6)["patch"]["committed"])
        self.assertEqual(output(7)["stdout"],"new")


class AsyncWorkspace(unittest.IsolatedAsyncioTestCase):
    async def test_group(self):
        async with AsyncBox() as vm:
            await vm.write_many({"x":"a","y":b"\0"})
            result = await vm.apply([move("x","file"),remove("y")],check="cat file")
            self.assertEqual(result["stdout"],"a")
            self.assertEqual(await vm.read("file"),"a")
