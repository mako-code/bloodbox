"""Small multi-file projects with independent, observable type errors."""
from dataclasses import dataclass

if __package__:
    from .measure import ROOT, require
else:
    from measure import ROOT, require


@dataclass(frozen=True)
class Project:
    image: str
    server: tuple[str, ...]
    config: str
    config_text: str
    source: str
    source_text: str
    file: str
    program: str
    language: str
    line: int
    char: int
    symbol: str
    variable: str
    problem: int | str

    @property
    def fixed(self):
        return self.program.replace("(25)", '("friend")')

    def install(self, vm):
        if self.language == "go":
            vm.put("gopls", (ROOT / "build/guest-gopls").read_bytes())
            vm.checked("exec", cmd="chmod 700 gopls")
        r = vm.write_many({self.file:self.program, self.source:self.source_text,
                           self.config:self.config_text}, atomic=False)
        require(r["ok"], r)

    def start(self, vm):
        env = {"GOMAXPROCS": "2"}
        if self.language == "go":
            env.update(PATH="/usr/local/go/bin:/usr/bin:/bin", GOPROXY="off", GOSUMDB="off",
                       GOTELEMETRY="off", GOTOOLCHAIN="local", GOCACHE="/tmp/gocache",
                       GOPATH="/tmp/go", XDG_CACHE_HOME="/tmp")
        return vm.lsp(self.server, env=env)

    def hover(self, server):
        r = server.hover(self.file, self.line, self.char)
        require(r and self.symbol in r["contents"]["value"] and "string" in r["contents"]["value"], r)
        return r["contents"]["value"]

    def diagnose(self, server, *, fixed=False):
        items = server.diagnostics(self.file)["items"]
        codes = [item["code"] for item in items if item.get("severity") == 1]
        require(codes == ([] if fixed else [self.problem]), items)
        return codes

    def change(self, server, *, version=2):
        server.change_document(self.file, self.fixed, version=version)
        self.diagnose(server, fixed=True)
        require(server.vm.read(self.file) == self.program, "language server modified the workspace")
        return self.hover(server)

    def check_navigation(self, server):
        here = (self.file, self.line, self.char)
        locations = server.definition(*here)
        source = "file:///workspace/" + self.source
        require(locations and locations[0]["uri"] == source, locations)
        refs = {r["uri"] for r in server.references(*here)}
        require(refs == {source, "file:///workspace/" + self.file}, refs)
        names = {s["name"] for s in server.symbols(self.file)}
        require(self.variable in names, names)
        if self.language == "typescript":
            items = server.completion(self.file, 2, 7)["items"]
            require(any(item["label"] == "toUpperCase" for item in items), "string completion missing")


TYPESCRIPT = Project(
    "typescript", ("tsc","--lsp","--stdio"), "tsconfig.json",
    '{"compilerOptions":{"strict":true,"target":"ES2024","noEmit":true,"moduleResolution":"bundler"},"include":["*.ts"]}',
    "util.ts", "export function greet(person: string) {return 'Hello ' + person}\n",
    "app.ts", 'import { greet } from "./util";\nconst result = greet(25);\nresult.toUpperCase();\n',
    "typescript", 1, 16, "greet", "result", 2345,
)
GO = Project("golang", ("./gopls","serve"), "go.mod", "module guest.test/greeter\n\ngo 1.26\n",
             "util.go", 'package greeter\n\nfunc Greet(person string) string {return "Hello " + person}\n',
             "app.go", "package greeter\n\nvar Result = Greet(25)\n",
             "go", 2, 15, "Greet", "Result", "IncompatibleAssign")
