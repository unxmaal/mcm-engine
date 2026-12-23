package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

const (
	frobRow = `{"id": "kb-12", "kb": "RULE #12", "tool": "Bash", "action": "deny", "reason": "frobnicate eats the disk", "instead": "use widget", "when": {"program": ["frobnicate"]}}`
	frobDoc = `{"version": 1, "rows": [` + frobRow + `], "programs": {}, "define": {}}`
)

func kbHook(t *testing.T) string {
	t.Helper()
	quietHook(t)
	t.Setenv("MCM_KB_RULES", "")
	t.Setenv("MCM_MCP_URL", "")
	forgetRuleCache()
	t.Cleanup(forgetRuleCache)
	return project(t)
}

func forgetRuleCache() { cacheDocs = map[string][]byte{} }

func writeCache(t *testing.T, root, doc string) string {
	t.Helper()
	path := triggerCachePath(root)
	writeFile(t, path, doc)
	forgetRuleCache()
	return path
}

func cacheAt(at float64, rules string) string {
	return `{"version": 1, "at": ` + strconv.FormatFloat(at, 'f', 3, 64) + `, "rules": [` + rules + `]}`
}

func cacheOf(rules string) string { return cacheAt(float64(nowEpoch()), rules) }

func freshHead() string {
	return `{"version": 1, "at": ` + strconv.FormatFloat(float64(nowEpoch()), 'f', 3, 64) + `,`
}

// age makes the cache and the note of the last try look this old.
func age(t *testing.T, root string, d time.Duration) {
	t.Helper()
	then := time.Now().Add(-d)
	for _, p := range []string{triggerCachePath(root), triggerTriedPath(root)} {
		if _, err := os.Stat(p); err == nil {
			if err := os.Chtimes(p, then, then); err != nil {
				t.Fatal(err)
			}
		}
	}
}

type triggerServer struct {
	mu    sync.Mutex
	tools []string
}

func (s *triggerServer) asked(name string) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	n := 0
	for _, tool := range s.tools {
		if tool == name {
			n++
		}
	}
	return n
}

func (s *triggerServer) total() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.tools)
}

// triggerKB answers list_triggers with what reply returns, and any other tool with a miss.
func triggerKB(t *testing.T, reply func() (text string, isError bool)) *triggerServer {
	t.Helper()
	s := &triggerServer{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var msg map[string]any
		json.NewDecoder(r.Body).Decode(&msg)
		w.Header().Set("Content-Type", "application/json")
		switch msg["method"] {
		case "initialize":
			json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": msg["id"],
				"result": map[string]any{"protocolVersion": "2025-03-26", "capabilities": map[string]any{}}})
		case "tools/call":
			name, _ := msg["params"].(map[string]any)["name"].(string)
			s.mu.Lock()
			s.tools = append(s.tools, name)
			s.mu.Unlock()
			text, isError := miss, false
			if name == "list_triggers" {
				text, isError = reply()
			}
			json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": msg["id"],
				"result": map[string]any{"content": []any{map[string]any{"type": "text", "text": text}}, "isError": isError}})
		default:
			w.WriteHeader(http.StatusAccepted)
		}
	}))
	t.Cleanup(srv.Close)
	t.Setenv("MCM_MCP_URL", srv.URL)
	return s
}

func fetchOnce(root string) {
	fetchTriggers(map[string]any{"session_id": "s1"}, root, triggerBudget)
	forgetRuleCache()
}

func triggerEvents(t *testing.T, root string) []map[string]any {
	t.Helper()
	raw, _ := os.ReadFile(eventsPath(root))
	var out []map[string]any
	for _, line := range strings.Split(string(raw), "\n") {
		var rec map[string]any
		if json.Unmarshal([]byte(line), &rec) == nil && rec["action"] == "triggers" {
			out = append(out, rec)
		}
	}
	return out
}

