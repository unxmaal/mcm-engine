package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
)

func mkdirs(t *testing.T, parts ...string) string {
	t.Helper()
	dir := filepath.Join(parts...)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	return dir
}

func TestAFileTheToolsMadeIsToldFromOneTheWorkIsAbout(t *testing.T) {
	root := project(t)
	bare, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	nested := mkdirs(t, root, "tmp", "wt-9")
	mkdirs(t, nested, ".git")
	mkdirs(t, bare, ".claude", "mcm-picture")
	plain := mkdirs(t, bare, "scratch", "tool")
	writeFile(t, filepath.Join(plain, "pyproject.toml"), "[project]\n")
	for _, path := range []string{
		filepath.Join(root, "tmp", "tool-route", "run.log"),
		filepath.Join(root, "tmp", "task-1", "deep", "replay.py"),
		filepath.Join(root, "scratch", "notes.py"),
		filepath.Join(root, "Temp", "probe.go"),
		filepath.Join(bare, "claude", "session", "tasks", "bqzkwmvhx.output"),
		filepath.Join(bare, "projects", "p", "tool-results", "listing.txt"),
		filepath.Join(bare, "claude", "s", "scratchpad", "draft.py"),
		filepath.Join(root, "out", "3f2a9c1e-77aa-4c1b-9d2e-0a1b2c3d4e5f.json"),
		filepath.Join(root, "out", "9f86d081884c7d65.bin"),
		filepath.Join(root, "logs", "b7kq41x9m.output"),
		"tmp/lookup/replay.sh",
	} {
		if !generatedPath(path) {
			t.Errorf("%s is read as a file of the work", path)
		}
	}
	for _, path := range []string{
		filepath.Join(root, "hook", "prepare.go"),
		filepath.Join(root, "src", "billing", "ledger.py"),
		filepath.Join(nested, "hook", "prepare.go"),
		filepath.Join(plain, "src", "tool", "cli.py"),
		filepath.Join(root, "roles", "web", "tasks", "main.yml"),
		filepath.Join(root, "src", "template", "render.py"),
		filepath.Join(root, "src", "csv2json.py"),
		filepath.Join(root, "src", "utf8to16.c"),
		filepath.Join(root, "src", "sha256sum.go"),
		filepath.Join(root, "src", "base64url.py"),
		filepath.Join(root, "src", "decade10.py"),
		filepath.Join(root, "src", "feedback.py"),
		"/repo/src/billing/ledger.py",
		"hook/prepare.go",
		"roles/web/tasks/main.yml",
		"",
	} {
		if generatedPath(path) {
			t.Errorf("%s is read as a file the tools made", path)
		}
	}
}

func TestABackslashScratchPathIsStillScratch(t *testing.T) {
	old := pathSep
	pathSep = '\\'
	defer func() { pathSep = old }()
	if !generatedPath(`C:\Users\x\AppData\Local\Temp\claude\tasks\run.output`) {
		t.Error("a Windows temp path is read as a file of the work")
	}
	if generatedPath(`C:\repo\src\billing\ledger.py`) {
		t.Error("a Windows source path is read as scratch")
	}
}

