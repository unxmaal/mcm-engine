package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const workWhy = " (the tracker's file; the tracker was not asked; none is above the session's directory, this one was last used by this session "

// workParent is a session directory with no tracker, set as the session's, with the switch on.
func workParent(t *testing.T) string {
	t.Helper()
	quietHook(t)
	parent := project(t)
	t.Setenv("CLAUDE_PROJECT_DIR", slashDir(t, parent))
	t.Setenv("MCM_MCP_URL", "")
	t.Setenv("MCM_WORK_STATE", "1")
	return parent
}

// childRepo is a repository under parent whose tracker file is three minutes old.
func childRepo(t *testing.T, parent, name, content string) (string, string) {
	t.Helper()
	root := filepath.Join(parent, "github", name)
	path := filepath.Join(root, ".beads", "issues.jsonl")
	for _, d := range []string{filepath.Join(root, ".git"), filepath.Join(root, "src"), filepath.Dir(path)} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	at := time.Now().Add(-3*time.Minute - 5*time.Second)
	if err := os.Chtimes(path, at, at); err != nil {
		t.Fatal(err)
	}
	return root, path
}

func stateDoc(t *testing.T, parent string) map[string]map[string]any {
	t.Helper()
	raw, err := os.ReadFile(statePath(parent))
	if err != nil {
		return map[string]map[string]any{}
	}
	var doc map[string]map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("state: %v: %s", err, raw)
	}
	return doc
}

func seenIn(t *testing.T, parent, key string) map[string]any {
	t.Helper()
	seen, _ := stateDoc(t, parent)[key]["work_seen"].(map[string]any)
	return seen
}

// usedAgo moves the time key's entry last saw root to d ago.
func usedAgo(t *testing.T, parent, key, root string, d time.Duration) {
	t.Helper()
	doc := stateDoc(t, parent)
	seen, _ := doc[key]["work_seen"].(map[string]any)
	if _, ok := seen[root]; !ok {
		t.Fatalf("%s is not remembered under %s: %v", root, key, doc[key]["work_seen"])
	}
	seen[root] = float64(time.Now().Add(-d-5*time.Second).UnixNano()) / 1e9
	raw, _ := json.Marshal(doc)
	if err := os.WriteFile(statePath(parent), raw, 0o644); err != nil {
		t.Fatal(err)
	}
}

func workAdded(t *testing.T, parent, source string) string {
	t.Helper()
	text := startContext(t, captured(t, func() { runSessionStart(sessionStart(slashDir(t, parent), source, "")) }))
	before := directiveFor(source) + "\n\n" + voiceExemplar
	if !strings.HasPrefix(text, before) {
		t.Fatalf("what a session start said before is gone: %q", text)
	}
	return strings.TrimPrefix(text, before)
}

const oneClaimOneReady = ":\nClaimed (1):\n- c-000 Splice the line (agent-one)\nReady (1):\n- r-1 T r-1 (P2)"

func TestASessionStartedAboveItsReposShowsTheOneItsCallsRanIn(t *testing.T) {
	calls := map[string]func(t *testing.T, parent, repo string){
		"a command run in the repo": func(t *testing.T, parent, repo string) {
			hookSays(t, slashDir(t, filepath.Join(repo, "src")), "Bash", bashIn("ls"))
		},
		"an edit of a file in the repo": func(t *testing.T, parent, repo string) {
			hookSays(t, slashDir(t, parent), "Edit", editIn(slashDir(t, filepath.Join(repo, "src", "a.go"))))
		},
		"a read of a file in the repo": func(t *testing.T, parent, repo string) {
			hookSays(t, slashDir(t, parent), "Read", map[string]any{"file_path": slashDir(t, filepath.Join(repo, "README.md"))})
		},
		"a file not yet written": func(t *testing.T, parent, repo string) {
			hookSays(t, slashDir(t, parent), "Write", fileIn(slashDir(t, filepath.Join(repo, "new", "deep", "b.go"))))
		},
	}
	for name, call := range calls {
		t.Run(name, func(t *testing.T) {
			parent := workParent(t)
			repo, path := childRepo(t, parent, "boat", claimedLines(1, "Splice the line", "agent-one")+open("r-1"))
			hookSays(t, slashDir(t, parent), "Bash", bashIn("ls"))
			call(t, parent, repo)
			hookSays(t, slashDir(t, parent), "Bash", bashIn("ls"))
			usedAgo(t, parent, "s1", repo, 4*time.Minute)
			want := "\n\n[mcm-engine] Work state from " + workShownPath(path) + ", as of 3 min ago" + workWhy + "4 min ago)" + oneClaimOneReady
			for _, source := range []string{"compact", "resume", "startup"} {
				if got := workAdded(t, parent, source); got != want {
					t.Errorf("%s:\n%s\nwant:\n%s", source, got, want)
				}
			}
			row := hookEvent(t, parent, "work")
			if row["status"] != "shown" || row["from"] != "session" || row["claimed"] != 1.0 || row["ready"] != 1.0 {
				t.Errorf("row %v", row)
			}
			if raw, _ := json.Marshal(row); strings.Contains(string(raw), "boat") || strings.Contains(string(raw), "c-000") {
				t.Errorf("the row names the tracker: %s", raw)
			}
		})
	}
}