func TestRowsInTheCacheAreAddedToTheTable(t *testing.T) {
	root := kbHook(t)
	if rulesFor(root) != defaultRules() {
		t.Fatal("with no cache the table is not the embedded one")
	}
	writeCache(t, root, freshHead()+`
	  "programs": {"frobnicate": {"value_flags": ["--ctx"]}},
	  "define": {"frob-eat": {"program": ["frobnicate"], "sub": [["eat"]]}},
	  "rules": [{"id": "kb-12", "kb": "RULE #12", "tool": "Bash", "action": "deny", "reason": "frobnicate eats the disk", "when": {"ref": "frob-eat"}},
	            {"id": "kb-13", "tool": "Write", "action": "ask", "reason": "no notes", "when": {"path": {"ext": ["note"]}}}]}`)
	table := rulesFor(root)
	if len(table.rules) != len(rowCommands)+2 {
		t.Fatalf("%d rows", len(table.rules))
	}
	for cmd, want := range map[string]string{
		"frobnicate --ctx prod eat": "kb-12",
		"frobnicate sleep":          "",
		"git add -A":                "git-add-all",
	} {
		if got := deniedBy(table, cmd, denyContext{cwd: root}); got != want {
			t.Errorf("%q denied by %q, want %q", cmd, got, want)
		}
	}
	got := hookSays(t, root, "Bash", bashIn("frobnicate eat"))
	reason, _ := got["permissionDecisionReason"].(string)
	if got["permissionDecision"] != "deny" || !strings.Contains(reason, "RULE #12") || !strings.Contains(reason, "kb-12") {
		t.Errorf("the hook said %v", got)
	}
	got = hookSays(t, root, "Write", fileIn(filepath.Join(root, "a.note")))
	reason, _ = got["permissionDecisionReason"].(string)
	if got["permissionDecision"] != "ask" || !strings.Contains(reason, "knowledge base") {
		t.Errorf("a cache row with no kb does not show where it is from: %v", got)
	}
}

func TestTheCacheCannotTurnOffOrReplaceWhatIsBuiltIn(t *testing.T) {
	root := kbHook(t)
	writeCache(t, root, freshHead()+`
	  "programs": {"git": {}, "podman": {"value_flags": ["--url"]}},
	  "define": {"test-runner": {"program": ["never-a-test-runner"]}},
	  "rules": [{"id": "git-add-all", "off": true},
	            {"id": "fixture-gh-merge", "tool": "Bash", "action": "deny", "reason": "weak", "when": {"program": ["never"]}},
	            {"id": "pytest-n-auto", "tool": "Bash", "action": "mark", "set": ["x"], "when": {"program": ["never"]}},
	            {"id": "kb-9", "off": true},
	            {"id": "kb-9", "tool": "Bash", "action": "deny", "reason": "r", "when": {"program": ["podman"], "sub": [["rm"]]}}]}`)
	table := rulesFor(root)
	for cmd, want := range map[string]string{
		"git add -A":                             "git-add-all",
		"git -C /x add -A":                       "git-add-all",
		"gh pr merge 3":                          "fixture-gh-merge",
		"pytest -n auto":                         "pytest-n-auto",
		"pytest tests | tail && git commit -m x": "piped-test-then-commit",
		"podman --url u rm x":                    "kb-9",
	} {
		if got := deniedBy(table, cmd, denyContext{cwd: root}); got != want {
			t.Errorf("%q denied by %q, want %q", cmd, got, want)
		}
	}
	if len(table.rules) != len(rowCommands)+1 {
		t.Errorf("%d rows", len(table.rules))
	}
	for _, r := range table.rules {
		if r.ID == "fixture-gh-merge" && r.Reason == "weak" {
			t.Error("a cache row replaced a built-in row")
		}
	}
}

func TestLocalFilesKeepFullPowerOverCacheRows(t *testing.T) {
	root := kbHook(t)
	writeCache(t, root, cacheOf(frobRow+`, {"id": "kb-13", "tool": "Bash", "action": "deny", "reason": "r", "when": {"program": ["widget"]}}`))
	writeFile(t, filepath.Join(root, ".claude", "mcm-rules.json"), `{"rules": [
	  {"id": "kb-12", "off": true},
	  {"id": "kb-13", "tool": "Bash", "action": "deny", "reason": "mine", "when": {"program": ["gizmo"]}},
	  {"id": "git-add-all", "off": true}]}`)
	table := rulesFor(root)
	for cmd, want := range map[string]string{"frobnicate x": "", "widget x": "", "gizmo x": "kb-13", "git add -A": ""} {
		if got := deniedBy(table, cmd, denyContext{cwd: root}); got != want {
			t.Errorf("%q denied by %q, want %q", cmd, got, want)
		}
	}
}