func TestAScratchFileGivesNoLookupWordAndAnOrdinaryFileStillDoes(t *testing.T) {
	root := project(t)
	bare, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	task := filepath.Join(bare, "claude", "s", "tasks", "bqzkwmvhx.output")
	p := feed(
		tAsk("yes please"),
		tUse("r1", "Read", map[string]any{"file_path": filepath.Join(root, "src", "ledger.py")}),
		tRes("r1", "ok", false),
		tUse("r2", "Read", map[string]any{"file_path": filepath.Join(root, "src", "invoice.py")}),
		tRes("r2", "ok", false),
		tUse("r3", "Read", map[string]any{"file_path": filepath.Join(root, "tmp", "tool-route", "digest.log")}),
		tRes("r3", "ok", false),
		tUse("r4", "Read", map[string]any{"file_path": task}),
		tRes("r4", "ok", false),
	)
	q, src := buildQueriesFrom(p, "", nil)
	for _, junk := range []string{"bqzkwmvhx", "digest"} {
		if at(q, junk) >= 0 {
			t.Errorf("%q from a scratch path is a query: %v", junk, q)
		}
	}
	for _, want := range []string{"ledger", "invoice"} {
		if i := at(q, want); i < 0 || src[i] != "file" {
			t.Errorf("%q should be a file query, scratch files must not use up its place: %v %v", want, q, src)
		}
	}
	for _, call := range []map[string]any{
		{"tool_name": "Write", "tool_input": map[string]any{"file_path": filepath.Join(root, "tmp", "probe-353", "gatecheck.py"), "content": "x"}},
		{"tool_name": "Bash", "tool_input": map[string]any{"command": "cat " + filepath.ToSlash(task) + " " + filepath.ToSlash(filepath.Join(root, "tmp", "probe-353", "gatecheck.py"))}},
	} {
		q, _ := buildQueriesFrom(nil, "", call)
		for _, junk := range []string{"bqzkwmvhx", "gatecheck", "probe-353", "tasks"} {
			if at(q, junk) >= 0 {
				t.Errorf("%q from a scratch path in a %v call is a query: %v", junk, call["tool_name"], q)
			}
		}
	}
	q, src = buildQueriesFrom(nil, "", map[string]any{"tool_name": "Bash",
		"tool_input": map[string]any{"command": "uv run pytest " + filepath.ToSlash(filepath.Join(root, "tests", "test_ledger.py"))}})
	if i := at(q, "test_ledger"); i < 0 || src[i] != "call" {
		t.Errorf("an ordinary path argument is no longer a query: %v", q)
	}
}

func TestARelativePathIsReadFromWhereTheCallRan(t *testing.T) {
	root := project(t)
	mkdirs(t, root, "tmp", "wt-9", ".git")
	call := func(cmd string) map[string]any {
		return map[string]any{"tool_name": "Bash", "cwd": root, "tool_input": map[string]any{"command": cmd}}
	}
	q, src := buildQueriesFrom(nil, "", call("uv run pytest tmp/wt-9/tests/test_ledger.py"))
	if i := at(q, "test_ledger"); i < 0 || src[i] != "call" {
		t.Errorf("a file of a worktree under tmp, named from the checkout above it, gives no query: %v", q)
	}
	q, _ = buildQueriesFrom(nil, "", call("cat tmp/probe-353/gatecheck.py"))
	if at(q, "gatecheck") >= 0 {
		t.Errorf("a relative scratch path is a query: %v", q)
	}
	q, _ = buildQueriesFrom(nil, "", map[string]any{"tool_name": "Write", "cwd": root,
		"tool_input": map[string]any{"file_path": "tmp/wt-9/src/ledger_sync.py", "content": "x"}})
	if at(q, "ledger_sync") < 0 {
		t.Errorf("a Write to a worktree under tmp by a relative path gives no query: %v", q)
	}
}

// sends is how many searches the queries cost: a loose one goes to each lesson scope.
func sends(queries ...string) (n int) {
	for _, q := range queries {
		if n++; looseKey(q) != "" {
			n++
		}
	}
	return
}

const junkCommand = `gh pr view 12 --jq '.headRefOid | select(.tool_input)' && curl -s -d '{"hook_event_name": "PreToolUse", "permission_mode": "x"}' http://localhost:1 ; python3 -c "import json; print(json.load(open('b7kq41x9m.output'))['session_id'])"
cat > notes.txt <<'EOF'
{"transcript_path": "x", "stop_hook_active": true}
jq '.additionalContext' | to_entries ; hookSpecificOutput
EOF
uv run pytest -k follow_type`

var junkWords = []string{"headRefOid", "tool_input", "hook_event_name", "permission_mode", "session_id",
	"transcript_path", "stop_hook_active", "additionalContext", "to_entries", "hookSpecificOutput", "b7kq41x9m", "json", "select", "PreToolUse"}

