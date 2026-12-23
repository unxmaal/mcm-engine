package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func quietHook(t *testing.T) {
	t.Helper()
	home := t.TempDir()
	for k, v := range map[string]string{"MCM_LESSONS": "0", "MCM_COVERAGE_GATE": "0", "MCM_PREPARED": "", "MCM_RULES_FILE": "",
		"HOME": home, "USERPROFILE": home} {
		t.Setenv(k, v)
	}
}

func rulesFile(t *testing.T, doc string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "rules.json")
	if err := os.WriteFile(path, []byte(doc), 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func hookSays(t *testing.T, root, tool string, input map[string]any) map[string]any {
	t.Helper()
	out := captured(t, func() {
		runPreToolUse(event(map[string]any{"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": root,
			"tool_name": tool, "tool_input": input}))
	})
	if strings.TrimSpace(out) == "" {
		return map[string]any{}
	}
	var v map[string]map[string]any
	if err := json.Unmarshal([]byte(out), &v); err != nil {
		t.Fatalf("hook wrote %q", out)
	}
	return v["hookSpecificOutput"]
}

func said(o ruleOutcome) string {
	switch {
	case o.deny != nil:
		return "deny:" + o.deny.ID
	case o.ask != nil:
		return "ask:" + o.ask.ID
	}
	var ids []string
	for _, r := range o.inject {
		ids = append(ids, r.ID)
	}
	if len(ids) == 0 {
		return ""
	}
	return "inject:" + strings.Join(ids, ",")
}

func outcomeOf(table *ruleTable, tool string, input, s map[string]any, cwd string) string {
	return said(table.outcome(newCall(tool, input, s, nil, cwd), s, nowEpoch()))
}

func bashIn(cmd string) map[string]any { return map[string]any{"command": cmd} }

func fileIn(path string) map[string]any { return map[string]any{"file_path": path, "content": "x\n"} }

func TestPathConditionsReadTheFileAWriteOrEditTargets(t *testing.T) {
	quietHook(t)
	root := project(t)
	os.MkdirAll(filepath.Join(root, "docs"), 0o755)
	os.WriteFile(filepath.Join(root, "docs", "old.md"), []byte("x"), 0o644)
	table := rulesWith(t,
		`{"id": "under", "tool": ["Write", "Edit"], "action": "deny", "when": {"path": {"under": ["gen", "/opt/locked", "~/vault"]}}}`,
		`{"id": "ext-new", "tool": "Write", "action": "deny", "when": {"path": {"ext": [".md", "rst"], "new": true}}}`,
		`{"id": "base", "tool": "MultiEdit", "action": "deny", "when": {"path": {"base": ["Makefile"]}}}`,
		`{"id": "match", "tool": "NotebookEdit", "action": "deny", "when": {"path": {"match": "/secrets?/[^/]+\\.ipynb$"}}}`,
		`{"id": "old", "tool": "Edit", "action": "deny", "when": {"path": {"ext": [".md"], "new": false}, "not": {"path": {"base": ["README.md"]}}}}`)
	home, _ := os.UserHomeDir()
	cases := []struct{ tool, path, want string }{
		{"Write", filepath.Join(root, "gen", "a.py"), "deny:under"},
		{"Edit", "gen/deep/a.py", "deny:under"},
		{"Edit", "./src/../gen/a.py", "deny:under"},
		{"Write", "/opt/locked/x", "deny:under"},
		{"Write", filepath.Join(home, "vault", "k"), "deny:under"},
		{"Write", filepath.Join(root, "general", "a.py"), ""},
		{"Write", "/opt/lockedout/x", ""},
		{"MultiEdit", filepath.Join(root, "gen", "a.py"), ""},
		{"Write", filepath.Join(root, "docs", "new.MD"), "deny:ext-new"},
		{"Write", "docs/new.rst", "deny:ext-new"},
		{"Write", filepath.Join(root, "docs", "old.md"), ""},
		{"Edit", filepath.Join(root, "docs", "new.md"), ""},
		{"Edit", filepath.Join(root, "docs", "old.md"), "deny:old"},
		{"MultiEdit", filepath.Join(root, "sub", "Makefile"), "deny:base"},
		{"MultiEdit", filepath.Join(root, "sub", "Makefile.am"), ""},
		{"Bash", "", ""},
	}
	for _, c := range cases {
		if got := outcomeOf(table, c.tool, fileIn(c.path), map[string]any{}, root); got != c.want {
			t.Errorf("%s %s: %q, want %q", c.tool, c.path, got, c.want)
		}
	}
	nb := map[string]any{"notebook_path": filepath.Join(root, "secret", "a.ipynb"), "new_source": "x"}
	if got := outcomeOf(table, "NotebookEdit", nb, map[string]any{}, root); got != "deny:match" {
		t.Errorf("NotebookEdit: %q", got)
	}
}

func TestContentConditionsReadWhatIsBeingWritten(t *testing.T) {
	quietHook(t)
	root := project(t)
	table := rulesWith(t, `{"id": "key", "tool": ["Write", "Edit", "MultiEdit", "NotebookEdit"], "action": "deny", "when": {"content": "AKIA[A-Z0-9]{16}"}}`)
	key := "AKIAABCDEFGHIJKLMNOP"
	path := filepath.Join(root, "a.py")
	cases := map[string]struct {
		tool  string
		input map[string]any
		want  string
	}{
		"write":         {"Write", map[string]any{"file_path": path, "content": "k = '" + key + "'"}, "deny:key"},
		"write clean":   {"Write", map[string]any{"file_path": path, "content": "k = 1"}, ""},
		"edit new":      {"Edit", map[string]any{"file_path": path, "old_string": "a", "new_string": key}, "deny:key"},
		"edit removes":  {"Edit", map[string]any{"file_path": path, "old_string": key, "new_string": "a"}, ""},
		"multiedit":     {"MultiEdit", map[string]any{"file_path": path, "edits": []any{map[string]any{"old_string": "a", "new_string": "b"}, map[string]any{"old_string": "c", "new_string": key}}}, "deny:key"},
		"notebook":      {"NotebookEdit", map[string]any{"notebook_path": path, "new_source": key}, "deny:key"},
		"past the cap":  {"Write", map[string]any{"file_path": path, "content": strings.Repeat("x", contentCap) + key}, ""},
		"under the cap": {"Write", map[string]any{"file_path": path, "content": strings.Repeat("x", contentCap-len(key)) + key}, "deny:key"},
		"not a string":  {"Write", map[string]any{"file_path": path, "content": 7}, ""},
	}
	for name, c := range cases {
		if got := outcomeOf(table, c.tool, c.input, map[string]any{}, root); got != c.want {
			t.Errorf("%s: %q, want %q", name, got, c.want)
		}
	}
}

func TestARowWithAConditionItsToolCannotAnswerIsSkipped(t *testing.T) {
	good := []string{
		`{"id": "g1", "tool": ["Bash", "Write"], "action": "inject", "when": {"flag": {"set": "f"}}}`,
		`{"id": "g2", "tool": ["write", "EDIT"], "action": "ask", "when": {"path": {"under": ["x"]}, "flag": {"unset": "f"}}}`,
		`{"id": "g3", "tool": "Bash", "action": "mark", "clear": ["f"], "when": {"program": ["true"]}}`,
		`{"id": "g4", "tool": "shell", "action": "deny", "when": {"program": ["true"], "flag": {"set": "f"}}}`,
	}
	bad := []string{
		`{"id": "b1", "tool": "Edit", "action": "deny", "when": {"program": ["echo"]}}`,
		`{"id": "b2", "tool": "Bash", "action": "deny", "when": {"path": {"under": ["/tmp"]}}}`,
		`{"id": "b3", "tool": ["Bash", "Write"], "action": "deny", "when": {"content": "x"}}`,
		`{"id": "b4", "tool": ["Bash", "Write"], "action": "deny", "when": {"any": [{"flag": {"set": "f"}}, {"tokens": [{"in": ["x"]}]}]}}`,
		`{"id": "b5", "tool": "Write", "action": "deny", "when": {"ref": "test-runner"}}`,
		`{"id": "b6", "tool": "Bash", "action": "mark", "when": {"program": ["true"]}}`,
		`{"id": "b7", "tool": "Bash", "action": "deny", "set": ["f"], "when": {"program": ["true"]}}`,
		`{"id": "b8", "tool": "Bash", "action": "deny", "when": {"flag": {"set": "f", "unset": "g"}}}`,
		`{"id": "b9", "tool": "Bash", "action": "deny", "when": {"flag": {}}}`,
		`{"id": "b10", "tool": "Write", "action": "deny", "when": {"path": {}}}`,
		`{"id": "b11", "tool": "Write", "action": "deny", "when": {"path": {"match": "(x"}}}`,
		`{"id": "b12", "tool": "Write", "action": "deny", "when": {"content": "(x"}}`,
		`{"id": "b13", "tool": [], "action": "deny", "when": {"flag": {"set": "f"}}}`,
		`{"id": "b14", "tool": 7, "action": "deny", "when": {"flag": {"set": "f"}}}`,
		`{"id": "b15", "tool": "Write", "action": "deny", "when": {"path": {"depth": 3}}}`,
		`{"id": "b16", "tool": "Bash", "action": "mark", "set": [""], "when": {"program": ["true"]}}`,
	}
	table := rulesWith(t, append(append([]string{}, good...), bad...)...)
	var ids []string
	for _, r := range table.rules[:len(table.rules)-len(rowCommands)] {
		ids = append(ids, r.ID)
	}
	if got := strings.Join(ids, " "); got != "g4 g3 g2 g1" {
		t.Errorf("rows loaded: %q", got)
	}
	if got := deniedBy(table, "git add -A", denyContext{}); got != "git-add-all" {
		t.Errorf("git add -A denied by %q", got)
	}
}

const actionRows = `{"rules": [
 {"id": "ask-md", "tool": "Write", "action": "ask", "kb": "house", "reason": "a new doc file", "instead": "put it in the README",
  "when": {"path": {"ext": [".md"], "new": true}}},
 {"id": "note", "tool": ["Edit", "Write"], "action": "inject", "once": true, "reason": "run gofmt after", "when": {"path": {"ext": ["go", "md"]}}},
 {"id": "note-2", "tool": "Write", "action": "inject", "reason": "tests live beside the code", "instead": "add one", "when": {"path": {"ext": ["go"]}}},
 {"id": "deny-key", "tool": ["Write", "Edit", "MultiEdit"], "action": "deny", "kb": "house", "reason": "a key in a file", "instead": "use the keychain",
  "when": {"content": "AKIA[A-Z0-9]{16}"}},
 {"id": "saw-fetch", "tool": "Bash", "action": "mark", "set": ["fetched"], "when": {"program": ["git"], "sub": [["fetch", "pull"]]}},
 {"id": "lost-fetch", "tool": "Bash", "action": "mark", "clear": ["fetched"], "when": {"program": ["git"], "sub": [["gc"]]}},
 {"id": "branch-blind", "tool": "Bash", "action": "ask", "reason": "branching without a fetch", "instead": "git fetch origin first",
  "when": {"flag": {"unset": "fetched"}, "program": ["git"], "sub": [["switch"]], "args": [{"in": ["-c"]}]}},
 {"id": "mark-add", "tool": "Bash", "action": "mark", "set": ["added"], "when": {"program": ["git"], "sub": [["add"]]}},
 {"id": "needs-added", "tool": "Bash", "action": "inject", "reason": "added is set", "when": {"flag": {"set": "added"}, "program": ["echo"]}},
 {"id": "deny-once", "tool": "Bash", "action": "deny", "once": true, "reason": "think first", "when": {"program": ["shred"]}}
]}`

func eventLines(t *testing.T, root string) string {
	t.Helper()
	raw, _ := os.ReadFile(eventsPath(root))
	return string(raw)
}

func TestEveryActionReachesThePreToolUseOutputPlainAndPrepared(t *testing.T) {
	for _, mode := range []string{"", "1"} {
		quietHook(t)
		t.Setenv("MCM_PREPARED", mode)
		t.Setenv("MCM_RULES_FILE", rulesFile(t, actionRows))
		root := project(t)
		md, gofile := filepath.Join(root, "notes.md"), filepath.Join(root, "a.go")

		got := hookSays(t, root, "Write", fileIn(md))
		if got["permissionDecision"] != "ask" || got["permissionDecisionReason"] != "[mcm-engine] ASK (ask-md, house): a new doc file. Instead: put it in the README." {
			t.Errorf("prepared=%q new md: %v", mode, got)
		}
		if _, has := got["additionalContext"]; has {
			t.Errorf("prepared=%q an inject row spoke under an ask: %v", mode, got)
		}
		os.WriteFile(md, []byte("x"), 0o644)
		got = hookSays(t, root, "Write", fileIn(md))
		if got["additionalContext"] != "[mcm-engine] run gofmt after." || got["permissionDecision"] != nil {
			t.Errorf("prepared=%q the outranked once row was used up, or the ask fired on an existing file: %v", mode, got)
		}
		if got = hookSays(t, root, "Edit", map[string]any{"file_path": md, "old_string": "x", "new_string": "y"}); len(got) != 0 {
			t.Errorf("prepared=%q a once row spoke twice: %v", mode, got)
		}
		got = hookSays(t, root, "Write", fileIn(gofile))
		if got["additionalContext"] != "[mcm-engine] tests live beside the code. Instead: add one." {
			t.Errorf("prepared=%q go file: %v", mode, got)
		}
		got = hookSays(t, root, "Write", map[string]any{"file_path": filepath.Join(root, "k.md"), "content": "AKIAABCDEFGHIJKLMNOP"})
		if got["permissionDecision"] != "deny" || got["permissionDecisionReason"] != "[mcm-engine] DENIED (deny-key, house): a key in a file. Instead: use the keychain." {
			t.Errorf("prepared=%q deny does not outrank ask: %v", mode, got)
		}

		if got = hookSays(t, root, "Bash", bashIn("git switch -c x")); got["permissionDecision"] != "ask" ||
			got["permissionDecisionReason"] != "[mcm-engine] ASK (branch-blind): branching without a fetch. Instead: git fetch origin first." {
			t.Errorf("prepared=%q branch before fetch: %v", mode, got)
		}
		if got = hookSays(t, root, "Bash", bashIn("git fetch origin")); len(got) != 0 {
			t.Errorf("prepared=%q a mark row spoke: %v", mode, got)
		}
		if got = hookSays(t, root, "Bash", bashIn("git switch -c x")); len(got) != 0 {
			t.Errorf("prepared=%q branch after fetch: %v", mode, got)
		}
		hookSays(t, root, "Bash", bashIn("git gc"))
		if got = hookSays(t, root, "Bash", bashIn("git switch -c x")); got["permissionDecision"] != "ask" {
			t.Errorf("prepared=%q branch after the flag was cleared: %v", mode, got)
		}

		if got = hookSays(t, root, "Bash", bashIn("git add -A")); got["permissionDecision"] != "deny" {
			t.Errorf("prepared=%q git add -A: %v", mode, got)
		}
		if got = hookSays(t, root, "Bash", bashIn("echo hi")); len(got) != 0 {
			t.Errorf("prepared=%q a denied call set its flag: %v", mode, got)
		}
		hookSays(t, root, "Bash", bashIn("git add a.txt"))
		if got = hookSays(t, root, "Bash", bashIn("echo hi")); got["additionalContext"] != "[mcm-engine] added is set." {
			t.Errorf("prepared=%q flag read: %v", mode, got)
		}

		if got = hookSays(t, root, "Bash", bashIn("shred x")); got["permissionDecisionReason"] != "[mcm-engine] DENIED (deny-once): think first." {
			t.Errorf("prepared=%q once deny: %v", mode, got)
		}
		if got = hookSays(t, root, "Bash", bashIn("shred x")); len(got) != 0 {
			t.Errorf("prepared=%q a once deny spoke twice: %v", mode, got)
		}

		log := eventLines(t, root)
		for _, want := range []string{
			`"action":"rule","rule":"ask-md","rule_action":"ask"`, `"action":"rule","rule":"note","rule_action":"inject"`,
			`"action":"rule","rule":"saw-fetch","rule_action":"mark"`, `"action":"deny","pattern":"deny-key"`, `"action":"deny","pattern":"git-add-all"`,
		} {
			if !strings.Contains(log, want) {
				t.Errorf("prepared=%q no event %s in\n%s", mode, want, log)
			}
		}
		if strings.Count(log, `"rule":"mark-add"`) != 1 || strings.Contains(log, `"rule":"note","rule_action":"inject","session_id":"s1","tool":"Edit"`) {
			t.Errorf("prepared=%q the mark of a denied call was logged:\n%s", mode, log)
		}
	}
}

func TestFlagsAreBoundedAndAnUnreadableStateStillAnswers(t *testing.T) {
	quietHook(t)
	t.Setenv("MCM_RULES_FILE", rulesFile(t, actionRows))
	root := project(t)
	os.WriteFile(statePath(root), []byte("{not json"), 0o644)
	if got := hookSays(t, root, "Bash", bashIn("git switch -c x")); got["permissionDecision"] != "ask" {
		t.Errorf("with a broken state file: %v", got)
	}
	os.WriteFile(statePath(root), []byte(`{"s1": {"rule_flags": "yes"}}`), 0o644)
	if got := hookSays(t, root, "Bash", bashIn("git switch -c x")); got["permissionDecision"] != "ask" {
		t.Errorf("with flags of the wrong type: %v", got)
	}

	s := map[string]any{}
	for i := 0; i < flagCap*2; i++ {
		setFlag(s, "f"+strings.Repeat("x", i), epoch(1000+i))
	}
	flags := s["rule_flags"].(map[string]any)
	if len(flags) != flagCap {
		t.Fatalf("%d flags kept, cap %d", len(flags), flagCap)
	}
	if _, kept := flags["f"+strings.Repeat("x", flagCap*2-1)]; !kept {
		t.Error("the newest flag was dropped")
	}
	if _, kept := flags["f"]; kept {
		t.Error("the oldest flag was kept")
	}
}

func TestLocalRowsReplaceRemoveAndAddToTheEmbeddedTable(t *testing.T) {
	quietHook(t)
	root := project(t)
	if rulesFor(root) != defaultRules() {
		t.Error("with no local file the table is not the embedded one")
	}
	local := filepath.Join(root, ".claude", "mcm-rules.json")
	os.WriteFile(local, []byte(`{
	  "programs": {"docker": {"value_flags": ["--context"]}},
	  "define": {"prune": {"program": ["docker"], "sub": [["system"], ["prune"]]}},
	  "rules": [
	    {"id": "docker-prune", "tool": "Bash", "action": "deny", "reason": "r", "when": {"ref": "prune"}},
	    {"id": "git-add-all", "off": true},
	    {"id": "fixture-gh-merge", "tool": "Bash", "action": "deny", "reason": "no closing", "when": {"program": ["gh"], "sub": [["pr"], ["close"]]}},
	    {"id": "broken", "tool": "Bash", "action": "deny", "when": {"moon": 1}},
	    {"id": "podman", "tool": "Bash", "action": "deny", "when": {"program": ["podman"]}}
	  ]}`), 0o644)
	table := rulesFor(root)
	for cmd, want := range map[string]string{
		"docker --context prod system prune": "docker-prune",
		"git add -A":                         "",
		"gh pr merge 3":                      "",
		"gh pr close 3":                      "fixture-gh-merge",
		"pytest -n auto":                     "pytest-n-auto",
		"podman ps":                          "podman",
	} {
		if got := deniedBy(table, cmd, denyContext{cwd: root}); got != want {
			t.Errorf("project file: %q denied by %q, want %q", cmd, got, want)
		}
	}
	if last := table.rules[len(table.rules)-3]; last.ID != "fixture-gh-merge" || last.Reason != "no closing" {
		t.Errorf("a replaced row moved: %+v", last)
	}

	t.Setenv("MCM_RULES_FILE", rulesFile(t, `{
	  "define": {"prune": {"program": ["docker"], "sub": [["image"], ["prune"]]}},
	  "rules": [{"id": "podman", "off": true}, {"id": "git-add-all", "tool": "Bash", "action": "deny", "when": {"program": ["git"], "sub": [["add"]], "args": [{"in": ["-A"]}]}}]}`))
	table = rulesFor(root)
	for cmd, want := range map[string]string{
		"docker system prune": "",
		"docker image prune":  "docker-prune",
		"podman ps":           "",
		"git add -A":          "git-add-all",
		"git add .":           "",
	} {
		if got := deniedBy(table, cmd, denyContext{cwd: root}); got != want {
			t.Errorf("env file: %q denied by %q, want %q", cmd, got, want)
		}
	}
}

func TestABadLocalFileIsIgnoredSilently(t *testing.T) {
	quietHook(t)
	root := project(t)
	local := filepath.Join(root, ".claude", "mcm-rules.json")
	for name, doc := range map[string]string{"not json": "{nope", "wrong shape": `{"rules": 7}`, "a list": "[]", "empty": ""} {
		os.WriteFile(local, []byte(doc), 0o644)
		t.Setenv("MCM_RULES_FILE", rulesFile(t, doc))
		table := rulesFor(root)
		if len(table.rules) != len(rowCommands) {
			t.Errorf("%s: %d rows", name, len(table.rules))
		}
		if got := deniedBy(table, "git add -A", denyContext{cwd: root}); got != "git-add-all" {
			t.Errorf("%s: git add -A denied by %q", name, got)
		}
		if got := hookSays(t, root, "Bash", bashIn("git add -A")); got["permissionDecision"] != "deny" {
			t.Errorf("%s: the hook said %v", name, got)
		}
	}
	os.Remove(local)
	t.Setenv("MCM_RULES_FILE", filepath.Join(root, "missing.json"))
	if rulesFor(root) != defaultRules() {
		t.Error("a missing env file changed the table")
	}
	t.Setenv("MCM_RULES_FILE", root)
	if rulesFor(root) != defaultRules() {
		t.Error("a directory as the env file changed the table")
	}
}

func TestRulePathsAreSlashedAndComparedTheSameOnEveryOS(t *testing.T) {
	old := pathSep
	defer func() { pathSep = old }()
	pathSep = '\\'
	for _, c := range [][3]string{
		{`C:\proj\sub\..\a.md`, `C:\proj`, "C:/proj/a.md"},
		{`docs\a.md`, `C:\proj`, "C:/proj/docs/a.md"},
		{"docs/a.md", "C:/proj/", "C:/proj/docs/a.md"},
		{"/c/Users/x/a.md", `C:\proj`, "c:/Users/x/a.md"},
		{"/tmp/x", `C:\proj`, "/tmp/x"},
		{".", `C:\proj`, "C:/proj"},
	} {
		if got := rulePath(c[0], c[1]); got != c[2] {
			t.Errorf("windows rulePath(%q, %q) = %q, want %q", c[0], c[1], got, c[2])
		}
	}
	pathSep = '/'
	for _, c := range [][3]string{
		{"a/../b.md", "/proj", "/proj/b.md"},
		{"/tmp//x/", "/proj", "/tmp/x"},
		{".", "/proj", "/proj"},
		{"rules", "/proj/", "/proj/rules"},
		{`a\b.md`, "/proj", `/proj/a\b.md`},
	} {
		if got := rulePath(c[0], c[1]); got != c[2] {
			t.Errorf("rulePath(%q, %q) = %q, want %q", c[0], c[1], got, c[2])
		}
	}
	for _, c := range []struct {
		path, dir string
		want      bool
	}{
		{"/tmp/x", "/tmp", true}, {"/tmp", "/tmp", true}, {"/tmpx/a", "/tmp", false}, {"/a/b", "/", true},
		{"/tmp/x", "/tmp/", true}, {"/Proj/a", "/proj", false},
		{"C:/Proj/rules/a.md", "c:/proj/rules", true}, {"c:/proj/rulesets/a", "C:/proj/rules", false}, {"D:/proj/rules/a", "C:/proj/rules", false},
	} {
		if got := pathUnder(c.path, c.dir); got != c.want {
			t.Errorf("pathUnder(%q, %q) = %v", c.path, c.dir, got)
		}
	}
}

func TestTheTableIsNotParsedForAToolNoRowNames(t *testing.T) {
	quietHook(t)
	root := project(t)
	embedded := [][]byte{embeddedRules}
	for tool, want := range map[string]bool{"bash": true, "write": false, "read": false, "edit": false} {
		if got := docsName(embedded, tool); got != want {
			t.Errorf("embedded table names %s: %v", tool, got)
		}
	}
	local := [][]byte{[]byte(`{"rules": [{"id": "a", "tool": ["WRITE", "shell"], "action": "deny", "when": {"flag": {"set": "f"}}}]}`)}
	for tool, want := range map[string]bool{"bash": true, "write": true, "edit": false, "apply_patch": false} {
		if got := docsName(local, tool); got != want {
			t.Errorf("local table names %s: %v", tool, got)
		}
	}
	if tableFor("Read", root) != nil || tableFor("Write", root) != nil {
		t.Error("a table was built for a tool the embedded rows do not name")
	}
	if tableFor("Bash", root) != defaultRules() || tableFor("shell", root) != defaultRules() {
		t.Error("Bash does not get the embedded table")
	}
	t.Setenv("MCM_RULES_FILE", rulesFile(t, actionRows))
	if tableFor("Read", root) != nil {
		t.Error("a table was built for Read, which no row names")
	}
	if table := tableFor("MultiEdit", root); table == nil || len(table.rules) != len(rowCommands)+10 {
		t.Error("no table for a tool a local row names")
	}
}