func TestAFreshSessionAboveItsReposSaysNothing(t *testing.T) {
	parent := workParent(t)
	repo, _ := childRepo(t, parent, "boat", open("r-1"))
	hookSays(t, slashDir(t, repo), "Bash", bashIn("ls"))
	if seenIn(t, parent, "s1")[repo] == nil {
		t.Fatal("the fixture proves nothing: session s1 has no memory of the repo")
	}
	for _, source := range []string{"startup", "resume", "compact"} {
		ev := event(map[string]any{"hook_event_name": "SessionStart", "session_id": "s2", "cwd": slashDir(t, parent), "source": source})
		text := startContext(t, captured(t, func() { runSessionStart(ev) }))
		if text != directiveFor(source)+"\n\n"+voiceExemplar {
			t.Errorf("%s: a session with no memory was shown another's tracker: %q", source, text)
		}
	}
	if hookEvent(t, parent, "work") != nil {
		t.Errorf("row %v", hookEvent(t, parent, "work"))
	}
}

func alsoUsed(path, age, counts string) string {
	return "\nAlso used by this session: " + workShownPath(path) + ", " + age + ": " + counts
}

func TestTheLatestOfTwoReposIsShownInFullAndTheOtherInOneLine(t *testing.T) {
	parent := workParent(t)
	boat, boatPath := childRepo(t, parent, "boat", claimedLines(1, "Splice the line", "agent-one")+open("r-1"))
	shed, shedPath := childRepo(t, parent, "shed", claimedLines(2, "Stack the planks", "agent-two")+open("s-1")+open("s-2")+open("s-3")+"{bad\n")
	hookSays(t, slashDir(t, boat), "Bash", bashIn("ls"))
	hookSays(t, slashDir(t, shed), "Bash", bashIn("ls"))
	usedAgo(t, parent, "s1", boat, 12*time.Minute)
	usedAgo(t, parent, "s1", shed, 4*time.Minute)
	head := "\n\n[mcm-engine] Work state from "
	want := head + workShownPath(shedPath) + ", as of 3 min ago" + workWhy + "4 min ago):\nClaimed (2):\n" +
		"- c-000 Stack the planks (agent-two)\n- c-001 Stack the planks (agent-two)\n" +
		"Ready (3):\n- s-1 T s-1 (P2)\n- s-2 T s-2 (P2)\n- s-3 T s-3 (P2)\nNot read: 1 line." +
		alsoUsed(boatPath, "12 min ago", "1 claimed, 1 ready.")
	if got := workAdded(t, parent, "compact"); got != want {
		t.Fatalf("\n%s\nwant:\n%s", got, want)
	}
	if row := hookEvent(t, parent, "work"); row["claimed"] != 2.0 || row["others"] != 1.0 || row["others_cut"] != 0.0 || row["bytes"] != float64(len(want)-2) {
		t.Errorf("row %v", row)
	}
	hookSays(t, slashDir(t, boat), "Bash", bashIn("ls"))
	usedAgo(t, parent, "s1", boat, 2*time.Minute)
	want = head + workShownPath(boatPath) + ", as of 3 min ago" + workWhy + "2 min ago)" + oneClaimOneReady +
		alsoUsed(shedPath, "4 min ago", "2 claimed, 3 ready.")
	if got := workAdded(t, parent, "compact"); got != want {
		t.Fatalf("after going back:\n%s\nwant:\n%s", got, want)
	}
}