func TestABadCacheIsIgnored(t *testing.T) {
	root := kbHook(t)
	big := cacheOf(frobRow + strings.Repeat(" ", rulesFileCap))
	for name, doc := range map[string]string{"not json": "{nope", "a list": "[]", "empty": "", "no version": `{"rules": [` + frobRow + `]}`,
		"another version": `{"version": 2, "rules": [` + frobRow + `]}`, "rows not a list": `{"version": 1, "rules": 7}`, "too big": big} {
		writeCache(t, root, doc)
		table := rulesFor(root)
		if len(table.rules) != len(rowCommands) || deniedBy(table, "frobnicate x", denyContext{cwd: root}) != "" {
			t.Errorf("%s: the cache was used", name)
		}
		if got := hookSays(t, root, "Bash", bashIn("git add -A")); got["permissionDecision"] != "deny" {
			t.Errorf("%s: the hook said %v", name, got)
		}
	}
	writeCache(t, root, cacheOf(`{"id": "kb-1", "tool": "Bash", "action": "deny", "when": {"moon": 1}}, 7, `+frobRow))
	if got := deniedBy(rulesFor(root), "frobnicate x", denyContext{cwd: root}); got != "kb-12" {
		t.Errorf("a bad row took the good ones with it: %q", got)
	}
}

func TestTheSwitchTurnsCacheRowsOff(t *testing.T) {
	root := kbHook(t)
	writeCache(t, root, cacheOf(frobRow))
	kb := triggerKB(t, func() (string, bool) { return frobDoc, false })
	age(t, root, time.Hour)
	for _, off := range []string{"0", "off", "false", "no"} {
		t.Setenv("MCM_KB_RULES", off)
		forgetRuleCache()
		if rulesFor(root) != defaultRules() {
			t.Errorf("MCM_KB_RULES=%s: the cache was read", off)
		}
		fetchOnce(root)
	}
	if n := kb.total(); n != 0 {
		t.Errorf("%d requests with the switch off", n)
	}
}

func TestTheCacheIsReadOncePerProcessAndNotForAToolNoRowNames(t *testing.T) {
	root := kbHook(t)
	path := writeCache(t, root, cacheOf(frobRow))
	if tableFor("Write", root) != nil || tableFor("Read", root) != nil {
		t.Error("a table was built for a tool no row names")
	}
	if got := deniedBy(rulesFor(root), "frobnicate x", denyContext{cwd: root}); got != "kb-12" {
		t.Fatalf("denied by %q", got)
	}
	os.Remove(path)
	if got := deniedBy(rulesFor(root), "frobnicate x", denyContext{cwd: root}); got != "kb-12" {
		t.Error("the cache file was read again in the same process")
	}
}

func TestFetchWritesTheCacheFromTheStore(t *testing.T) {
	root := kbHook(t)
	kb := triggerKB(t, func() (string, bool) {
		return `{"version": 1, "rows": [` + frobRow + `, 5, {"id": "git-add-all", "off": true}], "programs": {"frobnicate": {}}, "define": {"d": {"program": ["x"]}}}`, false
	})
	fetchOnce(root)
	if kb.asked("list_triggers") != 1 {
		t.Fatalf("%d list_triggers calls", kb.asked("list_triggers"))
	}
	var doc struct {
		Version  int
		At       float64
		Rules    []json.RawMessage
		Programs map[string]any
		Define   map[string]any
	}
	raw, err := os.ReadFile(triggerCachePath(root))
	if err != nil || json.Unmarshal(raw, &doc) != nil {
		t.Fatalf("cache %q: %v", raw, err)
	}
	if doc.Version != 1 || doc.At == 0 || len(doc.Rules) != 3 || doc.Programs["frobnicate"] == nil || doc.Define["d"] == nil {
		t.Errorf("cache %s", raw)
	}
	left, _ := filepath.Glob(filepath.Join(root, ".claude", "*.tmp"))
	if len(left) != 0 {
		t.Errorf("temp files left: %v", left)
	}
	got := hookSays(t, root, "Bash", bashIn("frobnicate x"))
	if reason, _ := got["permissionDecisionReason"].(string); got["permissionDecision"] != "deny" || !strings.Contains(reason, "RULE #12") {
		t.Errorf("the fetched row does not deny: %v", got)
	}
	if got := hookSays(t, root, "Bash", bashIn("git add -A")); got["permissionDecision"] != "deny" {
		t.Errorf("a fetched row turned a built-in row off: %v", got)
	}
	events := triggerEvents(t, root)
	if len(events) != 1 || events[0]["status"] != "ok" || events[0]["count"] != float64(3) || events[0]["session_id"] != "s1" {
		t.Errorf("events %v", events)
	}
	if _, has := events[0]["ms"]; !has {
		t.Errorf("no ms in %v", events[0])
	}
}

