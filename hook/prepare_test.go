package main

import (
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type fakeStore struct {
	url     string
	posts   int32
	mu      sync.Mutex
	queries []string
}

func (f *fakeStore) asked() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string{}, f.queries...)
}

func fakeKB(t *testing.T, answer func(query string) string) *fakeStore {
	t.Helper()
	f := &fakeStore{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt32(&f.posts, 1)
		var msg map[string]any
		json.NewDecoder(r.Body).Decode(&msg)
		w.Header().Set("Content-Type", "application/json")
		switch msg["method"] {
		case "initialize":
			json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": msg["id"],
				"result": map[string]any{"protocolVersion": "2025-03-26", "capabilities": map[string]any{}}})
		case "tools/call":
			params, _ := msg["params"].(map[string]any)
			args, _ := params["arguments"].(map[string]any)
			q, _ := args["query"].(string)
			f.mu.Lock()
			f.queries = append(f.queries, q)
			f.mu.Unlock()
			json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": msg["id"],
				"result": map[string]any{"content": []any{map[string]any{"type": "text", "text": answer(q)}}}})
		default:
			w.WriteHeader(http.StatusAccepted)
		}
	}))
	t.Cleanup(srv.Close)
	f.url = srv.URL
	t.Setenv("MCM_MCP_URL", srv.URL)
	t.Setenv("MCM_KB_RULES", "0")
	return f
}

const (
	dockerRule = "[RULE #7] Every Dockerfile sets USER 65532 before CMD (containers)\n" +
		"  A Dockerfile that ends as root fails the image scan. Fix: add USER 65532 before CMD.\n" +
		"  Match: Dockerfile docker image"
	jsonNote = "[KNOWLEDGE/FINDING #31] json-output-order: scripts write JSON with sort_keys\n  Tags: json"
	miss     = "No results for 'x'."
)

