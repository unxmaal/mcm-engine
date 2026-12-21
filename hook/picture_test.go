package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func jl(v any) string {
	b, _ := json.Marshal(v)
	return string(b) + "\n"
}

func tUse(id, name string, input map[string]any) string {
	return jl(map[string]any{"type": "assistant", "message": map[string]any{"content": []any{
		map[string]any{"type": "tool_use", "id": id, "name": name, "input": input}}}})
}

func tRes(id, text string, isErr bool) string {
	return jl(map[string]any{"type": "user", "toolUseResult": "x", "message": map[string]any{"content": []any{
		map[string]any{"type": "tool_result", "tool_use_id": id, "content": text, "is_error": isErr}}}})
}

func tAsk(text string) string {
	return jl(map[string]any{"type": "user", "message": map[string]any{"content": text}})
}

func bash(id, cmd string) string { return tUse(id, "Bash", map[string]any{"command": cmd}) }

func feed(parts ...string) *picture {
	p := newPicture()
	p.feed([]byte(strings.Join(parts, "")))
	return p
}

func TestAskIsTheLastRealUserText(t *testing.T) {
	p := feed(tAsk("fix the login bug"),
		jl(map[string]any{"type": "user", "isMeta": true, "message": map[string]any{"content": "Stop hook feedback: x"}}),
		jl(map[string]any{"type": "user", "isCompactSummary": true, "message": map[string]any{"content": "This session is being continued"}}),
		tAsk("<task-notification> <task-id>b1</task-id>"),
		tAsk("<bash-input>ls</bash-input>"),
		jl(map[string]any{"type": "user", "message": map[string]any{"content": []any{map[string]any{"type": "text", "text": "[Request interrupted by user]"}}}}),
		tRes("t0", "ok", false))
	if p.Ask != "fix the login bug" {
		t.Fatalf("ask = %q", p.Ask)
	}
	p.feed([]byte(jl(map[string]any{"type": "user", "message": map[string]any{"content": []any{
		map[string]any{"type": "text", "text": "now add a test"}}}})))
	if p.Ask != "now add a test" {
		t.Fatalf("ask = %q", p.Ask)
	}
	long := feed(tAsk(strings.Repeat("é", 500)))
	if len(long.Ask) > askMaxBytes || !strings.HasPrefix(long.Ask, "é") || strings.ContainsRune(long.Ask, '\uFFFD') {
		t.Fatalf("ask is %d bytes: %q", len(long.Ask), long.Ask[len(long.Ask)-4:])
	}
}

func TestBashCommandsAreSortedIntoKinds(t *testing.T) {
	want := map[string]string{
		"ls -la src":                                   "read",
		"cd /x/y && git status --short":                "read",
		"SOH_RAW=1 grep -n foo a.py | head -3":         "read",
		"git log --oneline -3":                         "read",
		"uv run pytest tests/test_a.py -q":             "test",
		"cd /x && .venv/bin/python -m pytest -q":       "test",
		"go test ./... 2>&1 | tail -3":                 "test",
		"make check":                                   "test",
		"npm test":                                     "test",
		"cargo test --all":                             "test",
		"go vet ./... && gofmt -l .":                   "test",
		"uv run mcm-engine hook-contract --json":       "test",
		"cat > a.py <<'EOF'\nprint(1)\nEOF":            "edit",
		"python3 - <<'EOF'\nopen(p,'w').write(s)\nEOF": "edit",
		"sed -i '' s/a/b/ f.txt":                       "edit",
		"mkdir -p tmp/x && cp a b":                     "edit",
		"git add a.py && git commit -q -m 'x'":         "wrap",
		"git push -q -u origin b":                      "wrap",
		"gh pr create --title x --body-file f":         "wrap",
		"gh pr merge 3 --auto --squash":                "wrap",
		"gh pr checks 3":                               "read",
		"uv run pytest -q && git commit -m x":          "wrap",
	}
	for cmd, kind := range want {
		if got := bashKind(cmd); got != kind {
			t.Errorf("bashKind(%q) = %q, want %q", cmd, got, kind)
		}
	}
}

func phaseOf(parts ...string) string { return feed(parts...).Phase }