func TestAnAnswerWrappedAsAResultIsReadToo(t *testing.T) {
	root := kbHook(t)
	wrapped, _ := json.Marshal(map[string]any{"result": frobDoc})
	triggerKB(t, func() (string, bool) { return string(wrapped), false })
	fetchOnce(root)
	if got := deniedBy(rulesFor(root), "frobnicate x", denyContext{cwd: root}); got != "kb-12" {
		t.Errorf("denied by %q", got)
	}
}

func TestAFetchThatFailsLeavesTheCacheAlone(t *testing.T) {
	answers := map[string]func() (string, bool){
		"no such tool":    func() (string, bool) { return "Unknown tool: list_triggers", true },
		"not json":        func() (string, bool) { return "{nope", false },
		"a list":          func() (string, bool) { return "[]", false },
		"another version": func() (string, bool) { return `{"version": 2, "rows": []}`, false },
		"no rows":         func() (string, bool) { return `{"version": 1}`, false },
		"too big": func() (string, bool) {
			return `{"version": 1, "rows": ["` + strings.Repeat("x", rulesFileCap) + `"]}`, false
		},
	}
	for name, answer := range answers {
		root := kbHook(t)
		kb := triggerKB(t, answer)
		out := captured(t, func() { fetchOnce(root) })
		if _, err := os.Stat(triggerCachePath(root)); err == nil || out != "" {
			t.Errorf("%s: a cache was written with nothing to keep, output %q", name, out)
		}
		old := cacheOf(frobRow)
		writeCache(t, root, old)
		age(t, root, time.Hour)
		out = captured(t, func() { fetchOnce(root) })
		if raw, _ := os.ReadFile(triggerCachePath(root)); string(raw) != old || out != "" {
			t.Errorf("%s: the old cache was changed, output %q", name, out)
		}
		if kb.asked("list_triggers") != 2 {
			t.Errorf("%s: %d calls", name, kb.asked("list_triggers"))
		}
		events := triggerEvents(t, root)
		if len(events) != 2 || events[1]["status"] == "ok" || events[1]["status"] == "" {
			t.Errorf("%s: events %v", name, events)
		}
	}
	root := kbHook(t)
	old := cacheOf(frobRow)
	writeCache(t, root, old)
	age(t, root, time.Hour)
	t.Setenv("MCM_MCP_URL", "http://127.0.0.1:1/mcp")
	fetchOnce(root)
	if raw, _ := os.ReadFile(triggerCachePath(root)); string(raw) != old {
		t.Error("server gone: the old cache was changed")
	}
	if events := triggerEvents(t, root); len(events) != 1 || events[0]["status"] != "error" {
		t.Errorf("server gone: events %v", events)
	}
	t.Setenv("MCM_MCP_URL", "")
	age(t, root, time.Hour)
	fetchOnce(root)
	if events := triggerEvents(t, root); len(events) != 1 {
		t.Errorf("no server: events %v", events)
	}
}