func project(t *testing.T) string {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	for _, d := range []string{".git", ".claude"} {
		if err := os.MkdirAll(filepath.Join(root, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	return root
}

func event(v map[string]any) []byte {
	raw, _ := json.Marshal(v)
	return raw
}

func captured(t *testing.T, fn func()) string {
	t.Helper()
	old := os.Stdout
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	os.Stdout = w
	done := make(chan string, 1)
	go func() {
		b, _ := io.ReadAll(r)
		done <- string(b)
	}()
	fn()
	w.Close()
	os.Stdout = old
	return <-done
}

func has(list []string, want string) bool {
	for _, s := range list {
		if s == want {
			return true
		}
	}
	return false
}

func TestTermsOfAnAskKeepNamesAndTheirParts(t *testing.T) {
	got := prepTerms("Write csv2json.py in this directory: it reads the CSV file and writes gen_consts output. "+
		"Fix the flaky retry in the uploader, see #212.", 12)
	for _, want := range []string{"csv2json", "csv", "json", "gen_consts", "consts", "uploader", "212"} {
		if !has(got, want) {
			t.Errorf("%q is missing from %v", want, got)
		}
	}
	for _, not := range []string{"this", "the", "and", "Write", "write", "directory"} {
		if has(got, not) {
			t.Errorf("%q should not be a term: %v", not, got)
		}
	}
	if len(prepTerms(strings.Repeat("alpha beta gamma delta epsilon zeta eta theta ", 9), 3)) != 3 {
		t.Error("the cap is not applied")
	}
	if n := len(prepTerms("<task-notification><task-id>b5</task-id></task-notification>", 5)); n != 0 {
		t.Errorf("a machine message gave %d terms", n)
	}
}

func TestQueriesComeFromTheAskTheFailureAndTheFilesInPlay(t *testing.T) {
	p := feed(
		tAsk("the invoice totals are wrong for refunds, please fix"),
		tUse("e1", "Edit", map[string]any{"file_path": "/repo/src/billing/ledger.py", "old_string": "a", "new_string": "b"}),
		tRes("e1", "ok", false),
		bash("b1", "uv run pytest tests/test_ledger.py"),
		tRes("b1", "E   ModuleNotFoundError: No module named 'pendulum'\n1 failed in 0.2s", true),
	)
	q := buildQueries(p, "", nil)
	for _, want := range []string{"pendulum", "ledger", "refunds"} {
		if !has(q, want) {
			t.Errorf("%q is missing from %v", want, q)
		}
	}
	if len(q) < 2 || len(q) > prepMaxQueries {
		t.Errorf("%d queries, want 2 to %d: %v", len(q), prepMaxQueries, q)
	}
	seen := map[string]bool{}
	for _, s := range q {
		if seen[strings.ToLower(s)] {
			t.Errorf("%q is repeated in %v", s, q)
		}
		seen[strings.ToLower(s)] = true
	}
	if q[0] != "pendulum" {
		t.Errorf("the open failure should lead: %v", q)
	}
}

func TestAPromptInTheEventIsTheAskAndTheCallInTheEventIsInPlay(t *testing.T) {
	q := buildQueries(nil, "Write a Dockerfile for the uploader", nil)
	if !has(q, "Dockerfile") || !has(q, "uploader") {
		t.Errorf("ask terms are missing: %v", q)
	}
	q = buildQueries(nil, "", map[string]any{"tool_name": "Write",
		"tool_input": map[string]any{"file_path": "/repo/deploy/compose.yaml", "content": "x"}})
	if !has(q, "compose") {
		t.Errorf("the file of the call is missing: %v", q)
	}
}

func prepareOnce(root, prompt string) {
	runPrepare(event(map[string]any{"hook_event_name": "UserPromptSubmit", "session_id": "s1",
		"cwd": root, "prompt": prompt}))
}

func TestPrepareWritesTheCandidatesItFound(t *testing.T) {
	root := project(t)
	kb := fakeKB(t, func(q string) string {
		switch strings.ToLower(q) {
		case "dockerfile":
			return dockerRule
		case "json":
			return jsonNote
		}
		return miss
	})
	prepareOnce(root, "Write a Dockerfile for the uploader that prints json")
	c := loadCandidates(candPath(root, "s1"))
	if c == nil {
		t.Fatal("no candidates file")
	}
	if !has(c.Queries, "Dockerfile") {
		t.Errorf("queries %v", c.Queries)
	}
	keys := map[string]string{}
	for _, e := range c.Entries {
		keys[e.Kind+":"+e.ID] = e.Title
	}
	if !strings.HasPrefix(keys["rule:7"], "Every Dockerfile") || keys["knowledge:31"] == "" {
		t.Errorf("entries %v", keys)
	}
	for _, text := range c.Texts {
		if strings.Contains(text, "No results") {
			t.Error("a miss was kept as a candidate text")
		}
	}
	if len(kb.asked()) != len(c.Queries) {
		t.Errorf("%d searches for %d queries", len(kb.asked()), len(c.Queries))
	}
}

func TestPrepareAsksAgainOnlyWhenTheQueriesChange(t *testing.T) {
	root := project(t)
	kb := fakeKB(t, func(string) string { return dockerRule })
	prepareOnce(root, "Write a Dockerfile for the uploader")
	first := atomic.LoadInt32(&kb.posts)
	prepareOnce(root, "Write a Dockerfile for the uploader")
	if got := atomic.LoadInt32(&kb.posts); got != first {
		t.Errorf("the same queries went to the server again: %d then %d requests", first, got)
	}
	prepareOnce(root, "Now add a healthcheck to the compose file")
	if got := atomic.LoadInt32(&kb.posts); got == first {
		t.Error("new queries did not go to the server")
	}
}

func TestPrepareKeepsTheOldCandidatesWhenTheServerIsGone(t *testing.T) {
	root := project(t)
	fakeKB(t, func(string) string { return dockerRule })
	prepareOnce(root, "Write a Dockerfile for the uploader")
	t.Setenv("MCM_MCP_URL", "http://127.0.0.1:1/mcp")
	prepareOnce(root, "Now add a healthcheck to the compose file")
	c := loadCandidates(candPath(root, "s1"))
	if c == nil || len(c.Entries) != 1 || c.Entries[0].ID != "7" {
		t.Errorf("candidates after a failed round: %+v", c)
	}
}

func TestPrepareWithNothingToAskOrNoServerDoesNothing(t *testing.T) {
	root := project(t)
	kb := fakeKB(t, func(string) string { return dockerRule })
	prepareOnce(root, "ok")
	if n := atomic.LoadInt32(&kb.posts); n != 0 {
		t.Errorf("%d requests for an ask with no terms", n)
	}
	t.Setenv("MCM_MCP_URL", "")
	prepareOnce(root, "Write a Dockerfile for the uploader")
	if loadCandidates(candPath(root, "s1")) != nil {
		t.Error("candidates were written with no server")
	}
	if runPrepare([]byte("not json")) != 0 || runPrepare(event(map[string]any{"cwd": 5})) != 0 {
		t.Error("a bad event did not exit 0")
	}
}

func writeCandidates(t *testing.T, root string, at float64, texts ...string) {
	t.Helper()
	c := &candFile{Version: candVersion, At: at, Texts: texts}
	for i := range texts {
		c.Queries = append(c.Queries, "q"+string(rune('a'+i)))
	}
	c.index()
	saveCandidates(candPath(root, "s1"), c)
}

func preTool(root, tool string, input map[string]any) []byte {
	return event(map[string]any{"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": root,
		"tool_name": tool, "tool_input": input})
}

func TestPreparedPreToolUseReadsTheFileAndNeverTheNetwork(t *testing.T) {
	root := project(t)
	kb := fakeKB(t, func(string) string { return dockerRule })
	t.Setenv("MCM_PREPARED", "1")
	writeCandidates(t, root, float64(nowEpoch()), dockerRule, jsonNote)
	out := captured(t, func() {
		runPreToolUse(preTool(root, "Write", map[string]any{
			"file_path": filepath.Join(root, "Dockerfile"), "content": "FROM python:3.12-slim\n"}))
	})
	if !strings.Contains(out, "RULE #7") || !strings.Contains(out, "USER 65532") {
		t.Errorf("the prepared rule was not shown: %q", out)
	}
	if strings.Contains(out, "#31") {
		t.Errorf("an entry that does not match the action was shown: %q", out)
	}
	if n := atomic.LoadInt32(&kb.posts); n != 0 {
		t.Errorf("PreToolUse made %d requests", n)
	}
}

func TestPreparedPreToolUseSaysNothingWithoutUsableCandidates(t *testing.T) {
	write := func(root string) string {
		return captured(t, func() {
			runPreToolUse(preTool(root, "Write", map[string]any{
				"file_path": filepath.Join(root, "Dockerfile"), "content": "FROM x\n"}))
		})
	}
	kb := fakeKB(t, func(string) string { return dockerRule })
	t.Setenv("MCM_PREPARED", "1")

	root := project(t)
	if out := write(root); out != "" {
		t.Errorf("no file: %q", out)
	}
	root = project(t)
	os.MkdirAll(filepath.Dir(candPath(root, "s1")), 0o755)
	writeFile(t, candPath(root, "s1"), "{not json")
	if out := write(root); out != "" {
		t.Errorf("broken file: %q", out)
	}
	root = project(t)
	writeCandidates(t, root, float64(nowEpoch())-candMaxAge-60, dockerRule)
	if out := write(root); out != "" {
		t.Errorf("stale file: %q", out)
	}
	if n := atomic.LoadInt32(&kb.posts); n != 0 {
		t.Errorf("PreToolUse made %d requests", n)
	}
}

func TestPreparedPromptHookMakesNoRequest(t *testing.T) {
	root := project(t)
	kb := fakeKB(t, func(string) string { return dockerRule })
	t.Setenv("MCM_PREPARED", "1")
	out := captured(t, func() {
		runUserPromptSubmit(event(map[string]any{"hook_event_name": "UserPromptSubmit", "session_id": "s1",
			"cwd": root, "prompt": "Write a Dockerfile for the uploader"}))
	})
	if n := atomic.LoadInt32(&kb.posts); n != 0 || out != "" {
		t.Errorf("%d requests, output %q", n, out)
	}
}

func TestWithoutTheSwitchPreToolUseStillAsksTheServer(t *testing.T) {
	root := project(t)
	kb := fakeKB(t, func(string) string { return dockerRule })
	captured(t, func() {
		runPreToolUse(preTool(root, "Write", map[string]any{
			"file_path": filepath.Join(root, "Dockerfile"), "content": "FROM x\n"}))
	})
	if atomic.LoadInt32(&kb.posts) == 0 {
		t.Error("the inline lookups are gone without MCM_PREPARED")
	}
}

// listening counts the connections made to an address the hook is told is its server.
func listening(t *testing.T) (string, *int32) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	var conns int32
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			atomic.AddInt32(&conns, 1)
			c.Close()
		}
	}()
	return "http://" + ln.Addr().String() + "/mcp", &conns
}