func holdsWord(queries []string, word string) bool {
	for _, q := range queries {
		for _, w := range wordRE.FindAllString(q, -1) {
			if strings.EqualFold(w, word) {
				return true
			}
		}
	}
	return false
}

func TestWhatACommandQuotesOrFeedsAProgramIsNotALookupWord(t *testing.T) {
	call := map[string]any{"tool_name": "Bash", "tool_input": map[string]any{"command": junkCommand}}
	words := callWords("Bash", "Bash", map[string]any{"command": junkCommand})
	p := feed(tAsk("yes please"), bash("b1", junkCommand), tRes("b1", "ok", false))
	fromCall, _ := buildQueriesFrom(nil, "", call)
	fromBoth, _ := buildQueriesFrom(p, "", call)
	for name, got := range map[string][]string{"words of the call": words, "the picture": p.Words,
		"queries of the call": fromCall, "queries": fromBoth} {
		for _, junk := range junkWords {
			if holdsWord(got, junk) {
				t.Errorf("%s hold %q: %v", name, junk, got)
			}
		}
	}
	if !has(words, "follow_type") || !has(p.Words, "follow_type") || !has(fromBoth, "follow_type") {
		t.Errorf("a bare word of the command is lost: %v, %v, %v", words, p.Words, fromBoth)
	}
	if !holdsWord(fromCall, "curl") {
		t.Errorf("a program that is run is lost: %v", fromCall)
	}
}

func TestAJunkWordIsStillALookupWordWhenItIsWhatIsRun(t *testing.T) {
	for _, cmd := range []string{"to_entries --all", "hook_event_name", "./bin/headRefOid --fast", "tool_input list && b7kq41x9m"} {
		q, src := buildQueriesFrom(nil, "", map[string]any{"tool_name": "Bash", "tool_input": map[string]any{"command": cmd}})
		prog := fileTopic(strings.Fields(cmd)[0])
		if i := at(q, prog); i < 0 || src[i] != "call" {
			t.Errorf("%q is run by %q and is not a query: %v", prog, cmd, q)
		}
	}
	words := callWords("Bash", "Bash", map[string]any{"command": "deploy --field tool_input --ref headRefOid"})
	if !has(words, "tool_input") || !has(words, "headRefOid") {
		t.Errorf("bare arguments are lost: %v", words)
	}
}

func TestLookupKeepsWhatAdmissionDropsOnPurpose(t *testing.T) {
	root := project(t)
	cmd := "uv run pytest tests/test_ledger.py -k refunds"
	lookup := lookupTerms("Bash", map[string]any{"command": cmd}, root)
	admission := admitTerms("Bash", map[string]any{"command": cmd}, root).terms
	if !contains(lookup, "test_ledger") || contains(admission, "test_ledger") {
		t.Errorf("path argument: lookup %v, admission %v", lookup, admission)
	}
	name := strings.ToLower(filepath.Base(root))
	cmd = "make -C ../" + name + "/" + name + ".mk"
	if lookup = lookupTerms("Bash", map[string]any{"command": cmd}, root); !contains(lookup, name) {
		t.Errorf("a word that names the project is dropped from the lookup: %v", lookup)
	}
	if admission = admitTerms("Bash", map[string]any{"command": cmd}, root).terms; contains(admission, name) {
		t.Errorf("admission keeps the project's name: %v", admission)
	}
	quoted := `psql -c "select 1" && sh -c 'terraform apply'`
	if got := admitTerms("Bash", map[string]any{"command": quoted}, root).terms; strings.Join(got, " ") != strings.Join(lookupTerms("Bash", map[string]any{"command": quoted}, root), " ") {
		t.Errorf("the two readings of a quoted command differ: %v", got)
	}
}

const wideAsk = "Write csv2json.py: it reads the uploader ledger and prints refunds as json with a Dockerfile beside the compose manifest"