func TestPhaseFollowsTheRecentActions(t *testing.T) {
	ask := tAsk("do it")
	if got := phaseOf(ask); got != "explore" {
		t.Errorf("no calls: %q", got)
	}
	if got := phaseOf(ask, tUse("a", "Read", map[string]any{"file_path": "/p/a.py"}), tRes("a", "x", false),
		bash("b", "grep -rn foo src"), tRes("b", "x", false)); got != "explore" {
		t.Errorf("reads: %q", got)
	}
	edit := tUse("c", "Edit", map[string]any{"file_path": "/p/a.py"}) + tRes("c", "ok", false)
	if got := phaseOf(ask, edit); got != "edit" {
		t.Errorf("edit: %q", got)
	}
	if got := phaseOf(ask, edit, bash("d", "git diff --stat"), tRes("d", "x", false)); got != "explore" {
		t.Errorf("edit then a look: %q", got)
	}
	if got := phaseOf(ask, edit, tUse("s", "mcp__mcm-engine__search", map[string]any{}), tRes("s", "x", false),
		tUse("ts", "ToolSearch", map[string]any{}), tRes("ts", "x", false)); got != "edit" {
		t.Errorf("a KB search or a tool lookup does not end the edit: %q", got)
	}
	if got := phaseOf(ask, edit, bash("d", "uv run pytest -q"), tRes("d", "3 passed", false)); got != "verify" {
		t.Errorf("edit then tests: %q", got)
	}
	if got := phaseOf(ask, edit, bash("d", "uv run pytest -q"), tRes("d", "Exit code 1\n1 failed, 2 passed", true)); got != "debug" {
		t.Errorf("failing tests: %q", got)
	}
	if got := phaseOf(ask, edit, bash("d", "uv run pytest -q"), tRes("d", "3 passed", false),
		bash("e", "git add a.py && git commit -m x"), tRes("e", "ok", false)); got != "wrap-up" {
		t.Errorf("commit: %q", got)
	}
	if got := phaseOf(ask, edit, bash("e", "git commit -m x"), tRes("e", "ok", false), tAsk("next thing")); got != "explore" {
		t.Errorf("a new ask starts over: %q", got)
	}
	many := []string{ask, edit}
	for i := 0; i < 5; i++ {
		id := "r" + string(rune('0'+i))
		many = append(many, tUse(id, "Read", map[string]any{"file_path": "/p/b.py"}), tRes(id, "x", false))
	}
	if got := phaseOf(many...); got != "explore" {
		t.Errorf("an edit five reads ago: %q", got)
	}
}

func TestAFailureStaysOpenUntilTheSameThingSucceeds(t *testing.T) {
	fail := bash("a", "uv run pytest tests/test_a.py -q") + tRes("a", "Exit code 1\nFAILED tests/test_a.py::test_x", true)
	p := feed(tAsk("x"), fail)
	if len(p.Open) != 1 || p.Open[0].Sig != "test:pytest tests/test_a.py" || !strings.Contains(p.Open[0].Text, "FAILED") {
		t.Fatalf("open = %+v", p.Open)
	}
	p.feed([]byte(tUse("b", "Edit", map[string]any{"file_path": "/p/a.py"}) + tRes("b", "ok", false) +
		bash("c", "uv run pytest tests/test_b.py -q") + tRes("c", "2 passed", false)))
	if len(p.Open) != 1 || p.Phase != "debug" {
		t.Fatalf("another file passing closed it: %+v %s", p.Open, p.Phase)
	}
	p.feed([]byte(tUse("b2", "Read", map[string]any{"file_path": "/p/a.py"}) + tRes("b2", "x", false)))
	if p.Phase != "debug" {
		t.Fatalf("reading while a test is failing is debugging: %s", p.Phase)
	}
	p.feed([]byte(bash("d", "cd /p && uv run pytest tests/test_a.py -q -x") + tRes("d", "1 passed", false)))
	if len(p.Open) != 0 || p.Phase != "verify" {
		t.Fatalf("same target passing: %+v %s", p.Open, p.Phase)
	}
	q := feed(tAsk("x"), fail, bash("e", "uv run pytest -q"), tRes("e", "90 passed", false))
	if len(q.Open) != 0 {
		t.Fatalf("the whole suite passing closes a one-file failure: %+v", q.Open)
	}
}