func TestAPreparedPreToolUseOpensNoConnectionAndReadsItsCandidatesOnce(t *testing.T) {
	url, conns := listening(t)
	t.Setenv("MCM_MCP_URL", url)
	var reads int32
	read := candRead
	candRead = func(path string) ([]byte, error) {
		atomic.AddInt32(&reads, 1)
		return read(path)
	}
	t.Cleanup(func() { candRead = read })
	call := func(root string, times int) string {
		var texts []string
		for i := 0; i < prepMaxQueries; i++ {
			texts = append(texts, strings.Repeat(dockerRule+"\n\n", prepLimit))
		}
		writeCandidates(t, root, float64(nowEpoch()), texts...)
		raw := preTool(root, "Write", map[string]any{"file_path": filepath.Join(root, "Dockerfile"), "content": "FROM x\n"})
		done := make(chan string, 1)
		go func() {
			done <- captured(t, func() {
				for i := 0; i < times; i++ {
					runPreToolUse(raw)
				}
			})
		}()
		select {
		case out := <-done:
			return out
		case <-time.After(hung):
			t.Fatalf("%d calls had not ended after %v", times, hung)
			return ""
		}
	}
	call(project(t), 1)
	if atomic.LoadInt32(conns) == 0 {
		t.Fatal("control: without the switch the call reaches for the server, and the listener did not see it")
	}
	t.Setenv("MCM_PREPARED", "1")
	atomic.StoreInt32(conns, 0)
	atomic.StoreInt32(&reads, 0)
	out := call(project(t), 20)
	if n := atomic.LoadInt32(conns); n != 0 {
		t.Errorf("%d connections opened by 20 prepared calls", n)
	}
	if n := atomic.LoadInt32(&reads); n != 20 {
		t.Errorf("the candidates file was read %d times by 20 calls", n)
	}
	if !strings.Contains(out, "RULE #7") {
		t.Errorf("the full candidates file was read and not used: %q", out)
	}
}