func TestOnlyTheLatestThreeTrackersAreKept(t *testing.T) {
	parent := workParent(t)
	var roots []string
	for i, name := range []string{"one", "two", "three", "four"} {
		root, _ := childRepo(t, parent, name, open("r-1"))
		roots = append(roots, root)
		hookSays(t, slashDir(t, root), "Bash", bashIn("ls"))
		usedAgo(t, parent, "s1", root, time.Duration(40-10*i)*time.Minute)
	}
	seen := seenIn(t, parent, "s1")
	if len(seen) != 3 || seen[roots[0]] != nil || seen[roots[3]] == nil {
		t.Fatalf("kept %v", seen)
	}
	got := workAdded(t, parent, "compact")
	if strings.Count(got, "\nAlso used by this session: ") != 2 || strings.Contains(got, "/one/") || !strings.Contains(got, "/four/.beads/issues.jsonl, as of ") {
		t.Fatalf("%s", got)
	}
}

func TestATrackerThatCannotBeReadIsStillNamed(t *testing.T) {
	parent := workParent(t)
	boat, boatPath := childRepo(t, parent, "boat", open("r-1"))
	shed, shedPath := childRepo(t, parent, "shed", open("s-1"))
	for _, root := range []string{boat, shed} {
		hookSays(t, slashDir(t, root), "Bash", bashIn("ls"))
	}
	usedAgo(t, parent, "s1", boat, 12*time.Minute)
	usedAgo(t, parent, "s1", shed, 4*time.Minute)
	if err := os.Remove(boatPath); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(boatPath, 0o755); err != nil {
		t.Fatal(err)
	}
	if got := workAdded(t, parent, "compact"); !strings.HasSuffix(got, "\n- s-1 T s-1 (P2)"+alsoUsed(boatPath, "12 min ago", "not read.")) {
		t.Fatalf("%s", got)
	}
	usedAgo(t, parent, "s1", boat, time.Minute)
	want := "\n\n[mcm-engine] Work state: " + workShownPath(boatPath) + " could not be read. Ask the tracker what is claimed and ready." +
		alsoUsed(shedPath, "4 min ago", "0 claimed, 1 ready.")
	if got := workAdded(t, parent, "compact"); got != want {
		t.Fatalf("\n%s\nwant:\n%s", got, want)
	}
}

func TestTheByteCapCoversTheOtherTrackersToo(t *testing.T) {
	parent := workParent(t)
	deep := strings.Repeat("d", 60)
	big, _ := childRepo(t, parent, "big", claimedLines(500, strings.Repeat("é", 300), "agent-one")+open("r-1")+open("r-2")+open("r-3")+open("r-4"))
	names := []string{deep + "/" + deep + "/a", deep + "/" + deep + "/b"}
	hookSays(t, slashDir(t, big), "Bash", bashIn("ls"))
	for i, name := range names {
		root, _ := childRepo(t, parent, name, open("x-1"))
		hookSays(t, slashDir(t, root), "Bash", bashIn("ls"))
		usedAgo(t, parent, "s1", root, time.Duration(400+i)*24*time.Hour)
	}
	got := strings.TrimPrefix(workAdded(t, parent, "compact"), "\n\n")
	if len(got) > workMaxBytes || len(got) < workMaxBytes*3/4 {
		t.Fatalf("%d bytes:\n%s", len(got), got)
	}
	lines := strings.Split(got, "\n")
	shown := 0
	for _, line := range lines {
		if strings.HasPrefix(line, "- c-") {
			shown++
		}
		if !strings.HasSuffix(line, ")") && !strings.HasSuffix(line, ":") && !strings.HasSuffix(line, ".") {
			t.Errorf("a line cut at its end: %q", line)
		}
	}
	if shown == 0 || !strings.Contains(got, "\nClaimed ("+itoa(shown)+" of 500 shown):\n") || !strings.Contains(got, "\nReady (3 of 4 shown, by priority):\n") {
		t.Errorf("%d claimed lines under:\n%s", shown, got)
	}
	for i, name := range names {
		line := lines[len(lines)-2+i]
		if want := name[len(name)-30:] + "/.beads/issues.jsonl, " + itoa(400+i) + " days ago: 0 claimed, 1 ready."; !strings.HasPrefix(line, "Also used by this session: ...") || !strings.HasSuffix(line, want) {
			t.Errorf("line %q does not end %q", line, want)
		}
	}
	if row := hookEvent(t, parent, "work"); row["left_out"] != float64(500-shown+1) || row["bytes"] != float64(len(got)) || row["others"] != 2.0 {
		t.Errorf("row %v", row)
	}
}