func TestWhatCountsAsAFailure(t *testing.T) {
	open := func(parts ...string) int { return len(feed(append([]string{tAsk("x")}, parts...)...).Open) }
	if n := open(bash("a", "grep -n foo a.py"), tRes("a", "Exit code 1", true)); n != 0 {
		t.Errorf("a grep with no match: %d", n)
	}
	for _, text := range []string{"Permission for this action has been denied", "PreToolUse:Bash hook error: [mcm-engine] DENIED (x)",
		"The user doesn't want to proceed with this tool use", "The server-side auto mode classifier gave no verdict",
		"<tool_use_error>Blocked: sleep</tool_use_error>"} {
		if n := open(bash("a", "git push"), tRes("a", text, true)); n != 0 {
			t.Errorf("a refusal is not a failure: %q", text)
		}
	}
	if n := open(bash("a", "uv run pytest -q 2>&1 | tail -3"), tRes("a", "2 failed, 40 passed in 3.1s", false)); n != 1 {
		t.Errorf("tests failing behind a pipe: %d", n)
	}
	if n := open(bash("a", "go test ./..."), tRes("a", "--- FAIL: TestX (0.00s)\nFAIL", false)); n != 1 {
		t.Errorf("go test FAIL text: %d", n)
	}
	if n := open(bash("a", "uv run pytest -q"), tRes("a", "40 passed, 0 failed", false)); n != 0 {
		t.Errorf("0 failed is a pass: %d", n)
	}
	p := feed(tAsk("x"), tUse("a", "Edit", map[string]any{"file_path": "/p/a.py"}), tRes("a", "String to replace not found", true))
	if len(p.Open) != 1 || p.Open[0].Sig != "edit:/p/a.py" {
		t.Fatalf("edit failure: %+v", p.Open)
	}
	p.feed([]byte(tUse("b", "Write", map[string]any{"file_path": "/p/a.py"}) + tRes("b", "ok", false)))
	if len(p.Open) != 0 {
		t.Fatalf("a later write to the file closes it: %+v", p.Open)
	}
	if n := open(bash("a", "git push origin b"), tRes("a", "Exit code 1\nrejected", true), bash("b", "git push --force-with-lease origin b"), tRes("b", "ok", false)); n != 0 {
		t.Errorf("git push retried and passing: %d", n)
	}
}

func TestAnOldFailureIsDropped(t *testing.T) {
	parts := []string{tAsk("x"), bash("a", "make check"), tRes("a", "Exit code 2", true)}
	for i := 0; i < failureMaxAge; i++ {
		id := "r" + strings.Repeat("i", i+1)
		parts = append(parts, tUse(id, "Read", map[string]any{"file_path": "/p/b.py"}), tRes(id, "x", false))
	}
	if p := feed(parts[:len(parts)-2]...); len(p.Open) != 1 {
		t.Fatalf("one call early: %+v", p.Open)
	}
	if p := feed(parts...); len(p.Open) != 0 || p.Phase == "debug" {
		t.Fatalf("after %d calls: %+v", failureMaxAge, p.Open)
	}
}

