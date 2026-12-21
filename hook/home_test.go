package main

import (
	"go/ast"
	"go/parser"
	"go/token"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// sessionPaths are the files one session owns, by name (#349).
var sessionPaths = map[string]func(cwd string) string{
	"state":         statePath,
	"events":        eventsPath,
	"picture":       func(cwd string) string { return picturePath(cwd, "s1") },
	"candidates":    func(cwd string) string { return candPath(cwd, "s1") },
	"scan":          cogScanPath,
	"ledger":        cogLedgerPath,
	"usefulness":    fbPath,
	"kb rules":      triggerCachePath,
	"kb rules mark": triggerTriedPath,
}

// panicLog keeps a test server's handler panic: net/http recovers it, so by itself it fails no test (#432).
type panicLog struct {
	mu   sync.Mutex
	seen []string
}

func (p *panicLog) Write(b []byte) (int, error) {
	if text := string(b); strings.Contains(text, "http: panic serving") {
		p.mu.Lock()
		p.seen = append(p.seen, text)
		p.mu.Unlock()
	}
	return os.Stderr.Write(b)
}

func (p *panicLog) all() []string {
	p.mu.Lock()
	defer p.mu.Unlock()
	return append([]string{}, p.seen...)
}

var handlerPanics = &panicLog{}

// hung is not a speed claim (hook-bench has those): only a call that hangs reaches it, on any runner (#432).
const hung = 2 * time.Minute

// TestMain drops the project of the session running the tests, so no test writes there (#349).
func TestMain(m *testing.M) {
	log.SetOutput(handlerPanics)
	os.Unsetenv("CLAUDE_PROJECT_DIR")
	root, err := os.MkdirTemp("", "mcm-hook-test-user")
	if err == nil {
		os.Setenv("HOME", root)
		os.Setenv("XDG_CONFIG_HOME", filepath.Join(root, ".config"))
		os.Setenv("APPDATA", filepath.Join(root, "AppData"))
	}
	code := m.Run()
	if seen := handlerPanics.all(); len(seen) > 0 && code == 0 {
		os.Stderr.WriteString("FAIL: " + strconv.Itoa(len(seen)) + " test server handler(s) panicked; the first:\n" + seen[0])
		code = 1
	}
	os.RemoveAll(root)
	os.Exit(code)
}

func slashDir(t *testing.T, dir string) string {
	t.Helper()
	return filepath.ToSlash(dir)
}

func spacedProject(t *testing.T) string {
	t.Helper()
	root := filepath.Join(project(t), "a home")
	for _, d := range []string{".git", ".claude"} {
		if err := os.MkdirAll(filepath.Join(root, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	return root
}

func TestASessionsFilesStayUnderTheDirectoryItStartedIn(t *testing.T) {
	home, visited := spacedProject(t), project(t)
	t.Setenv("CLAUDE_PROJECT_DIR", slashDir(t, home))
	for name, at := range sessionPaths {
		got := at(slashDir(t, visited))
		if rel, err := filepath.Rel(filepath.Join(home, ".claude"), got); err != nil || strings.HasPrefix(rel, "..") {
			t.Errorf("%s: a call in %s keeps its file at %s, outside the session's home %s", name, visited, got, home)
		}
		if got != at(slashDir(t, home)) {
			t.Errorf("%s: %s from the visited directory, %s from home", name, got, at(home))
		}
	}
}

func TestASessionStartedBelowAProjectRootKeepsItsFilesAtThatRoot(t *testing.T) {
	home, visited := project(t), project(t)
	launch := filepath.Join(home, "pkg", "deep")
	os.MkdirAll(launch, 0o755)
	t.Setenv("CLAUDE_PROJECT_DIR", slashDir(t, launch))
	want := filepath.Join(home, ".claude", "mcp-enforcement-state.json")
	if got := statePath(visited); got != want {
		t.Errorf("state at %s, want %s", got, want)
	}
}

func TestWithoutAUsableProjectDirTheFilesFollowTheEventAsBefore(t *testing.T) {
	home, visited := project(t), project(t)
	file := filepath.Join(home, "a-file")
	os.WriteFile(file, []byte("x"), 0o644)
	cases := map[string]string{"empty": "", "missing": filepath.Join(home, "gone"), "a file": file, "relative": "."}
	for label, value := range cases {
		t.Setenv("CLAUDE_PROJECT_DIR", value)
		for name, at := range sessionPaths {
			got, want := at(visited), filepath.Join(visited, ".claude")
			if !strings.HasPrefix(got, want+string(filepath.Separator)) {
				t.Errorf("CLAUDE_PROJECT_DIR %s, %s: %s is not under %s", label, name, got, want)
			}
		}
	}
	os.Unsetenv("CLAUDE_PROJECT_DIR")
	if root, err := os.MkdirTemp("", "mcm-hook-test-user"); err == nil {
		defer os.RemoveAll(root)
		os.Setenv("HOME", root)
		os.Setenv("XDG_CONFIG_HOME", filepath.Join(root, ".config"))
		os.Setenv("APPDATA", filepath.Join(root, "AppData"))
	}
	if got, want := statePath(visited), filepath.Join(visited, ".claude", "mcp-enforcement-state.json"); got != want {
		t.Errorf("unset: state at %s, want %s", got, want)
	}
	loose := t.TempDir()
	if got, want := eventsPath(loose), filepath.Join(loose, ".claude", "mcp-enforcement-events.jsonl"); got != want {
		t.Errorf("unset, no marker: events at %s, want %s", got, want)
	}
}

func listing(t *testing.T, root string) []string {
	t.Helper()
	var out []string
	filepath.Walk(root, func(p string, info os.FileInfo, err error) error {
		if err == nil && p != root {
			out = append(out, filepath.ToSlash(strings.TrimPrefix(p, root)))
		}
		return nil
	})
	sort.Strings(out)
	return out
}

func TestCallsFromAVisitedProjectCountInOneStateAndWriteNothingThere(t *testing.T) {
	quietHook(t)
	home, visited := spacedProject(t), project(t)
	os.Remove(filepath.Join(visited, ".claude"))
	t.Setenv("CLAUDE_PROJECT_DIR", slashDir(t, home))
	t.Setenv("MCM_MCP_URL", "")
	before := listing(t, visited)
	for _, cwd := range []string{home, visited, home, visited} {
		hookSays(t, slashDir(t, cwd), "Bash", bashIn("ls"))
	}
	hookSays(t, slashDir(t, visited), "Bash", bashIn("git add -A"))
	if after := listing(t, visited); strings.Join(after, "\n") != strings.Join(before, "\n") {
		t.Errorf("the visited project gained files: %v", after)
	}
	entry, _ := readState(filepath.Join(home, ".claude", "mcp-enforcement-state.json"))["s1"].(map[string]any)
	if n := getInt(entry, "builtin_calls"); n != 4 {
		t.Errorf("the session's one entry counts %d of the four calls", n)
	}
	raw, _ := os.ReadFile(filepath.Join(home, ".claude", "mcp-enforcement-events.jsonl"))
	if !strings.Contains(string(raw), `"pattern":"git-add-all"`) {
		t.Errorf("the denial made in the visited project is not in the session's log: %s", raw)
	}
}

const podmanRows = `{"rules": [{"id": "podman", "tool": "Bash", "action": "deny", "reason": "r", "when": {"program": ["podman"]}}]}`

func TestALocalRulesFileBelongsToTheProjectTheCallIsIn(t *testing.T) {
	quietHook(t)
	home, visited := project(t), project(t)
	os.WriteFile(filepath.Join(visited, ".claude", "mcm-rules.json"), []byte(podmanRows), 0o644)
	os.WriteFile(filepath.Join(home, ".claude", "mcm-rules.json"),
		[]byte(strings.ReplaceAll(podmanRows, "podman", "skopeo")), 0o644)
	t.Setenv("CLAUDE_PROJECT_DIR", slashDir(t, home))
	t.Setenv("MCM_MCP_URL", "")
	before := listing(t, visited)
	for cmd, want := range map[string][2]string{"podman ps": {"", "deny"}, "skopeo copy a b": {"deny", ""}} {
		for i, cwd := range []string{home, visited} {
			got, _ := hookSays(t, slashDir(t, cwd), "Bash", bashIn(cmd))["permissionDecision"].(string)
			if got != want[i] {
				t.Errorf("%q in %s: decision %q, want %q", cmd, map[int]string{0: "home", 1: "the visited project"}[i], got, want[i])
			}
		}
	}
	if after := listing(t, visited); strings.Join(after, "\n") != strings.Join(before, "\n") {
		t.Errorf("reading the visited project's rules wrote there: %v", after)
	}
}

func TestTheKnowledgeBaseRowsCacheIsReadFromTheSessionsHome(t *testing.T) {
	quietHook(t)
	home, visited := project(t), project(t)
	t.Setenv("CLAUDE_PROJECT_DIR", slashDir(t, home))
	t.Setenv("MCM_KB_RULES", "1")
	cacheDocs = map[string][]byte{}
	os.WriteFile(filepath.Join(home, ".claude", triggerCache), []byte(`{"at": 1}`), 0o644)
	if _, kbAt := ruleDocs(visited); kbAt != 1 {
		t.Errorf("a call in a visited project does not read the session's cached rows (kbAt %d)", kbAt)
	}
}

func TestTheSessionsServerAndProjectNameComeFromItsHome(t *testing.T) {
	home, visited := project(t), project(t)
	doc := func(url string) []byte {
		return []byte(`{"mcpServers": {"kb": {"type": "http", "url": "` + url + `"}}}`)
	}
	os.WriteFile(filepath.Join(home, ".mcp.json"), doc("http://127.0.0.1:1/home"), 0o644)
	t.Setenv("MCM_MCP_URL", "")
	t.Setenv("MCM_COGNITION_PROJECT", "")
	t.Setenv("CLAUDE_PROJECT_DIR", slashDir(t, home))
	if url, _ := mcpEndpoint(visited); url != "http://127.0.0.1:1/home" {
		t.Errorf("a call in a project with no .mcp.json lost the session's server: %q", url)
	}
	os.WriteFile(filepath.Join(visited, ".mcp.json"), doc("http://127.0.0.1:1/visited"), 0o644)
	if url, _ := mcpEndpoint(visited); url != "http://127.0.0.1:1/home" {
		t.Errorf("a visited project's .mcp.json replaced the session's server: %q", url)
	}
	if got := cogProject(visited); got != filepath.Base(home) {
		t.Errorf("the scan is for project %q, want the session's %q", got, filepath.Base(home))
	}
	t.Setenv("CLAUDE_PROJECT_DIR", "")
	if url, _ := mcpEndpoint(visited); url != "http://127.0.0.1:1/visited" {
		t.Errorf("with no project dir the event's own .mcp.json is not read: %q", url)
	}
}

// enclosing maps each use of a name or string in the shipped sources to the function it is in.
func enclosing(t *testing.T, hit func(ast.Node) bool) map[string]bool {
	t.Helper()
	fset := token.NewFileSet()
	names, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	found := map[string]bool{}
	for _, name := range names {
		if strings.HasSuffix(name, "_test.go") {
			continue
		}
		file, err := parser.ParseFile(fset, name, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		for _, decl := range file.Decls {
			where := "package level"
			if fn, ok := decl.(*ast.FuncDecl); ok {
				where = fn.Name.Name
			}
			ast.Inspect(decl, func(n ast.Node) bool {
				if n != nil && hit(n) {
					found[name+" "+where] = true
				}
				return true
			})
		}
	}
	return found
}

func placesOf(m map[string]bool) string {
	var out []string
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return strings.Join(out, ", ")
}

func TestOnlyNamedPlacesFindAProjectRootOrNameTheHookDirectory(t *testing.T) {
	roots := enclosing(t, func(n ast.Node) bool {
		call, ok := n.(*ast.CallExpr)
		if !ok {
			return false
		}
		id, ok := call.Fun.(*ast.Ident)
		return ok && id.Name == "findProjectRoot"
	})
	wantRoots := "admit.go scopeWords, rules_tools.go projectRoot, rules_tools.go ruleDocs, state.go sessionHome"
	if got := placesOf(roots); got != wantRoots {
		t.Errorf("findProjectRoot is called in:\n  %s\nwant:\n  %s\na session's file goes through homeFile; a new use here needs a reason", got, wantRoots)
	}
	dirs := enclosing(t, func(n ast.Node) bool {
		lit, ok := n.(*ast.BasicLit)
		if !ok || lit.Kind != token.STRING {
			return false
		}
		s, err := strconv.Unquote(lit.Value)
		return err == nil && s == ".claude"
	})
	wantDirs := "rules_tools.go ruleDocs, state.go homeFile, state.go package level"
	if got := placesOf(dirs); got != wantDirs {
		t.Errorf("\".claude\" is named in:\n  %s\nwant:\n  %s", got, wantDirs)
	}
}

func TestAHandlerThatPanicsIsKeptForTheEndOfTheRun(t *testing.T) {
	kept := &panicLog{}
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/bad" {
			var absent map[string]any
			_ = absent["query"].(string)
		}
	}))
	srv.Config.ErrorLog = log.New(kept, "", 0)
	srv.Start()
	defer srv.Close()
	if resp, err := http.Get(srv.URL + "/good"); err == nil {
		resp.Body.Close()
	}
	if seen := kept.all(); len(seen) != 0 {
		t.Fatalf("a handler that answered was kept as a panic: %v", seen)
	}
	if resp, err := http.Get(srv.URL + "/bad"); err == nil {
		resp.Body.Close()
	}
	// The client may send a GET again on a fresh connection, so one request can be two panics.
	seen := kept.all()
	if len(seen) == 0 || !strings.Contains(seen[0], "interface conversion") {
		t.Fatalf("kept %v", seen)
	}
	if len(handlerPanics.all()) != 0 {
		t.Error("this test's own panic reached the run's log")
	}
}