func TestOtherTrackersThatDoNotFitAreCounted(t *testing.T) {
	var rest []workUsed
	parent := project(t)
	for i := 0; i < 9; i++ {
		root, _ := childRepo(t, parent, "r"+itoa(i), open("x-1"))
		rest = append(rest, workUsed{root, float64(workNow.Unix() - int64(60*(i+1)))})
	}
	lines, cut := workOthers(rest, workNow, 10000)
	if len(lines) != workSeenKept || cut != 7 || lines[2] != "Not shown: 7 more trackers this session used." || !strings.HasSuffix(lines[1], "/r1/.beads/issues.jsonl, 2 min ago: 0 claimed, 1 ready.") {
		t.Fatalf("%d cut: %q", cut, lines)
	}
	lines, cut = workOthers(rest[:2], workNow, len(lines[0])+60)
	if len(lines) != 2 || cut != 1 || lines[1] != "Not shown: 1 more tracker this session used." {
		t.Fatalf("a small budget: %d cut: %q", cut, lines)
	}
	if lines, cut = workOthers(rest[:2], workNow, 10000); len(lines) != 2 || cut != 0 {
		t.Fatalf("two that fit: %d cut: %q", cut, lines)
	}
	if lines, cut = workOthers(nil, workNow, 10000); len(lines) != 0 || cut != 0 {
		t.Fatalf("none: %q", lines)
	}
}

func TestARememberedTrackerWhoseFileIsGoneIsDroppedAndNotShown(t *testing.T) {
	parent := workParent(t)
	boat, boatPath := childRepo(t, parent, "boat", claimedLines(1, "Splice the line", "agent-one")+open("r-1"))
	shed, shedPath := childRepo(t, parent, "shed", open("s-1"))
	yard, _ := childRepo(t, parent, "yard", open("y-1"))
	for _, root := range []string{boat, shed, yard} {
		hookSays(t, slashDir(t, root), "Bash", bashIn("ls"))
	}
	usedAgo(t, parent, "s1", boat, 12*time.Minute)
	usedAgo(t, parent, "s1", shed, 4*time.Minute)
	usedAgo(t, parent, "s1", yard, 20*time.Minute)
	if err := os.Remove(shedPath); err != nil {
		t.Fatal(err)
	}
	if err := os.RemoveAll(yard); err != nil {
		t.Fatal(err)
	}
	want := "\n\n[mcm-engine] Work state from " + workShownPath(boatPath) + ", as of 3 min ago" + workWhy + "12 min ago)" + oneClaimOneReady
	if got := workAdded(t, parent, "compact"); got != want {
		t.Fatalf("\n%s\nwant:\n%s", got, want)
	}
	if seen := seenIn(t, parent, "s1"); len(seen) != 1 || seen[boat] == nil {
		t.Fatalf("still remembered: %v", seen)
	}
	if n := getInt(readState(statePath(parent))["s1"].(map[string]any), "builtin_calls"); n != 3 {
		t.Errorf("the entry lost its count: %d", n)
	}
	if err := os.RemoveAll(filepath.Join(boat, ".beads")); err != nil {
		t.Fatal(err)
	}
	for _, source := range []string{"compact", "startup"} {
		if got := workAdded(t, parent, source); got != "" {
			t.Errorf("%s: a tracker that is gone was shown: %q", source, got)
		}
	}
	if seen := seenIn(t, parent, "s1"); len(seen) != 0 {
		t.Errorf("still remembered: %v", seen)
	}
	if row := hookEvent(t, parent, "work"); row["from"] != "session" || row["claimed"] != 1.0 {
		t.Errorf("the last row is not the one shown: %v", row)
	}
}

func agentCall(t *testing.T, session, agent, cwd string) {
	t.Helper()
	captured(t, func() {
		runPreToolUse(event(map[string]any{"hook_event_name": "PreToolUse", "session_id": session, "agent_id": agent,
			"cwd": slashDir(t, cwd), "tool_name": "Bash", "tool_input": bashIn("ls")}))
	})
}