func TestFilesCommandsAndSeenEntries(t *testing.T) {
	p := feed(tAsk("x"),
		tUse("a", "Read", map[string]any{"file_path": "/p/a.py"}), tRes("a", "x", false),
		tUse("b", "Edit", map[string]any{"file_path": "/p/a.py"}), tRes("b", "ok", false),
		tUse("c", "Edit", map[string]any{"file_path": "/p/a.py"}), tRes("c", "ok", false),
		tUse("d", "Write", map[string]any{"file_path": "/p/b.py"}), tRes("d", "ok", false),
		bash("e", "cd /p && uv run pytest -q"), tRes("e", "ok", false),
		tUse("f", "mcp__mcm-engine__search", map[string]any{"query": "pytest"}),
		tRes("f", "[RULE #12] x\n[NEGATIVE #3] y\n[KNOWLEDGE/FINDING #44] z\n[ERROR #9] e\n[RULE #12] again", false),
		jl(map[string]any{"type": "attachment", "attachment": map[string]any{"type": "hook_additional_context",
			"content": []any{"[mcm-engine] Lessons matching this action (verify relevance):\n- RULE #70: q"}}}),
		tUse("g", "Read", map[string]any{"file_path": "/p/c.py"}), tRes("g", "see RULE #99 in a file", false))
	if len(p.Files) != 3 || p.Files[0].Path != "/p/c.py" || p.Files[2].Path != "/p/a.py" || p.Files[2].Edits != 2 || p.Files[1].Edits != 1 {
		t.Fatalf("files = %+v", p.Files)
	}
	if len(p.Commands) != 1 || p.Commands[0] != "uv run pytest -q" {
		t.Fatalf("commands = %q", p.Commands)
	}
	if got := strings.Join(p.Seen, " "); got != "rule:12 negative:3 knowledge:44 error:9 rule:70" {
		t.Fatalf("seen = %q", got)
	}
	big := newPicture()
	for i := 0; i < 400; i++ {
		id := "t" + strings.Repeat("x", i%7) + string(rune('a'+i%26)) + string(rune('a'+(i/26)%26))
		big.feed([]byte(tUse(id, "Edit", map[string]any{"file_path": "/p/" + id}) + tRes(id, "ok", false) +
			bash(id+"b", "echo "+id) + tRes(id+"b", "RULE #"+strings.Repeat("1", i%9+1)+string(rune('0'+i%10)), false)))
	}
	raw, _ := json.Marshal(big)
	if len(big.Files) > filesMax || len(big.Commands) > commandsMax || len(big.Pending) != 0 || len(raw) > 64*1024 {
		t.Fatalf("unbounded: %d files %d commands %d pending %d bytes", len(big.Files), len(big.Commands), len(big.Pending), len(raw))
	}
}

func TestARepeatedToolUseRecordIsOneCall(t *testing.T) {
	p := feed(tAsk("x"), bash("a", "uv run pytest -q"), tRes("a", "Exit code 1\n1 failed", true), bash("a", "uv run pytest -q"))
	if p.Calls != 1 || len(p.Pending) != 0 || len(p.Open) != 1 {
		t.Fatalf("calls %d pending %d open %d", p.Calls, len(p.Pending), len(p.Open))
	}
}

func TestFeedingInPiecesGivesTheSamePicture(t *testing.T) {
	text := tAsk("x") + bash("a", "uv run pytest tests/test_a.py") + tRes("a", "Exit code 1\n1 failed", true) +
		tUse("b", "Edit", map[string]any{"file_path": "/p/a.py"}) + tRes("b", "ok", false) + "not json\n" + "\n" +
		bash("c", "uv run pytest tests/test_a.py") + tRes("c", "1 passed", false) + bash("d", "git commit -m x") + tRes("d", "ok", false)
	whole, _ := json.Marshal(feed(text))
	for _, step := range []int{1, 7, 64, 333} {
		p := newPicture()
		buf := []byte(text)
		for len(buf) > 0 {
			n := step
			if n > len(buf) {
				n = len(buf)
			}
			p.feed(buf[:n])
			buf = buf[n:]
		}
		got, _ := json.Marshal(p)
		if string(got) != string(whole) {
			t.Fatalf("step %d:\n%s\n%s", step, got, whole)
		}
	}
	if !strings.Contains(string(whole), `"phase":"wrap-up"`) {
		t.Fatalf("%s", whole)
	}
}