func ints(v any) []int {
	out := []int{}
	list, _ := v.([]any)
	for _, n := range list {
		f, _ := n.(float64)
		out = append(out, int(f))
	}
	return out
}

func oneTerm(q string) bool { return len(strings.Fields(q)) < looseMinWords }

func prepareAfterCall(root, prompt string) {
	runPrepare(event(map[string]any{"hook_event_name": "PostToolUse", "session_id": "s1", "cwd": root, "prompt": prompt,
		"tool_name": "Read", "tool_input": map[string]any{"file_path": filepath.Join(root, "notes.md")}}))
}

func TestALookupAsksAtMostFourOneTermQueriesAndSaysWhichWait(t *testing.T) {
	root := project(t)
	kb := fakeKB(t, func(string) string { return dockerRule })
	prepareAfterCall(root, wideAsk)
	rows := prepareRows(t, root)
	if len(rows) != 1 {
		t.Fatalf("%d prepare rows", len(rows))
	}
	row := rows[0]
	queries, fresh, waiting := strs(row["queries"]), ints(row["fresh"]), ints(row["deferred"])
	if _, said := row["deferred"]; !said || len(waiting) == 0 {
		t.Fatalf("an ask with %d terms and nothing waits: %v", len(queries), row)
	}
	state := map[int]string{}
	single := 0
	for _, i := range fresh {
		state[i] = "asked"
		if oneTerm(queries[i]) {
			single++
		}
	}
	for _, i := range waiting {
		if state[i] != "" {
			t.Errorf("query %d is both asked and waiting", i)
		}
		if state[i] = "waiting"; !oneTerm(queries[i]) {
			t.Errorf("the loose query %q waits", queries[i])
		}
	}
	if single != prepAskMax || len(state) != len(queries) {
		t.Errorf("%d one-term queries asked, cap %d; %d of %d accounted for", single, prepAskMax, len(state), len(queries))
	}
	if row["asked"] != float64(len(fresh)) || len(row["found"].([]any)) != len(fresh) || len(strs(row["counts"])) != len(fresh) {
		t.Errorf("the row does not describe what was asked: %v", row)
	}
	sent := map[string]bool{}
	for _, q := range kb.asked() {
		sent[q] = true
	}
	c := loadCandidates(candPath(root, "s1"))
	if c == nil || len(c.Queries) != len(fresh) || len(c.Texts) != len(c.Queries) {
		t.Fatalf("candidates %+v", c)
	}
	for i, q := range queries {
		if sent[q] != (state[i] == "asked") {
			t.Errorf("%q is logged as %s, sent to the store: %v", q, state[i], sent[q])
		}
		if has(c.Queries, q) != (state[i] == "asked") {
			t.Errorf("%q is %s and the candidates file disagrees: %v", q, state[i], c.Queries)
		}
	}
}

func TestAQueryThatWaitedIsAskedInALaterLookupAndEachIsAskedOnce(t *testing.T) {
	root := project(t)
	kb := fakeKB(t, func(string) string { return dockerRule })
	for i := 0; i < 8; i++ {
		prepareAfterCall(root, wideAsk)
	}
	rows := prepareRows(t, root)
	if len(rows) < 2 || len(rows) > 4 {
		t.Fatalf("%d lookups to ask every query of one ask", len(rows))
	}
	queries := strs(rows[0]["queries"])
	left := len(ints(rows[0]["deferred"]))
	for n, row := range rows[1:] {
		now := len(ints(row["deferred"]))
		if len(ints(row["fresh"])) == 0 || now >= left {
			t.Errorf("lookup %d asked %v with %d waiting, %d before", n+2, row["fresh"], now, left)
		}
		left = now
	}
	if left != 0 {
		t.Errorf("%d queries never got their turn", left)
	}
	times := map[string]int{}
	for _, q := range kb.asked() {
		times[q]++
	}
	for _, q := range queries {
		if want := sends(q); times[q] != want {
			t.Errorf("%q went to the store %d times, want %d", q, times[q], want)
		}
	}
	c := loadCandidates(candPath(root, "s1"))
	if c == nil || !sameStrings(c.Queries, queries) {
		t.Errorf("the candidates do not hold every query once all were asked: %+v", c)
	}
}