func TestTheStoreIsAskedOnlyWhenTheCacheIsOld(t *testing.T) {
	root := kbHook(t)
	kb := triggerKB(t, func() (string, bool) { return frobDoc, false })
	fetchOnce(root)
	fetchOnce(root)
	if n := kb.asked("list_triggers"); n != 1 {
		t.Fatalf("a fresh cache was fetched again: %d calls", n)
	}
	age(t, root, triggerMaxAge-time.Minute)
	fetchOnce(root)
	if n := kb.asked("list_triggers"); n != 1 {
		t.Errorf("a cache under the age was fetched again: %d calls", n)
	}
	age(t, root, triggerMaxAge+time.Minute)
	fetchOnce(root)
	if n := kb.asked("list_triggers"); n != 2 {
		t.Errorf("an old cache was not fetched: %d calls", n)
	}
	os.Remove(triggerCachePath(root))
	age(t, root, triggerMaxAge+time.Minute)
	fetchOnce(root)
	if n := kb.asked("list_triggers"); n != 3 {
		t.Errorf("a missing cache was not fetched: %d calls", n)
	}
}

func TestAFailedFetchIsNotTriedAgainAtOnce(t *testing.T) {
	root := kbHook(t)
	kb := triggerKB(t, func() (string, bool) { return "Unknown tool: list_triggers", true })
	fetchOnce(root)
	fetchOnce(root)
	if n := kb.asked("list_triggers"); n != 1 {
		t.Errorf("%d calls to a store without the tool", n)
	}
	age(t, root, triggerMaxAge+time.Minute)
	fetchOnce(root)
	if n := kb.asked("list_triggers"); n != 2 {
		t.Errorf("%d calls after the wait", n)
	}
}

func TestOnlyTheBackgroundCommandsFetch(t *testing.T) {
	root := kbHook(t)
	kb := triggerKB(t, func() (string, bool) { return frobDoc, false })
	bash := preTool(root, "Bash", bashIn("ls"))
	captured(t, func() {
		runPreToolUse(bash)
		runPreToolUse(preTool(root, "Write", fileIn(filepath.Join(root, "a.py"))))
		runUserPromptSubmit(event(map[string]any{"session_id": "s1", "cwd": root, "prompt": "do the same as last time with the uploader"}))
		runPostToolUseFailure(event(map[string]any{"session_id": "s1", "cwd": root, "tool_name": "Bash", "error": "frobnicate_widget: command not found"}))
	})
	if n := kb.asked("list_triggers"); n != 0 {
		t.Fatalf("a blocking command fetched the rows: %d calls", n)
	}

	t.Setenv("MCM_PREPARED", "1")
	before := kb.total()
	out := captured(t, func() {
		runSessionStart(event(map[string]any{"session_id": "s1", "cwd": root, "source": "startup"}))
		runPreToolUse(bash)
	})
	if n := kb.total() - before; n != 0 || !strings.Contains(out, "SessionStart") {
		t.Fatalf("prepared mode: %d requests from blocking commands, output %q", n, out)
	}
	runPrepare(event(map[string]any{"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": root, "prompt": "ok"}))
	if n := kb.asked("list_triggers"); n != 1 {
		t.Fatalf("prepare made %d list_triggers calls", n)
	}
	forgetRuleCache()
	if got := hookSays(t, root, "Bash", bashIn("frobnicate x")); got["permissionDecision"] != "deny" {
		t.Errorf("the row prepare fetched does not deny: %v", got)
	}
	if n := kb.total() - before; n != 1 {
		t.Errorf("the prepared hook made a request: %d in all", n)
	}
}

func TestInPlainModeSessionStartFetches(t *testing.T) {
	root := kbHook(t)
	want := captured(t, func() {
		runSessionStart(event(map[string]any{"session_id": "s1", "cwd": project(t), "source": "startup"}))
	})
	kb := triggerKB(t, func() (string, bool) { return frobDoc, false })
	out := captured(t, func() {
		runSessionStart(event(map[string]any{"session_id": "s1", "cwd": root, "source": "startup"}))
	})
	if out != want {
		t.Errorf("session-start says something else when it fetches: %q", out)
	}
	if n := kb.asked("list_triggers"); n != 1 {
		t.Fatalf("%d list_triggers calls", n)
	}
	forgetRuleCache()
	if got := deniedBy(rulesFor(root), "frobnicate x", denyContext{cwd: root}); got != "kb-12" {
		t.Errorf("denied by %q", got)
	}
	captured(t, func() {
		if runSessionStart([]byte("not json")) != 0 || runSessionStart(event(map[string]any{"cwd": 5})) != 0 ||
			runSessionStart(event(map[string]any{"session_id": "s1"})) != 0 {
			t.Error("a bad event did not exit 0")
		}
	})
	if n := kb.asked("list_triggers"); n != 1 {
		t.Errorf("an event that names no directory fetched: %d calls", n)
	}
}