func writeFile(t *testing.T, path, text string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(text), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestTheCacheIsReadFromWhereItStopped(t *testing.T) {
	dir := t.TempDir()
	tr := filepath.Join(dir, "s.jsonl")
	cache := filepath.Join(dir, ".claude", "mcm-picture", "s.json")
	first := tAsk("x") + bash("a", "uv run pytest -q") + tRes("a", "Exit code 1\n1 failed", true)
	half := bash("b", "uv run pytest -q")
	writeFile(t, tr, first+half[:20])
	p := updatePicture(tr, cache)
	if p == nil || p.Offset != int64(len(first)) || p.Phase != "debug" {
		t.Fatalf("first: %+v", p)
	}
	writeFile(t, tr, first+half+tRes("b", "3 passed", false))
	writeFile(t, filepath.Join(dir, "decoy.jsonl"), "")
	os.Truncate(tr, int64(len(first+half+tRes("b", "3 passed", false))))
	q := updatePicture(tr, cache)
	if q.Phase != "verify" || len(q.Open) != 0 || q.Calls != 2 {
		t.Fatalf("second: %+v", q)
	}
	stored, err := os.ReadFile(cache)
	if err != nil || !strings.Contains(string(stored), `"phase":"verify"`) {
		t.Fatalf("cache: %v %s", err, stored)
	}
	writeFile(t, tr, tAsk("a new file under the old name"))
	r := updatePicture(tr, cache)
	if r.Ask != "a new file under the old name" || r.Calls != 0 {
		t.Fatalf("a shorter transcript starts over: %+v", r)
	}
	writeFile(t, cache, "{not json")
	if s := updatePicture(tr, cache); s == nil || s.Ask != "a new file under the old name" {
		t.Fatalf("a broken cache starts over: %+v", s)
	}
	if updatePicture(filepath.Join(dir, "missing.jsonl"), cache) != nil {
		t.Fatal("a missing transcript gives nothing")
	}
}

func TestABigBacklogIsSkippedToItsTail(t *testing.T) {
	dir := t.TempDir()
	tr := filepath.Join(dir, "s.jsonl")
	var b strings.Builder
	b.WriteString(tAsk("old ask") + bash("a", "make check") + tRes("a", "Exit code 2", true))
	pad := tRes("zz", strings.Repeat("y", 64*1024), false)
	for b.Len() < backlogMaxBytes+512*1024 {
		b.WriteString(pad)
	}
	b.WriteString(tAsk("new ask") + bash("b", "ls") + tRes("b", "x", false))
	writeFile(t, tr, b.String())
	p := updatePicture(tr, filepath.Join(dir, "c.json"))
	if p.Ask != "new ask" || len(p.Open) != 0 || p.Offset != int64(b.Len()) {
		t.Fatalf("ask %q open %d offset %d of %d", p.Ask, len(p.Open), p.Offset, b.Len())
	}
}

func TestAnUpdateReadsOnlyWhatIsNew(t *testing.T) {
	dir := t.TempDir()
	tr := filepath.Join(dir, "s.jsonl")
	cache := filepath.Join(dir, "c.json")
	var b strings.Builder
	b.WriteString(tAsk("x"))
	for i := 0; b.Len() < 3*1024*1024; i++ {
		id := "t" + strings.Repeat("q", i%5) + string(rune('a'+i%26)) + string(rune('a'+(i/26)%26)) + string(rune('a'+(i/676)%26))
		b.WriteString(bash(id, "uv run pytest tests/test_a.py -q") + tRes(id, strings.Repeat("line of output\n", 200), i%9 == 0))
	}
	writeFile(t, tr, b.String())
	read := updatePicture(tr, cache).Offset
	if read != int64(b.Len()) {
		t.Fatalf("read %d of %d bytes", read, b.Len())
	}
	before, _ := os.ReadFile(cache)
	tail := bash("last", "uv run pytest -q") + tRes("last", strings.Repeat("ok\n", 20000), false)
	f, _ := os.OpenFile(tr, os.O_APPEND|os.O_WRONLY, 0o644)
	f.WriteString(tail)
	f.Close()
	want := updatePicture(tr, cache)
	if want.Phase != "verify" || want.Offset != read+int64(len(tail)) {
		t.Fatalf("phase %s at %d", want.Phase, want.Offset)
	}
	// The same update with everything already read turned to noise: a picture built from the tail alone is unchanged.
	writeFile(t, tr, strings.Repeat("#", int(read))+tail)
	os.WriteFile(cache, before, 0o644)
	got := updatePicture(tr, cache)
	a, _ := json.Marshal(want)
	z, _ := json.Marshal(got)
	if string(a) != string(z) {
		t.Fatalf("the update read what it had read before: %d bytes of picture against %d", len(z), len(a))
	}
	// Control: with no cache the whole file is read, and the noise shows.
	os.Remove(cache)
	whole, _ := json.Marshal(updatePicture(tr, cache))
	if string(whole) == string(a) {
		t.Fatal("control: a picture of the noise is the same as the real one, so the check above shows nothing")
	}
}

func TestThePictureCommandWritesTheCacheAndSaysNothing(t *testing.T) {
	dir := t.TempDir()
	os.MkdirAll(filepath.Join(dir, ".git"), 0o755)
	tr := filepath.Join(dir, "abc.jsonl")
	writeFile(t, tr, tAsk("x")+bash("a", "uv run pytest -q")+tRes("a", "1 passed", false))
	event, _ := json.Marshal(map[string]any{"session_id": "abc/../x", "cwd": dir, "transcript_path": tr})
	if code := runPicture(event); code != 0 {
		t.Fatalf("code %d", code)
	}
	raw, err := os.ReadFile(filepath.Join(dir, ".claude", "mcm-picture", "abc_.._x.json"))
	if err != nil || !strings.Contains(string(raw), `"phase":"verify"`) {
		t.Fatalf("%v %s", err, raw)
	}
	if runPicture([]byte("{")) != 0 || runPicture([]byte(`{"session_id":"s","cwd":"`+filepath.ToSlash(dir)+`"}`)) != 0 {
		t.Fatal("a bad event is not a fault")
	}
}

func TestOnlyCommandsAndEditsOpenFailures(t *testing.T) {
	p := feed(tAsk("x"), tUse("a", "mcp__claude-in-chrome__navigate", map[string]any{"url": "u"}), tRes("a", "Tab 1 is not in the group", true),
		tUse("b", "mcp__mcm-engine__read_rule", map[string]any{"title": "t"}), tRes("b", "Error executing tool read_rule: 1 validation error", true),
		tUse("c", "mcp__mcm-engine__session_handoff", map[string]any{}), tRes("c", "Error executing tool session_handoff", true),
		tUse("d", "Agent", map[string]any{}), tRes("d", "Cannot create agent worktree", true))
	if len(p.Open) != 0 {
		t.Fatalf("open = %+v", p.Open)
	}
}

func TestACompoundCommandCountsEachThingItDoes(t *testing.T) {
	recent := func(cmd string) string {
		return strings.Join(feed(tAsk("x"), bash("a", cmd), tRes("a", "ok", false)).Recent, " ")
	}
	want := map[string]string{
		"cat > tests/test_a.py <<'EOF'\nimport pytest\nEOF\nuv run pytest tests/test_a.py -q 2>&1 | tail -3": "edit test",
		"uv run pytest -q && git add a.py && git commit -m x":                                                "test wrap",
		"cd /p && git status --short; git log --oneline -3":                                                  "read",
		"sed -i '' s/a/b/ f.txt && sed -i '' s/c/d/ f.txt && make check":                                     "edit test",
		"git commit -m x && git push -q origin b && gh pr create --title t":                                  "wrap",
	}
	for cmd, kinds := range want {
		if got := recent(cmd); got != kinds {
			t.Errorf("recent(%q) = %q, want %q", cmd, got, kinds)
		}
	}
	p := feed(tAsk("x"), bash("a", "cat > tests/test_a.py <<'EOF'\nx\nEOF\nuv run pytest tests/test_a.py -q"), tRes("a", "collected 1 item\n\ntests/test_a.py F\nFAILED tests/test_a.py::test_x - assert 1 == 2\n1 failed in 0.1s", false))
	if len(p.Open) != 1 || p.Open[0].Sig != "test:pytest tests/test_a.py" || !strings.HasPrefix(p.Open[0].Text, "FAILED tests/test_a.py::test_x") {
		t.Fatalf("open = %+v", p.Open)
	}
}

func TestCommandsThatOnlyLookLikeEdits(t *testing.T) {
	want := map[string]string{
		"uv run reorg run /x --designs 3 > tmp/pilot.log 2>&1":         "read",
		"timeout 540 uv run pytest -q -p no:randomly 2>&1 > tmp/s.txt": "test",
		"git fetch -q origin && git switch -q -c readme origin/main":   "read",
		"git add a.py b.py":                                       "read",
		"mkdir -p tmp/issues && ls tmp":                           "read",
		"python3 - <<'PY'\nimport sys\nsys.stdout.write('x')\nPY": "read",
		"python3 - <<'PY'\nfrom pathlib import Path\nPath('a').write_text(s, encoding='utf-8')\nPY": "edit",
		"echo done > notes.txt":       "edit",
		"printf 'a\\n' >> .gitignore": "edit",
		"git rebase origin/main":      "edit",
		"git stash push -m x":         "edit",
	}
	for cmd, kind := range want {
		if got := bashKind(cmd); got != kind {
			t.Errorf("bashKind(%q) = %q, want %q", cmd, got, kind)
		}
	}
	if _, call := picBash("timeout 540 uv run pytest -q tests/test_a.py"); call.Sig != "test:pytest tests/test_a.py" {
		t.Errorf("sig behind timeout = %q", call.Sig)
	}
	if _, call := picBash("cd /p; python3 - <<'PY'\nPath('a').write_text(s)\nPY"); call.Sig != "bash:python3" {
		t.Errorf("sig of a scripted write = %q", call.Sig)
	}
}

func TestStoringWhatWasLearnedIsWrapUpAndACommitOutranksAnOldFailure(t *testing.T) {
	edit := tUse("c", "Edit", map[string]any{"file_path": "/p/a.py"}) + tRes("c", "ok", false)
	for tool, want := range map[string]string{"add_rule": "edit", "add_knowledge": "edit", "add_negative": "edit", "session_handoff": "wrap-up"} {
		if got := phaseOf(tAsk("x"), edit, tUse("k", "mcp__mcm-engine__"+tool, map[string]any{}), tRes("k", "ok", false)); got != want {
			t.Errorf("%s: %q", tool, got)
		}
	}
	if got := phaseOf(tAsk("x"), edit, tUse("k", "mcp__mcm-engine__search", map[string]any{}), tRes("k", "ok", false)); got != "edit" {
		t.Errorf("a search is not wrap-up: %q", got)
	}
	fail := bash("a", "uv run pytest tests/test_a.py -q") + tRes("a", "Exit code 1\n1 failed", true)
	p := feed(tAsk("x"), fail, edit, bash("d", "git add a.py && git commit -m wip"), tRes("d", "ok", false))
	if p.Phase != "wrap-up" || len(p.Open) != 0 {
		t.Fatalf("a commit that went through leaves no failure open: %s %+v", p.Phase, p.Open)
	}
	q := feed(tAsk("x"), fail, edit, bash("d", "git commit -m wip"), tRes("d", "Exit code 1\nnothing to commit", true))
	if len(q.Open) != 2 {
		t.Fatalf("a commit that failed closes nothing: %+v", q.Open)
	}
	r := feed(tAsk("x"), tUse("e", "Edit", map[string]any{"file_path": "/p/a.py"}), tRes("e", "File has been modified since read", true),
		tUse("f", "Read", map[string]any{"file_path": "/p/a.py"}), tRes("f", "x", false))
	if len(r.Open) != 1 || r.Phase != "explore" {
		t.Fatalf("an edit that did not apply is open but is not debugging: %s %+v", r.Phase, r.Open)
	}
}

func TestAPassingRunOfOneFileClosesAWholeSuiteFailure(t *testing.T) {
	p := feed(tAsk("x"), bash("a", "uv run pytest -q"), tRes("a", "Exit code 1\n1 failed, 80 passed", true),
		bash("b", "uv run pytest tests/test_a.py -q"), tRes("b", "3 passed", false))
	if len(p.Open) != 0 {
		t.Fatalf("open = %+v", p.Open)
	}
	q := feed(tAsk("x"), bash("a", "make check"), tRes("a", "Exit code 2", true), bash("b", "uv run pytest -q"), tRes("b", "3 passed", false))
	if len(q.Open) != 1 {
		t.Fatalf("another program passing closed it: %+v", q.Open)
	}
}

func TestAProbeThatReportsAnErrorIsAFailureButANoMatchIsNot(t *testing.T) {
	p := feed(tAsk("x"), bash("a", "ping -c 2 10.0.0.6; nc -z -v 10.0.0.6 1883"), tRes("a", "Exit code 1\nnc: connectx to 10.0.0.6 port 1883 (tcp) failed: Connection refused", true))
	if len(p.Open) != 1 || p.Phase != "debug" || !strings.Contains(p.Open[0].Text, "Connection refused") {
		t.Fatalf("probe: %s %+v", p.Phase, p.Open)
	}
	for _, text := range []string{"Exit code 1", "Exit code 1\n", "Exit code 2\n0"} {
		if q := feed(tAsk("x"), bash("a", "grep -c foo a.py"), tRes("a", text, true)); len(q.Open) != 0 {
			t.Errorf("no match %q: %+v", text, q.Open)
		}
	}
	if q := feed(tAsk("x"), bash("a", "cat missing.txt"), tRes("a", "Exit code 1\ncat: missing.txt: No such file or directory", true)); len(q.Open) != 1 {
		t.Errorf("a missing file: %+v", q.Open)
	}
}

func TestRunningAScriptIsVerifying(t *testing.T) {
	for cmd, kind := range map[string]string{
		"uv run fb_local_access.py --help":                        "test",
		"timeout 30 uv run --with paho-mqtt python mqtt_check.py": "test",
		"python3 tools/render.py out.png":                         "test",
		"./scripts/smoke.sh":                                      "test",
		"bash run_all.sh":                                         "test",
		"node build.js":                                           "test",
		"python3 -c 'print(1)'":                                   "read",
		"python3 - <<'PY'\nprint(1)\nPY":                          "read",
		"uv run mcm-engine stats":                                 "read",
	} {
		if got := bashKind(cmd); got != kind {
			t.Errorf("bashKind(%q) = %q, want %q", cmd, got, kind)
		}
	}
	got := strings.Join(feed(tAsk("x"), bash("a", "cat > check.py <<'EOF'\nprint(1)\nEOF\nuv run python check.py"), tRes("a", "1", false)).Recent, " ")
	if got != "edit test" {
		t.Errorf("write then run: %q", got)
	}
}

func TestATestFailureClosesWhenAnyRunnerOfTheCommandPassesOnTheSameFile(t *testing.T) {
	fail := bash("a", "uv run ruff format -q tests/test_tour.py; uv run pytest tests/test_tour.py -q 2>&1 | tail -4") +
		tRes("a", "FAILED tests/test_tour.py::test_x\n1 failed", false)
	p := feed(tAsk("x"), fail)
	if len(p.Open) != 1 {
		t.Fatalf("open = %+v", p.Open)
	}
	p.feed([]byte(bash("b", "uv run pytest tests/test_other.py -q") + tRes("b", "2 passed", false)))
	if len(p.Open) != 1 {
		t.Fatalf("another file closed it: %+v", p.Open)
	}
	p.feed([]byte(bash("c", "uv run pytest tests/test_tour.py -q") + tRes("c", "2 passed", false)))
	if len(p.Open) != 0 {
		t.Fatalf("the same file passing under one of its runners: %+v", p.Open)
	}
}

func TestAnAskAboutSomethingBrokenMakesLookingAroundDebugging(t *testing.T) {
	look := tUse("a", "Read", map[string]any{"file_path": "/p/a.py"}) + tRes("a", "x", false)
	for ask, want := range map[string]string{
		"the controller will not connect over mqtt, why?": "debug",
		"CI is failing on main, fix it":                   "debug",
		"there's a bug in the parser":                     "debug",
		"getting an error when I run the importer":        "debug",
		"the app shows Could not reach the controller":    "debug",
		"it is unable to log in since the upgrade":        "debug",
		"add a dark mode to the settings page":            "explore",
		"write a prefix tree":                             "explore",
	} {
		if got := phaseOf(tAsk(ask), look); got != want {
			t.Errorf("%q: %q, want %q", ask, got, want)
		}
	}
	edit := tUse("c", "Edit", map[string]any{"file_path": "/p/a.py"}) + tRes("c", "ok", false)
	if got := phaseOf(tAsk("CI is failing on main, fix it"), look, edit); got != "edit" {
		t.Errorf("editing is editing whatever was asked: %q", got)
	}
}