func TestWhenMoreThanFourAreNewTheyAreTakenInOrderOfSource(t *testing.T) {
	queries := []string{"f1", "c1", "c2", "w1", "w2", "w3", "w4", "p1", "p2", "s1", "s2", "a1", "a2", "c1 c2 w1 w2"}
	src := []string{"failure", "call", "call", "words", "words", "words", "words", "file", "file", "said", "said", "ask", "ask", "loose"}
	round := func(prev *candFile, max int) (asked, waiting []string, c *candFile) {
		known, ask, deferred := planRound(queries, src, prev, max)
		for _, i := range ask {
			asked = append(asked, queries[i])
			known[queries[i]] = ""
		}
		for _, i := range deferred {
			waiting = append(waiting, queries[i])
		}
		c = &candFile{}
		c.Queries, c.Texts = answered(queries, known)
		return
	}
	var prev *candFile
	for n, want := range []string{"f1 c1 c2 a1 c1 c2 w1 w2", "a2 s1 s2 w1", "w2 w3 w4 p1", "p2", ""} {
		asked, waiting, c := round(prev, prepAskMax)
		sort.Strings(asked)
		wanted := strings.Fields(want)
		if n == 0 {
			wanted = []string{"f1", "c1", "c2", "a1", "c1 c2 w1 w2"}
		}
		sort.Strings(wanted)
		if !sameStrings(asked, wanted) {
			t.Errorf("round %d asked %v, want %v", n+1, asked, wanted)
		}
		if len(c.Queries)+len(waiting) != len(queries) {
			t.Errorf("round %d: %d answered and %d waiting of %d", n+1, len(c.Queries), len(waiting), len(queries))
		}
		prev = c
	}
	if asked, waiting, _ := round(nil, 0); len(asked) != len(queries) || len(waiting) != 0 {
		t.Errorf("with no cap %d asked, %d waiting", len(asked), len(waiting))
	}
	src[3] = "a source nobody ranked"
	if _, ask, deferred := planRound(queries, src, nil, 100); len(ask) != len(queries) || len(deferred) != 0 {
		t.Errorf("a query from an unranked source is dropped: %v %v", ask, deferred)
	}
	ranked := append([]string{"loose"}, prepAskOrder...)
	sort.Strings(ranked)
	all := append([]string{}, prepSources...)
	sort.Strings(all)
	if !sameStrings(ranked, all) {
		t.Errorf("the order of preference %v does not rank every source of %v once", prepAskOrder, prepSources)
	}
}

func TestTheLooseQueryIsAskedAgainOnlyWhenItsWordsChange(t *testing.T) {
	prev := &candFile{Queries: []string{"alpha beta gamma delta", "alpha"}, Texts: []string{dockerRule, jsonNote}}
	known, ask, deferred := planRound([]string{"delta", "delta gamma beta Alpha"}, []string{"ask", "loose"}, prev, prepAskMax)
	if len(ask) != 1 || ask[0] != 0 || len(deferred) != 0 || known["delta gamma beta Alpha"] != dockerRule {
		t.Errorf("the same words in another order were asked again: ask %v known %v", ask, known)
	}
	if _, ask, _ = planRound([]string{"alpha beta gamma epsilon"}, []string{"loose"}, prev, prepAskMax); len(ask) != 1 {
		t.Errorf("a loose query with a new word was not asked: %v", ask)
	}
	if _, ask, _ = planRound([]string{"beta alpha"}, []string{"words"}, &candFile{Queries: []string{"alpha beta"}, Texts: []string{""}}, prepAskMax); len(ask) != 1 {
		t.Errorf("a short query is matched by its words: %v", ask)
	}
}