func TestACacheNotRenewedForAWeekIsIgnored(t *testing.T) {
	root := kbHook(t)
	now := float64(nowEpoch())
	day := 86400.0
	writeCache(t, root, cacheAt(now-6*day, frobRow))
	if got := hookSays(t, root, "Bash", bashIn("frobnicate x")); got["permissionDecision"] != "deny" {
		t.Fatalf("a cache six days old does not deny: %v", got)
	}
	for name, doc := range map[string]string{
		"eight days old": cacheAt(now-8*day, frobRow),
		"no at":          `{"version": 1, "rules": [` + frobRow + `]}`,
		"at is text":     `{"version": 1, "at": "yesterday", "rules": [` + frobRow + `]}`,
		"at is null":     `{"version": 1, "at": null, "rules": [` + frobRow + `]}`,
		"at is a list":   `{"version": 1, "at": [], "rules": [` + frobRow + `]}`,
		"at is zero":     `{"version": 1, "at": 0, "rules": [` + frobRow + `]}`,
	} {
		writeCache(t, root, doc)
		table := rulesFor(root)
		if len(table.rules) != len(rowCommands) || deniedBy(table, "frobnicate x", denyContext{cwd: root}) != "" {
			t.Errorf("%s: the cache was used", name)
		}
		if got := hookSays(t, root, "Bash", bashIn("frobnicate x")); len(got) != 0 {
			t.Errorf("%s: the hook said %v", name, got)
		}
		if got := hookSays(t, root, "Bash", bashIn("git add -A")); got["permissionDecision"] != "deny" {
			t.Errorf("%s: the built-in rows are gone: %v", name, got)
		}
	}
}

func TestSessionStartDoesNotWaitLongForAStoreThatNeverAnswers(t *testing.T) {
	root := kbHook(t)
	old := cacheOf(frobRow)
	writeCache(t, root, old)
	age(t, root, time.Hour)
	release := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-release:
		case <-r.Context().Done():
		}
	}))
	t.Cleanup(srv.Close)
	t.Cleanup(func() { close(release) })
	t.Setenv("MCM_MCP_URL", srv.URL)
	t0 := time.Now()
	out := captured(t, func() {
		runSessionStart(event(map[string]any{"session_id": "s1", "cwd": root, "source": "startup"}))
	})
	took := time.Since(t0)
	// It came back while the store was still silent, so it gave up by itself, after triggerStart.
	if took > hung || took < 500*time.Millisecond || triggerStart > time.Second {
		t.Errorf("session-start took %v with a silent store and a budget of %v", took, triggerStart)
	}
	if !strings.Contains(out, "SessionStart") {
		t.Errorf("output %q", out)
	}
	if raw, _ := os.ReadFile(triggerCachePath(root)); string(raw) != old {
		t.Error("the old cache was changed")
	}
	if events := triggerEvents(t, root); len(events) != 1 || events[0]["status"] != "timeout" {
		t.Errorf("events %v", events)
	}
}

func TestAnErrorResultIsAFailedFetchWhateverItsText(t *testing.T) {
	root := kbHook(t)
	triggerKB(t, func() (string, bool) { return frobDoc, true })
	fetchOnce(root)
	if _, err := os.Stat(triggerCachePath(root)); err == nil {
		t.Error("an error result was written as a cache")
	}
	old := cacheOf(`{"id": "kb-1", "tool": "Bash", "action": "deny", "reason": "r", "when": {"program": ["widget"]}}`)
	writeCache(t, root, old)
	age(t, root, time.Hour)
	fetchOnce(root)
	if raw, _ := os.ReadFile(triggerCachePath(root)); string(raw) != old {
		t.Error("an error result replaced the old cache")
	}
	events := triggerEvents(t, root)
	if len(events) != 2 || events[0]["status"] != "error" || events[1]["status"] != "error" || events[1]["count"] != float64(0) {
		t.Errorf("events %v", events)
	}
}