func TestWordsOfRecentCallsBecomeQueries(t *testing.T) {
	p := feed(
		tAsk("yes please"),
		tUse("g1", "Grep", map[string]any{"pattern": "follow_type", "path": "/repo/src"}),
		tRes("g1", "src/graph.py:12: follow_type = 1", false),
		tUse("e1", "Edit", map[string]any{"file_path": "/repo/src/graph.py",
			"old_string": "retry_backoff = 1", "new_string": "retry_backoff = minItems"}),
		tRes("e1", "ok", false),
		tUse("s1", "mcp__mcm-engine__search", map[string]any{"query": "session cookie"}),
		tRes("s1", "No results for 'session cookie'.", false),
	)
	q := buildQueries(p, "", nil)
	for _, want := range []string{"follow_type", "retry_backoff", "minItems", "session cookie", "graph"} {
		if !has(q, want) {
			t.Errorf("%q is missing from %v", want, q)
		}
	}
	if len(p.Words) > wordsMax {
		t.Errorf("%d words kept", len(p.Words))
	}
}

func TestNoiseIsNotAQuery(t *testing.T) {
	got := prepTerms("Checking b2vl201dv and patch59 now. Starting the run, proceed through table1440 actually. "+
		"See tool-results/b9gf1hxl4.txt and iE.", 12)
	if !has(prepTerms("see csv2json.py", 5), "csv2json") {
		t.Error("a file stem with one digit was dropped")
	}
	if w := callWords("Bash", "Bash", map[string]any{"command": "GIT_AUTHOR_NAME=x uv run pytest -k follow_type"}); len(w) != 1 || w[0] != "follow_type" {
		t.Errorf("words of a command: %v", w)
	}
	for _, not := range []string{"Checking", "b2vl201dv", "patch59", "Starting", "proceed", "through", "table1440", "actually", "b9gf1hxl4", "iE"} {
		if has(got, not) {
			t.Errorf("%q should not be a term: %v", not, got)
		}
	}
}