func TestAFailedLookupSaysWhatWaitedAndRecordsNothingAsAsked(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_MCP_URL", "http://127.0.0.1:1/mcp")
	t.Setenv("MCM_KB_RULES", "0")
	prepareAfterCall(root, wideAsk)
	row := prepareRows(t, root)[0]
	if row["status"] == "ok" || len(ints(row["deferred"])) == 0 || len(ints(row["fresh"]))+len(ints(row["deferred"])) != len(strs(row["queries"])) {
		t.Errorf("a failed round: %v", row)
	}
	if loadCandidates(candPath(root, "s1")) != nil {
		t.Error("a failed first round left a candidates file")
	}
}

func TestRoundsReplayTheCapAndACutSeesOnlyWhatWasAsked(t *testing.T) {
	kb := fakeKB(t, func(string) string { return dockerRule })
	lines := []string{tAsk(wideAsk),
		tUse("e1", "Edit", map[string]any{"file_path": "/repo/src/ledger_sync.py",
			"old_string": "retry_backoff = follow_type", "new_string": "minItems = max_delay"}),
		tRes("e1", "ok", false)}
	path := filepath.Join(t.TempDir(), "s.jsonl")
	writeFile(t, path, strings.Join(lines, "\n")+"\n")
	first := len(lines[0]) + 1
	second := first + len(lines[1]) + len(lines[2]) + 2
	edit := map[string]any{"upto": second, "tool_name": "Edit", "tool_input": map[string]any{"file_path": "/repo/src/ledger_sync.py"}}
	type answer struct{ Queries []string }
	run := func(extra map[string]any) (results []answer, rounds [][]int) {
		in := map[string]any{"transcript_path": path, "search": true, "uptos": []any{first, second},
			"rounds": []any{map[string]any{"upto": first}, edit}}
		for k, v := range extra {
			in[k] = v
		}
		var got struct {
			Results []answer `json:"results"`
			Rounds  [][]int  `json:"rounds"`
		}
		out := captured(t, func() { debugPrepare(event(in)) })
		if json.Unmarshal([]byte(out), &got) != nil || len(got.Results) != 2 || len(got.Rounds) != 2 {
			t.Fatalf("output %q", out)
		}
		return got.Results, got.Rounds
	}
	count := func(qs []string) (n int) {
		for _, q := range qs {
			if oneTerm(q) {
				n++
			}
		}
		return
	}
	capped, rounds := run(nil)
	asked := count(capped[0].Queries)
	if asked <= prepAskMax || rounds[0][0] != asked || rounds[0][2] != 0 {
		t.Errorf("the lookup a prompt sets off is capped in the replay: %v, rounds %v", capped[0].Queries, rounds)
	}
	if rounds[1][0] != prepAskMax || rounds[1][2] == 0 || rounds[1][3] <= prepAskMax {
		t.Errorf("the lookup after a call, as one-term asked, loose asked, waiting, listed: %v", rounds[1])
	}
	if !has(capped[1].Queries, "ledger_sync") {
		t.Errorf("the call of the round is not asked first: %v", capped[1].Queries)
	}
	seen := map[string]int{}
	for _, q := range kb.asked() {
		if seen[q]++; seen[q] > sends(q) {
			t.Errorf("%q was asked twice", q)
		}
	}
	lifted, rounds := run(map[string]any{"ask_max": 0})
	if count(lifted[1].Queries) <= count(capped[1].Queries) || rounds[1][2] != 0 {
		t.Errorf("with the cap lifted: %v, rounds %v", lifted[1].Queries, rounds)
	}
	plain := captured(t, func() {
		debugPrepare(event(map[string]any{"transcript_path": path, "uptos": []any{first, second}}))
	})
	var old struct {
		Results []answer `json:"results"`
	}
	if json.Unmarshal([]byte(plain), &old) != nil || len(old.Results) != 2 || count(old.Results[1].Queries) <= count(capped[1].Queries) {
		t.Errorf("without rounds every listed query is still answered at a cut: %q", plain)
	}
}