func TestWhatASessionsSubagentsWorkedInCountsAsTheSessions(t *testing.T) {
	parent := workParent(t)
	boat, boatPath := childRepo(t, parent, "boat", claimedLines(1, "Splice the line", "agent-one")+open("r-1"))
	shed, shedPath := childRepo(t, parent, "shed", open("s-1"))
	yard, _ := childRepo(t, parent, "yard", open("y-1"))
	hookSays(t, slashDir(t, parent), "Bash", bashIn("ls"))
	agentCall(t, "s1", "a1", boat)
	agentCall(t, "s1", "a2", shed)
	agentCall(t, "s1", "a2", boat)
	agentCall(t, "s10", "a1", yard)
	agentCall(t, "s2", "a1", yard)
	usedAgo(t, parent, "s1:a1", boat, 4*time.Minute)
	usedAgo(t, parent, "s1:a2", boat, 30*time.Minute)
	usedAgo(t, parent, "s1:a2", shed, 12*time.Minute)
	want := "\n\n[mcm-engine] Work state from " + workShownPath(boatPath) + ", as of 3 min ago" + workWhy + "4 min ago)" + oneClaimOneReady +
		alsoUsed(shedPath, "12 min ago", "0 claimed, 1 ready.")
	if got := workAdded(t, parent, "compact"); got != want {
		t.Fatalf("\n%s\nwant:\n%s", got, want)
	}
	if err := os.RemoveAll(filepath.Join(boat, ".beads")); err != nil {
		t.Fatal(err)
	}
	if got := workAdded(t, parent, "compact"); !strings.Contains(got, workShownPath(shedPath)+", as of 3 min ago"+workWhy+"12 min ago)") {
		t.Fatalf("after the latest went: %s", got)
	}
	for _, key := range []string{"s1:a1", "s1:a2"} {
		if seen := seenIn(t, parent, key); seen[boat] != nil {
			t.Errorf("%s still remembers it: %v", key, seen)
		}
	}
	if seen := seenIn(t, parent, "s10:a1"); seen[yard] == nil {
		t.Errorf("another session's memory was touched: %v", seen)
	}
}

func countStats(t *testing.T) *int {
	t.Helper()
	n, old := 0, workStat
	workStat = func(path string) (os.FileInfo, error) {
		n++
		return old(path)
	}
	t.Cleanup(func() { workStat = old })
	return &n
}

func TestWithTheSwitchOffNothingIsRememberedOrShownAndNoFileIsTouched(t *testing.T) {
	parent := workParent(t)
	repo, _ := childRepo(t, parent, "boat", claimedLines(1, "Splice the line", "agent-one"))
	os.Unsetenv("CLAUDE_PLUGIN_OPTION_WORK_STATE")
	stats, opens := countStats(t), countOpens(t)
	calls := func() {
		hookSays(t, slashDir(t, repo), "Bash", bashIn("ls"))
		hookSays(t, slashDir(t, parent), "Edit", editIn(slashDir(t, filepath.Join(repo, "src", "a.go"))))
	}
	for _, value := range []string{"", "0", "off", "no", "false", "live", "2"} {
		t.Setenv("MCM_WORK_STATE", value)
		calls()
		if got := workAdded(t, parent, "compact"); got != "" {
			t.Errorf("MCM_WORK_STATE=%q: %q", value, got)
		}
	}
	os.Unsetenv("MCM_WORK_STATE")
	calls()
	if _, has := stateDoc(t, parent)["s1"]["work_seen"]; has || *stats != 0 || *opens != 0 {
		t.Fatalf("off: state %v, %d stats, %d opens", stateDoc(t, parent)["s1"], *stats, *opens)
	}
	t.Setenv("MCM_WORK_STATE", "1")
	calls()
	if seenIn(t, parent, "s1")[repo] == nil || *stats != 2 || *opens != 0 {
		t.Fatalf("the fixture proves nothing: on, state %v, %d stats, %d opens", stateDoc(t, parent)["s1"], *stats, *opens)
	}
	t.Setenv("MCM_WORK_STATE", "0")
	if got := workAdded(t, parent, "compact"); got != "" || *stats != 2 || *opens != 0 {
		t.Fatalf("off with a memory: %q, %d stats, %d opens", got, *stats, *opens)
	}
	if hookEvent(t, parent, "work") != nil {
		t.Errorf("row %v", hookEvent(t, parent, "work"))
	}
}