func TestOnePassGivesTheQueriesAtEachCut(t *testing.T) {
	lines := []string{tAsk("fix the uploader retries"),
		tUse("e1", "Edit", map[string]any{"file_path": "/repo/src/ledger.py", "old_string": "a", "new_string": "b"}),
		tRes("e1", "ok", false)}
	path := filepath.Join(t.TempDir(), "s.jsonl")
	writeFile(t, path, strings.Join(lines, "\n")+"\n")
	first := len(lines[0]) + 1
	out := captured(t, func() {
		debugPrepare(event(map[string]any{"transcript_path": path, "uptos": []any{first, first + len(lines[1]) + len(lines[2]) + 2}}))
	})
	var got struct {
		Results []struct{ Queries []string } `json:"results"`
	}
	if json.Unmarshal([]byte(out), &got) != nil || len(got.Results) != 2 {
		t.Fatalf("output %q", out)
	}
	if has(got.Results[0].Queries, "ledger") || !has(got.Results[1].Queries, "ledger") || !has(got.Results[0].Queries, "uploader") {
		t.Errorf("queries per cut: %+v", got.Results)
	}
}

func TestManyWordsAlsoGoAsOneLooseQueryToTheLessonScopes(t *testing.T) {
	q := buildQueries(nil, "Write csv2json.py: it reads the uploader ledger and prints refunds as json", nil)
	var loose string
	for _, s := range q {
		if len(strings.Fields(s)) >= looseMinWords {
			loose = s
		}
	}
	if loose == "" || !strings.Contains(loose, "uploader") || !strings.Contains(loose, "refunds") {
		t.Fatalf("no loose query in %v", q)
	}
	root := project(t)
	var mu sync.Mutex
	scopes := map[string][]string{}
	f := &fakeStore{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var msg map[string]any
		json.NewDecoder(r.Body).Decode(&msg)
		w.Header().Set("Content-Type", "application/json")
		switch msg["method"] {
		case "initialize":
			json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": msg["id"], "result": map[string]any{}})
		case "tools/call":
			params, _ := msg["params"].(map[string]any)
			args, _ := params["arguments"].(map[string]any)
			query, hasQuery := args["query"].(string)
			scope, hasScope := args["scope"].(string)
			if params["name"] != "search" || !hasQuery || !hasScope {
				seen, _ := json.Marshal(msg["params"])
				t.Errorf("a call this test did not expect: %s", seen)
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			mu.Lock()
			scopes[query] = append(scopes[query], scope)
			mu.Unlock()
			text := miss
			if scope == "rules" {
				text = dockerRule
			}
			json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": msg["id"],
				"result": map[string]any{"content": []any{map[string]any{"type": "text", "text": text}}}})
		default:
			w.WriteHeader(http.StatusAccepted)
		}
	}))
	defer srv.Close()
	f.url = srv.URL
	t.Setenv("MCM_MCP_URL", srv.URL)
	// prepare also refreshes the KB rules with list_triggers; that call is triggers_test's subject.
	t.Setenv("MCM_KB_RULES", "0")
	prepareOnce(root, "Write csv2json.py: it reads the uploader ledger and prints refunds as json")
	got := scopes[loose]
	sort.Strings(got)
	if strings.Join(got, ",") != "negative,rules" {
		t.Errorf("the loose query went to %v", got)
	}
	if s := scopes["uploader"]; len(s) != 1 || s[0] != "all" {
		t.Errorf("a one-word query went to %v", s)
	}
	c := loadCandidates(candPath(root, "s1"))
	if c == nil || len(c.Entries) != 1 || len(c.Texts) != len(c.Queries) {
		t.Errorf("candidates %+v", c)
	}
}

func TestABackslashPathIsSplitWhereBackslashIsTheSeparator(t *testing.T) {
	old := pathSep
	pathSep = '\\'
	defer func() { pathSep = old }()
	if got := fileTopic(`C:\repo\deploy\Dockerfile`); got != "dockerfile" {
		t.Errorf("topic %q", got)
	}
	at := actionTermsFor("Write", map[string]any{"file_path": `C:\repo\src\billing\ledger_sync.py`})
	if !contains(at.terms, "ledger_sync") || !contains(at.terms, "billing") || !at.strong["ledger_sync"] {
		t.Errorf("terms %v strong %v", at.terms, at.strong)
	}
	pathSep = '/'
	if got := fileTopic(`odd\name.txt`); got != `odd\name` {
		t.Errorf("a backslash in a POSIX name was split: %q", got)
	}
}