func TestTheLookupAPromptSetsOffAsksEveryTermAtOnce(t *testing.T) {
	root := project(t)
	kb := fakeKB(t, func(string) string { return dockerRule })
	prepareOnce(root, wideAsk)
	rows := prepareRows(t, root)
	if len(rows) != 1 {
		t.Fatalf("%d prepare rows", len(rows))
	}
	queries, fresh := strs(rows[0]["queries"]), ints(rows[0]["fresh"])
	if waiting, said := rows[0]["deferred"]; !said || len(ints(waiting)) != 0 || len(fresh) != len(queries) || len(queries) <= prepAskMax+2 {
		t.Errorf("a prompt's lookup left terms waiting: %v", rows[0])
	}
	if c := loadCandidates(candPath(root, "s1")); c == nil || !sameStrings(c.Queries, queries) || len(kb.asked()) != sends(queries...) {
		t.Errorf("candidates after a prompt: %+v, asked %v", c, kb.asked())
	}
	prepareAfterCall(root, wideAsk)
	if rows = prepareRows(t, root); len(rows) != 1 {
		t.Errorf("a call with nothing new to ask made a lookup: %v", rows[1:])
	}
}

func TestAPatternGivenToGrepIsALookupWordAsItIsForTheGrepTool(t *testing.T) {
	for cmd, want := range map[string][]string{
		`grep -rn "follow_type\|retry_backoff" src/ | head -5`:          {"follow_type", "retry_backoff"},
		`cd /repo && rg -n 'minItems' . --glob '*.py'`:                  {"minItems"},
		`git grep -n -e "lane_gate" -- src`:                             {"lane_gate"},
		`sudo /usr/bin/egrep -c 'StartCalendarInterval' ~/x.plist`:      {"StartCalendarInterval"},
		`cat notes.txt | grep -i "harness_error" ; grep more_holdout f`: {"harness_error", "more_holdout"},
	} {
		got := callWords("Bash", "Bash", map[string]any{"command": cmd})
		for _, w := range want {
			if !has(got, w) {
				t.Errorf("%q: the pattern word %q is lost: %v", cmd, w, got)
			}
		}
	}
	for cmd, junk := range map[string][]string{
		`grep -rhnE "x" . ; lsof -iTCP -sTCP:LISTEN`:                                      {"rhnE", "iTCP", "sTCP"},
		`bash -c "grep -n 'permission_mode' f" ; echo "grep stop_hook_active here"`:       {"permission_mode", "stop_hook_active"},
		"cat > f.sh <<'EOF'\ngrep -n \"transcript_path\" x\nEOF\njq '.tool_input' f.json": {"transcript_path", "tool_input"},
		`grep -n "ok" src/hook_event_name.go --include 'session_id*'`:                     {"session_id"},
	} {
		got := callWords("Bash", "Bash", map[string]any{"command": cmd})
		for _, w := range junk {
			if has(got, w) {
				t.Errorf("%q: %q is taken as a word: %v", cmd, w, got)
			}
		}
	}
	many := callWords("Bash", "Bash", map[string]any{"command": `grep -n "aa_one\|bb_two\|cc_three\|dd_four\|ee_five" tests/test_ledger.py`})
	if len(many) != 3 || many[0] != "aa_one" {
		t.Errorf("the pattern's words come first and three are kept: %v", many)
	}
}

func TestWordsAnOlderBuildKeptAreListedOnlyUntilFourNewerOnesArrive(t *testing.T) {
	p := feed(tAsk("yes please"))
	p.Words = []string{"hook_event_name", "headRefOid"}
	if q := buildQueries(p, "", nil); !has(q, "hook_event_name") {
		t.Errorf("a stored word is not listed while it is among the newest: %v", q)
	}
	p.note("aa_one", "bb_two", "cc_three", "dd_four")
	if q := buildQueries(p, "", nil); has(q, "hook_event_name") || has(q, "headRefOid") || !has(q, "aa_one") {
		t.Errorf("an old word outlives %d newer ones: %v", prepWordTerms, q)
	}
}