func TestATrackerAboveTheSessionsDirectoryWinsAndNothingElseIsShown(t *testing.T) {
	parent := workParent(t)
	own := filepath.Join(parent, ".beads", "issues.jsonl")
	if err := os.MkdirAll(filepath.Dir(own), 0o755); err != nil {
		t.Fatal(err)
	}
	repo, _ := childRepo(t, parent, "boat", claimedLines(1, "Splice the line", "agent-one"))
	hookSays(t, slashDir(t, repo), "Bash", bashIn("ls"))
	if got := workAdded(t, parent, "compact"); !strings.Contains(got, "/boat/.beads/issues.jsonl, as of ") {
		t.Fatalf("the fixture proves nothing: a tracker directory with no file hides the remembered one: %q", got)
	}
	if err := os.WriteFile(own, []byte(open("mine-1")), 0o644); err != nil {
		t.Fatal(err)
	}
	at := time.Now().Add(-3*time.Minute - 5*time.Second)
	os.Chtimes(own, at, at)
	stats := countStats(t)
	want := "\n\n" + workHeader(own, "3 min ago") + ":\nClaimed: none.\nReady (1):\n- mine-1 T mine-1 (P2)"
	for _, source := range []string{"startup", "resume", "compact"} {
		if got := workAdded(t, parent, source); got != want {
			t.Errorf("%s:\n%s\nwant:\n%s", source, got, want)
		}
	}
	row := hookEvent(t, parent, "work")
	if _, has := row["from"]; has || row["others"] != nil || *stats != 0 {
		t.Errorf("row %v, %d stats", row, *stats)
	}
	if seenIn(t, parent, "s1")[repo] == nil {
		t.Error("the memory was dropped")
	}
}

func TestStateWithoutTheFieldOrWithAnOddOneLoads(t *testing.T) {
	parent := workParent(t)
	repo, path := childRepo(t, parent, "boat", open("r-1"))
	now := itoa(int(time.Now().Unix()))
	older := `{"builtin_calls": 5, "mutator_calls": 1, "last_reset_at": ` + now + `.5, "first_seen_at": "2026-12-15T00:00:00.000000+00:00"`
	odd := map[string]string{
		"an older build": "",
		"text":           `, "work_seen": "odd"`,
		"a list":         `, "work_seen": ["` + filepath.ToSlash(repo) + `"]`,
		"odd values":     `, "work_seen": {"relative/repo": ` + now + `, "/srv/a": "soon", "/srv/b": null, "/srv/c": -4, "/srv/d": {"at": 1}, "": 3}`,
	}
	for name, field := range odd {
		if err := os.WriteFile(statePath(parent), []byte(`{"s1": `+older+field+`}, "s1:a1": 7, "s1:a2": {"work_seen": 3}}`), 0o644); err != nil {
			t.Fatal(err)
		}
		if got := workAdded(t, parent, "compact"); got != "" {
			t.Errorf("%s: %q", name, got)
		}
		hookSays(t, slashDir(t, repo), "Bash", bashIn("ls"))
		entry := stateDoc(t, parent)["s1"]
		if seen, _ := entry["work_seen"].(map[string]any); entry["builtin_calls"] != 6.0 || entry["mutator_calls"] != 1.0 || seen[repo] == nil {
			t.Errorf("%s: after a call the entry is %v", name, entry)
		}
		if got := workAdded(t, parent, "compact"); !strings.HasPrefix(got, "\n\n[mcm-engine] Work state from "+workShownPath(path)+", as of 3 min ago"+workWhy) || strings.Contains(got, "/srv/") {
			t.Errorf("%s: %q", name, got)
		}
		if seen := seenIn(t, parent, "s1"); len(seen) != 1 {
			t.Errorf("%s: odd memories are kept: %v", name, seen)
		}
	}
}

func TestARememberedPathIsShownWithSlashes(t *testing.T) {
	old := pathSep
	defer func() { pathSep = old }()
	pathSep = '\\'
	lines, cut := workOthers([]workUsed{{`C:\Users\dev\repo`, float64(workNow.Unix() - 120)}}, workNow, 400)
	if cut != 0 || len(lines) != 1 || !strings.HasPrefix(lines[0], "Also used by this session: C:/Users/dev/repo/.beads/issues.jsonl, 2 min ago: ") {
		t.Fatalf("%q", lines)
	}
}

func TestATrackerDirectoryWithNoFileIsNotRemembered(t *testing.T) {
	parent := workParent(t)
	repo, path := childRepo(t, parent, "boat", open("r-1"))
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	hookSays(t, slashDir(t, repo), "Bash", bashIn("ls"))
	if err := os.Mkdir(path, 0o755); err != nil {
		t.Fatal(err)
	}
	hookSays(t, slashDir(t, repo), "Bash", bashIn("ls"))
	if _, has := stateDoc(t, parent)["s1"]["work_seen"]; has {
		t.Fatalf("remembered: %v", seenIn(t, parent, "s1"))
	}
}
